"""Автопроверка чека оплаты (23.12.2026, идея А2 владельца): ОБЩИЙ файл Потсдамбота и рекламного бота.

Один и тот же файл лежит в двух репозиториях (telegram-search-bot: user_jobs/receipt_check.py,
telegram-ad-forwarder-bot: app/receipt_check.py). Править оба сразу. Только стандартная библиотека;
Pillow (отпечаток картинки) и pypdf (текст PDF) необязательны: без них соответствующая проверка
пропускается, и чек уходит владельцу.

Что делает:
  * fingerprint(): отпечатки файла (sha256, Telegram file_unique_id, перцептивный dHash 256 бит, хэш текста PDF);
  * pdf_text(): текст PDF без модели и признаки правки PDF (несколько ревизий, редактор в Producer);
  * ask_model(): модель со зрением через шлюз OmniRoute (OpenAI-совместимый /v1/chat/completions), как
    остальные функции ботов; для PDF с текстом модель получает текст, а не картинку;
  * check(): сверка прочитанного с ожидаемым (сумма, валюта, дата не старше 48 ч и не из будущего,
    получатель, статус «успешно», уверенность модели, повтор чека в обоих ботах, предохранители);
  * Journal: журнал решений и прочитанных чеков (sqlite, свой файл у каждого бота; чужие файлы
    читаются только на чтение, так боты видят чеки друг друга).

Решения тут нет: модуль возвращает список причин. Пустой список = «всё сошлось».
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

MODES = ("off", "shadow", "auto")

# Модели шлюза: сначала ChatGPT, потом Gemini (23.12: на подставных чеках ChatGPT 11 из 11, Gemini отвечал 429).
# Claude по подписке в шлюзе нельзя (правило владельца).
DEFAULT_MODELS = ("codex/gpt-5.6-luna-low", "gemini/gemini-3-flash-preview")
DEFAULT_TZ = "Europe/Kyiv"            # чеки украинских банков показывают киевское время
MAX_AGE_HOURS = 48
FUTURE_SLACK = timedelta(minutes=10)  # часы телефона и сервера могут расходиться
# Чек читается как киевское время, а снимок экрана с телефона в Германии показывает берлинское (на час меньше):
# оплата через 10 минут после выбора выглядела бы «раньше выбора». Запас 90 минут (проверка 23.12).
BEFORE_CHOICE_SLACK = timedelta(minutes=90)
MAX_TOTAL_7D = 10                     # всех автооплат одного бота за 7 дней: дальше - владельцу (предел убытка)
PHASH_THRESHOLD = 6                   # из 256 бит: пережатая/уменьшенная копия того же снимка
DUP_DAYS = 400
MODEL_TIMEOUT = 25
MAX_IMAGE_BYTES = 3 * 1024 * 1024

PDF_EDITORS = (
    "ilovepdf", "smallpdf", "sejda", "pdfescape", "pdffiller", "pdf-xchange", "phantompdf", "foxit pdf editor",
    "photoshop", "illustrator", "canva", "microsoft word", "microsoft® word", "libreoffice", "openoffice", "nitro",
    "acrobat pro", "acrobat dc", "pdf candy", "pdf24", "inkscape", "gimp", "pixelmator", "affinity",
)


# --------------------------------------------------------------------------- файлы и отпечатки

def kind_of(data: bytes) -> Optional[str]:
    """jpg / png / webp / pdf по первым байтам, иначе None."""
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:5] == b"%PDF-" or b"%PDF-" in data[:1024]:
        return "pdf"
    return None


def dhash256(data: bytes) -> str:
    """Перцептивный отпечаток: 16x16 разностей яркости по строкам (256 бит, hex). Без Pillow - пусто."""
    try:
        from PIL import Image
    except Exception:
        return ""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("L")
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            small = img.resize((17, 16), resample)
            px = list(small.tobytes())          # режим "L": байт на точку
    except Exception:
        return ""
    bits = 0
    for row in range(16):
        for col in range(16):
            bits = (bits << 1) | (1 if px[row * 17 + col] > px[row * 17 + col + 1] else 0)
    return f"{bits:064x}"


def hamming(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return 256


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


@dataclass
class Fingerprint:
    sha256: str = ""
    unique_id: str = ""
    phash: str = ""
    text_hash: str = ""


def fingerprint(data: bytes, kind: Optional[str], unique_id: str = "", pdf_plain: str = "") -> Fingerprint:
    fp = Fingerprint(sha256=hashlib.sha256(data or b"").hexdigest(), unique_id=str(unique_id or ""))
    if kind in ("jpg", "png", "webp"):
        fp.phash = dhash256(data)
    if kind == "pdf" and pdf_plain.strip():
        fp.text_hash = hashlib.sha256(_norm_text(pdf_plain).encode("utf-8")).hexdigest()
    return fp


def pdf_text(data: bytes) -> Tuple[str, List[str]]:
    """(текст первых страниц, признаки правки). Текст без модели: pypdf, если он есть в образе."""
    signs: List[str] = []
    if data.count(b"%%EOF") > 1:
        signs.append("pdf_revisions")
    producer = ""
    text = ""
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(data))
        meta = reader.metadata or {}
        producer = " ".join(str(meta.get(k) or "") for k in ("/Producer", "/Creator"))
        created, modified = str(meta.get("/CreationDate") or ""), str(meta.get("/ModDate") or "")
        if created and modified and _pdf_date(modified) and _pdf_date(created) \
                and _pdf_date(modified) - _pdf_date(created) > timedelta(minutes=5):
            signs.append("pdf_modified")
        parts = []
        for page in list(reader.pages)[:3]:
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                continue
        text = "\n".join(parts)
    except ImportError:
        logger.info("receipt_check: pypdf is not installed, PDF text is not read")
    except Exception:
        logger.info("receipt_check: could not read the PDF", exc_info=True)
    if not producer:
        found = re.findall(rb"/(?:Producer|Creator)\s*\(([^)]{0,200})\)", data[:200000])
        producer = " ".join(x.decode("latin-1", "ignore") for x in found)
    low = producer.lower()
    for name in PDF_EDITORS:
        if name in low:
            signs.append("pdf_editor:" + name)
            break
    return text, signs


def _pdf_date(raw: str) -> Optional[datetime]:
    m = re.search(r"(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", raw or "")
    if not m:
        return None
    try:
        parts = [int(x) if x else 0 for x in m.groups()]
        return datetime(parts[0], parts[1], parts[2], parts[3], parts[4], parts[5])
    except ValueError:
        return None


# --------------------------------------------------------------------------- модель

PROMPT = """You check a payment receipt: a screenshot or a bank-generated PDF of a money transfer from a Ukrainian bank app
(monobank, PrivatBank, PUMB, Oschadbank, A-Bank, Sense, Raiffeisen and others).
Return ONLY one JSON object, no prose, with exactly these keys:
{"is_receipt": true|false,
 "status": "success"|"pending"|"failed"|"unknown",
 "amount": number|null, "commission": number|null, "total": number|null, "currency": "UAH"|"EUR"|"USD"|...|null,
 "datetime": "YYYY-MM-DD HH:MM"|"YYYY-MM-DD"|null,
 "recipient_name": string|null, "recipient_card_last4": string|null,
 "payer_name": string|null, "payer_card_last4": string|null,
 "bank": string|null, "operation_id": string|null,
 "font_consistent": true|false, "background_uniform": true|false,
 "unclear": [field names], "edit_signs": [short strings], "looks_genuine": true|false}
Before answering, look closely at the big amount, the date and the recipient:
- font_consistent: false if any of them uses a different typeface than similar text on the same receipt (serif vs
  sans-serif, other digit shapes), other weight, size, colour, letter spacing or baseline; true otherwise.
- background_uniform: false if behind any of them there is a rectangle or patch whose shade, texture, noise or
  edges differ from the surrounding background (signs of pasting over); true otherwise.
Today is {today} (Kyiv time). Dates up to today are normal: do NOT treat the date or the year as a sign of
editing or as suspicious, the bot checks dates itself.
Rules:
- Never guess. A field that is printed but cut off, blurred or ambiguous is null AND its name goes to "unclear".
  A field that is simply not printed on this receipt (many receipts have no total or no fee) is null and is NOT
  listed in "unclear".
- amount = the sum the recipient gets, without any fee; commission = the fee if shown separately; total = the total
  debited if shown. Numbers only (250.00 -> 250).
- datetime = date and time of the operation exactly as printed (not the time the screenshot was taken, not the phone
  status bar clock). Convert month names to numbers.
- status: success for Успішно/Успешно/Виконано/Зараховано/Проведено/Completed; pending for В обробці/Обробляється/
  Очікує/В процесі/Pending; failed for Відхилено/Помилка/Скасовано/Declined/Failed; unknown if nothing is shown.
- recipient_name and payer_name exactly as printed, original alphabet. Card or account numbers: only the last 4 visible
  digits ("**** 1234" -> "1234", IBAN -> its last 4 digits).
- operation_id: receipt/transaction/reference number if printed (Номер квитанції, ID операції, Код), else null.
- edit_signs: concrete visual signs that the image was edited: different font, size, colour, weight or alignment in the
  amount, date or name; blur, pixels or a patch of other background around digits; something pasted over or cut out;
  numbers that do not add up. Empty list if none.
- looks_genuine: true only for an unedited screenshot of a bank app or a bank-generated receipt; false for a hand-made
  picture, a photo of paper with handwriting, a template, a chat message, or anything that is not a bank receipt.
- is_receipt: false if this is not a payment receipt at all."""


def _image_for_model(data: bytes, kind: str) -> Tuple[bytes, str]:
    mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(kind, "image/jpeg")
    if len(data) <= MAX_IMAGE_BYTES:
        return data, mime
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail((2000, 2000))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=90)
            return out.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


def _post(url: str, key: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_json_answer(text: str) -> Optional[dict]:
    if not text:
        return None
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def ask_model(url: str, key: str, models: Sequence[str], *, image: Optional[bytes] = None, kind: str = "",
              text: str = "", timeout: int = MODEL_TIMEOUT, post: Callable = _post) -> Tuple[Optional[dict], str]:
    """(разобранный JSON, модель). Все модели молчат или отвечают не JSON - (None, "")."""
    if not url:
        return None, ""
    today = datetime.now(timezone.utc).astimezone(_tz(DEFAULT_TZ)).strftime("%Y-%m-%d")
    prompt = PROMPT.replace("{today}", today)
    if image is not None:
        data, mime = _image_for_model(image, kind)
        content: Any = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}},
        ]
    else:
        content = prompt + "\n\nThe receipt is a PDF; its extracted text follows. There is no picture: set looks_genuine, " \
                           "font_consistent and background_uniform to true unless the text itself is inconsistent, and list in edit_signs only contradictions " \
                           "found in the text.\n\n---\n" + (text or "")[:6000]
    for model in models:
        payload = {"model": model, "stream": False, "temperature": 0, "max_tokens": 700,
                   "messages": [{"role": "user", "content": content}]}
        try:
            answer = post(url, key, payload, timeout)
            raw = answer["choices"][0]["message"]["content"]
            if isinstance(raw, list):   # некоторые провайдеры отдают части
                raw = "".join(str(p.get("text", "")) for p in raw if isinstance(p, dict))
            parsed = parse_json_answer(str(raw or ""))
            if parsed is not None:
                return parsed, model
            logger.info("receipt_check: %s answered without JSON", model)
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.info("receipt_check: model %s failed: %s %s", model, type(exc).__name__, getattr(exc, "code", ""))
    return None, ""


# --------------------------------------------------------------------------- прочитанное

def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^\d,.\-]", "", str(value).replace(" ", "").replace(" ", ""))
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _yes(value: Any) -> bool:
    """Строго «да»: true или строка "true"/"yes". Строка "false" - НЕ да (bool("false") было бы True)."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "yes", "1")


def _no(value: Any) -> bool:
    """Строго «нет»: false или строка "false"/"no"."""
    if isinstance(value, bool):
        return not value
    return str(value).strip().lower() in ("false", "no", "0") if value is not None else False


def _str_list(value: Any) -> List[str]:
    """Список строк из ответа модели; строка "amount, date" - тоже список (иначе сомнение модели терялось)."""
    if value is None or value is False:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r"[,;]", str(value)) if x.strip()]


def _digits4(value: Any) -> str:
    d = re.sub(r"\D", "", str(value or ""))
    return d[-4:] if len(d) >= 4 else ""


@dataclass
class Reading:
    is_receipt: bool = False
    status: str = "unknown"
    amount: Optional[float] = None
    commission: Optional[float] = None
    total: Optional[float] = None
    currency: str = ""
    datetime: str = ""
    recipient_name: str = ""
    recipient_card_last4: str = ""
    payer_name: str = ""
    payer_card_last4: str = ""
    bank: str = ""
    operation_id: str = ""
    unclear: List[str] = field(default_factory=list)
    edit_signs: List[str] = field(default_factory=list)
    looks_genuine: bool = False

    @classmethod
    def from_model(cls, data: dict) -> "Reading":
        status = str(data.get("status") or "unknown").strip().lower()
        if status not in ("success", "pending", "failed"):
            status = "unknown"
        cur = str(data.get("currency") or "").strip().upper()
        cur = {"ГРН": "UAH", "₴": "UAH", "UAN": "UAH", "HRN": "UAH", "€": "EUR", "$": "USD"}.get(cur, cur)
        unclear = _str_list(data.get("unclear"))
        signs = _str_list(data.get("edit_signs"))
        # Прямые вопросы про шрифт и фон суммы: «нет» на любой - это признак правки.
        if _no(data.get("font_consistent")):
            signs = ["font differs around amount/date/name"] + list(signs)
        if _no(data.get("background_uniform")):
            signs = ["background patch behind amount/date/name"] + list(signs)
        return cls(
            is_receipt=_yes(data.get("is_receipt")),
            status=status,
            amount=_num(data.get("amount")),
            commission=_num(data.get("commission")),
            total=_num(data.get("total")),
            currency=cur,
            datetime=str(data.get("datetime") or "").strip(),
            recipient_name=str(data.get("recipient_name") or "").strip()[:80],
            recipient_card_last4=_digits4(data.get("recipient_card_last4")),
            payer_name=str(data.get("payer_name") or "").strip()[:80],
            payer_card_last4=_digits4(data.get("payer_card_last4")),
            bank=str(data.get("bank") or "").strip()[:40],
            operation_id=str(data.get("operation_id") or "").strip()[:64],
            unclear=[x[:30] for x in unclear][:10],
            edit_signs=[x[:120] for x in signs][:5],
            looks_genuine=_yes(data.get("looks_genuine")),
        )

    def paid_amount(self) -> Optional[float]:
        """Сумма получателю: прочитанная amount, иначе total минус показанная комиссия.
        Знак не важен: списание в банке часто показано как «-250,00»."""
        if self.amount is not None:
            return abs(self.amount)
        if self.total is not None:
            return abs(self.total) - abs(self.commission or 0.0)
        return None

    def op_key(self) -> str:
        key = re.sub(r"[^0-9A-Za-zА-Яа-яІіЇїЄєҐґ]", "", self.operation_id or "").upper()
        return key if len(key) >= 5 else ""

    def minute_key(self) -> str:
        return self.datetime if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", self.datetime or "") else ""


# --------------------------------------------------------------------------- получатель

_UA = str.maketrans({"ё": "е", "є": "е", "э": "е", "і": "и", "ї": "и", "ы": "и", "й": "и", "ґ": "г",
                     "ъ": "", "ь": "", "'": "", "’": "", "`": "", "ʼ": ""})
_LAT = {"а": "a", "б": "b", "в": "v", "г": "h", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "y", "к": "k",
        "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
        "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ю": "iu", "я": "ia"}


def _name_tokens(name: str) -> List[str]:
    low = (name or "").lower().translate(_UA)
    return [t for t in re.split(r"[^a-zа-я]+", low) if t]


def _latin(token: str) -> str:
    return "".join(_LAT.get(ch, ch) for ch in token)


def _same_word(a: str, b: str) -> bool:
    """Слова совпадают с точностью до транслитерации и одной опечатки (для слов от 6 букв)."""
    if not a or not b:
        return False
    a2, b2 = _latin(a), _latin(b)
    if a == b or a2 == b2:
        return True
    for x, y in ((a, b), (a2, b2)):
        if min(len(x), len(y)) >= 6 and abs(len(x) - len(y)) <= 1 and _edit1(x, y):
            return True
    return False


def _edit1(x: str, y: str) -> bool:
    if len(x) == len(y):
        return sum(1 for p, q in zip(x, y) if p != q) <= 1
    if len(x) > len(y):
        x, y = y, x
    for i in range(len(y)):
        if y[:i] + y[i + 1:] == x:
            return True
    return False


def _initial(token: str) -> str:
    return _latin(token)[:1]


def name_match(read: str, expected_forms: Iterable[str]) -> str:
    """'full' / 'initials' / 'none' / 'absent'.
    expected: «Фамилия И.» или «Фамилия Имя» (первое слово от 3 букв - фамилия). full: фамилия целиком,
    либо имя целиком + первая буква фамилии («Валерій М.»). initials: только первые буквы имени и фамилии."""
    tokens = _name_tokens(read)
    if not tokens:
        return "absent"
    best = "none"
    for form in expected_forms:
        exp = _name_tokens(form)
        if not exp:
            continue
        surname = next((t for t in exp if len(t) >= 3), exp[0])
        others = [t for t in exp if t != surname]
        first = next((t for t in others if len(t) >= 2), "")
        first_initial = _initial(others[0]) if others else ""
        if any(_same_word(t, surname) for t in tokens):
            return "full"
        long_tokens = [t for t in tokens if len(t) >= 2]
        short_tokens = [t for t in tokens if len(t) == 1]
        surname_initial_ok = any(_latin(t)[:1] == _initial(surname) or t == surname[:1] for t in short_tokens)
        if first and surname_initial_ok and any(_same_word(t, first) for t in long_tokens):
            return "full"
        if surname_initial_ok and first_initial and any(_initial(t) == first_initial for t in long_tokens):
            best = "initials"
    return best


# --------------------------------------------------------------------------- сверка

@dataclass
class Expected:
    amount: float
    currency: str = "UAH"
    payee_names: List[str] = field(default_factory=list)
    card_last4: str = ""
    chosen_at: Optional[datetime] = None     # когда человек выбрал пакет (UTC, naive или aware)


@dataclass
class Rules:
    max_age_hours: int = MAX_AGE_HOURS
    tz: str = DEFAULT_TZ
    max_amount: float = 0.0                  # 0 - без предела
    max_per_30d: int = 2
    phash_threshold: int = PHASH_THRESHOLD
    max_total_7d: int = MAX_TOTAL_7D         # всех автооплат этого бота за 7 дней; меньше 0 - без предела


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        try:
            import pytz

            return pytz.timezone(name)
        except Exception:
            return timezone(timedelta(hours=2))


def _aware_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def receipt_time_utc(reading: Reading, tz_name: str = DEFAULT_TZ) -> Optional[datetime]:
    if not reading.minute_key():
        return None
    local = datetime.strptime(reading.minute_key(), "%Y-%m-%d %H:%M")
    zone = _tz(tz_name)
    if hasattr(zone, "localize"):
        aware = zone.localize(local)
    else:
        aware = local.replace(tzinfo=zone)
    return aware.astimezone(timezone.utc)


def _money(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.2f}"


# «Нечётко» имеет значение только для полей, от которых зависит решение (комиссия, итог, банк - нет).
KEY_FIELDS = frozenset({"amount", "currency", "datetime", "status", "recipient_name", "recipient_card_last4",
                        "operation_id", "payer_card_last4"})


def compare(reading: Reading, expected: Expected, rules: Rules, now: Optional[datetime] = None) -> List[Tuple[str, dict]]:
    """Причины, по которым чек НЕ принимается сам (пусто - всё сошлось). Каждая причина - (код, параметры)."""
    now = _aware_utc(now) or datetime.now(timezone.utc)
    out: List[Tuple[str, dict]] = []
    if not reading.is_receipt:
        return [("not_receipt", {})]
    if reading.status == "pending":
        out.append(("status_pending", {}))
    elif reading.status == "failed":
        out.append(("status_failed", {}))
    elif reading.status != "success":
        out.append(("status_unknown", {}))
    paid = reading.paid_amount()
    if paid is None:
        out.append(("amount_missing", {}))
    elif abs(paid - float(expected.amount)) >= 0.005:
        out.append(("amount_diff", {"got": _money(paid), "exp": _money(float(expected.amount))}))
    if reading.currency and reading.currency != expected.currency:
        out.append(("currency", {"cur": reading.currency}))
    elif not reading.currency:
        out.append(("currency_missing", {}))
    when = receipt_time_utc(reading, rules.tz)
    if when is None:
        out.append(("time_missing", {}))
    else:
        if when > now + FUTURE_SLACK:
            out.append(("date_future", {}))
        elif now - when > timedelta(hours=rules.max_age_hours):
            hours = int((now - when).total_seconds() // 3600)
            out.append(("date_old", {"days": hours // 24, "hours": hours}))
        chosen = _aware_utc(expected.chosen_at)
        if chosen is not None and when < chosen - BEFORE_CHOICE_SLACK:
            out.append(("before_choice", {}))
    card_read = reading.recipient_card_last4
    level = name_match(reading.recipient_name, expected.payee_names) if expected.payee_names else "absent"
    card_ok = bool(expected.card_last4) and card_read == expected.card_last4
    if card_read and expected.card_last4 and card_read != expected.card_last4:
        out.append(("payee_card", {"got": card_read, "exp": expected.card_last4}))
    elif level == "none":
        out.append(("payee_name", {"got": reading.recipient_name[:40]}))
    elif not card_ok and level != "full":
        out.append(("payee_initials" if level == "initials" else "payee_missing", {}))
    unclear = [f for f in reading.unclear if f.strip().lower() in KEY_FIELDS]
    if unclear:
        out.append(("unclear", {"fields": ", ".join(unclear[:4])}))
    if reading.edit_signs:
        out.append(("edited", {"sign": reading.edit_signs[0][:80]}))
    if not reading.looks_genuine:
        out.append(("not_genuine", {}))
    return out


# --------------------------------------------------------------------------- тексты владельцу

TEXTS = {
    "uk": {
        "not_receipt": "не схоже на квитанцію",
        "status_pending": "операція ще в обробці",
        "status_failed": "операцію відхилено",
        "status_unknown": "не видно, що переказ успішний",
        "amount_missing": "суму не видно",
        "amount_diff": "сума {got} замість {exp}",
        "currency": "валюта {cur}, а не грн",
        "currency_missing": "валюту не видно",
        "time_missing": "дату й час операції не видно",
        "date_future": "дата в майбутньому",
        "date_old": "дата {days} дн. тому",
        "date_old_h": "дата {hours} год тому",
        "before_choice": "оплата раніше, ніж обрано пакет",
        "payee_card": "картка отримувача *{got}, а не *{exp}",
        "payee_name": "отримувач інший: {got}",
        "payee_initials": "отримувач лише ініціалами, без картки",
        "payee_missing": "отримувача не видно",
        "unclear": "нечітко: {fields}",
        "edited": "схоже на правку: {sign}",
        "not_genuine": "модель сумнівається, що це справжня квитанція",
        "duplicate": "чек уже був {date} ({where})",
        "limit_count": "вже {n} автооплат за 30 днів",
        "limit_sum": "сума більша за межу автоприйому ({max} грн)",
        "limit_total": "вже {n} автооплат за 7 днів у боті",
        "referral": "оплата за запрошенням: вирішуєш ти",
        "new_client": "новий клієнт: приклад реклами дивишся ти",
        "model_down": "модель недоступна",
        "pdf_no_text": "PDF без тексту",
        "pdf_revisions": "PDF змінювали після створення",
        "pdf_modified": "PDF змінювали після створення",
        "pdf_editor": "PDF зроблено в редакторі ({name})",
        "format": "файл не читаю (формат)",
        "download": "файл не завантажився",
        "peer_unreadable": "журнал іншого бота недоступний",
        "not_open": "оплата вже не чекає чека",
        "approve_failed": "не вийшло видати саме",
        "where.potsdambot": "житло", "where.adbot": "реклама",
        "shadow_yes": "🤖 Я б прийняв сам.",
        "shadow_no": "🤖 Я б не прийняв: {why}.",
        "auto_no": "🤖 Не прийняв сам: {why}.",
    },
    "ru": {
        "not_receipt": "не похоже на квитанцию",
        "status_pending": "операция ещё в обработке",
        "status_failed": "операция отклонена",
        "status_unknown": "не видно, что перевод успешный",
        "amount_missing": "сумму не видно",
        "amount_diff": "сумма {got} вместо {exp}",
        "currency": "валюта {cur}, а не грн",
        "currency_missing": "валюту не видно",
        "time_missing": "дату и время операции не видно",
        "date_future": "дата в будущем",
        "date_old": "дата {days} дн. назад",
        "date_old_h": "дата {hours} ч назад",
        "before_choice": "оплата раньше, чем выбран пакет",
        "payee_card": "карта получателя *{got}, а не *{exp}",
        "payee_name": "получатель другой: {got}",
        "payee_initials": "получатель только инициалами, без карты",
        "payee_missing": "получателя не видно",
        "unclear": "нечётко: {fields}",
        "edited": "похоже на правку: {sign}",
        "not_genuine": "модель сомневается, что это настоящая квитанция",
        "duplicate": "чек уже был {date} ({where})",
        "limit_count": "уже {n} автооплат за 30 дней",
        "limit_sum": "сумма больше предела автоприёма ({max} грн)",
        "limit_total": "уже {n} автооплат за 7 дней в боте",
        "referral": "оплата по приглашению: решаешь ты",
        "new_client": "новый клиент: пример рекламы смотришь ты",
        "model_down": "модель недоступна",
        "pdf_no_text": "PDF без текста",
        "pdf_revisions": "PDF меняли после создания",
        "pdf_modified": "PDF меняли после создания",
        "pdf_editor": "PDF сделан в редакторе ({name})",
        "format": "файл не читаю (формат)",
        "download": "файл не скачался",
        "peer_unreadable": "журнал другого бота недоступен",
        "not_open": "оплата уже не ждёт чека",
        "approve_failed": "не вышло выдать самому",
        "where.potsdambot": "жильё", "where.adbot": "реклама",
        "shadow_yes": "🤖 Я бы принял сам.",
        "shadow_no": "🤖 Я бы не принял: {why}.",
        "auto_no": "🤖 Не принял сам: {why}.",
    },
}


def reason_text(code: str, params: dict, lang: str = "ru") -> str:
    texts = TEXTS.get(lang, TEXTS["ru"])
    if code == "date_old" and int(params.get("days", 0)) < 1:
        code = "date_old_h"
    if code.startswith("pdf_editor:"):
        return texts["pdf_editor"].format(name=code.split(":", 1)[1])
    if code == "duplicate":
        bot = str(params.get("bot", ""))
        params = dict(params, where=texts.get("where." + bot, bot))
    template = texts.get(code, code)
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template


def reasons_text(reasons: Sequence[Tuple[str, dict]], lang: str = "ru", limit: int = 3) -> str:
    seen, parts = set(), []
    for code, params in reasons:
        text = reason_text(code, params, lang)
        if text not in seen:
            seen.add(text)
            parts.append(text)
    more = len(parts) - limit
    return "; ".join(parts[:limit]) + (f" (+{more})" if more > 0 else "")


def owner_line(mode: str, reasons: Sequence[Tuple[str, dict]], lang: str = "ru") -> str:
    """Строка для карточки владельцу. off - пусто; shadow - «я бы принял / не принял: …»; auto - «не принял сам: …»."""
    texts = TEXTS.get(lang, TEXTS["ru"])
    if mode == "shadow":
        return texts["shadow_yes"] if not reasons else texts["shadow_no"].format(why=reasons_text(reasons, lang))
    if mode == "auto" and reasons:
        return texts["auto_no"].format(why=reasons_text(reasons, lang))
    return ""


# --------------------------------------------------------------------------- журнал

SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_auto_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bot           TEXT    NOT NULL,
    payment_id    INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    created_at    TEXT    NOT NULL,
    mode          TEXT    NOT NULL,
    decision      TEXT    NOT NULL,      -- auto_approved | owner | shadow_yes | shadow_no
    reasons       TEXT    NOT NULL DEFAULT '[]',
    reading       TEXT    NOT NULL DEFAULT '{}',
    expected      TEXT    NOT NULL DEFAULT '{}',
    amount        REAL,
    model         TEXT    NOT NULL DEFAULT '',
    snapshot      TEXT    NOT NULL DEFAULT '',   -- состояние до автоприёма (для отката)
    outcome       TEXT    NOT NULL DEFAULT '',
    rolled_back_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pay_auto_log_user ON pay_auto_log(user_id, decision, created_at);
CREATE INDEX IF NOT EXISTS idx_pay_auto_log_payment ON pay_auto_log(bot, payment_id);
CREATE TABLE IF NOT EXISTS pay_receipts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bot         TEXT    NOT NULL,
    payment_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    log_id      INTEGER,
    seen_at     TEXT    NOT NULL,
    amount      REAL,
    dt_minute   TEXT    NOT NULL DEFAULT '',
    payer_last4 TEXT    NOT NULL DEFAULT '',
    op_key      TEXT    NOT NULL DEFAULT '',
    sha256      TEXT    NOT NULL DEFAULT '',
    unique_id   TEXT    NOT NULL DEFAULT '',
    phash       TEXT    NOT NULL DEFAULT '',
    text_hash   TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pay_receipts_seen ON pay_receipts(seen_at);
CREATE TABLE IF NOT EXISTS pay_auto_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _iso(value: Optional[datetime] = None) -> str:
    value = _aware_utc(value) or datetime.now(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(raw)[:20], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


class PeerUnreadable(Exception):
    pass


class Journal:
    """Свой файл sqlite (пишет только этот бот) + чужие файлы на чтение (журналы другого бота)."""

    def __init__(self, path: str, bot: str, peers: Sequence[str] = ()) -> None:
        self.path = path
        self.bot = bot
        self.peers = [p for p in peers if p and os.path.abspath(p) != os.path.abspath(path)]
        self._lock = threading.Lock()
        self._ready = False

    # -- служебное
    def _conn(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        if not self._ready:
            conn.executescript(SCHEMA)
            conn.commit()
            self._ready = True
        return conn

    def _write(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute(sql, args)
                conn.commit()
                return int(cur.lastrowid or cur.rowcount or 0)
            finally:
                conn.close()

    def _read(self, sql: str, args: tuple = ()) -> List[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def _peer_rows(self, sql: str, args: tuple = ()) -> List[sqlite3.Row]:
        rows: List[sqlite3.Row] = []
        for peer in self.peers:
            if not os.path.exists(peer):
                continue          # другой бот ещё ни одного чека не прочитал (или журнал не подключён)
            try:
                conn = sqlite3.connect(f"file:{peer}?mode=ro", uri=True, timeout=3)
                conn.row_factory = sqlite3.Row
                try:
                    rows.extend(conn.execute(sql, args).fetchall())
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                if "no such table" in str(exc):
                    continue
                raise PeerUnreadable(str(exc)) from exc
        return rows

    # -- настройки (Потсдамбот; рекламный бот держит их в своей таблице settings)
    def get_setting(self, key: str) -> Optional[str]:
        rows = self._read("SELECT value FROM pay_auto_settings WHERE key = ?", (key,))
        return str(rows[0]["value"]) if rows else None

    def set_setting(self, key: str, value: str) -> None:
        self._write("INSERT INTO pay_auto_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))

    # -- решения
    def log(self, *, payment_id: int, user_id: int, mode: str, decision: str, reasons: Sequence[Tuple[str, dict]],
            reading: Optional[Reading], expected: Optional[Expected], model: str = "", snapshot: str = "",
            outcome: str = "", now: Optional[datetime] = None) -> int:
        exp = asdict(expected) if expected else {}
        if exp.get("chosen_at"):
            exp["chosen_at"] = _iso(exp["chosen_at"])
        exp.pop("payee_names", None)          # реквизиты владельца в журнал не пишем: они и так в настройках
        exp.pop("card_last4", None)
        return self._write(
            "INSERT INTO pay_auto_log (bot, payment_id, user_id, created_at, mode, decision, reasons, reading, expected, "
            "amount, model, snapshot, outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.bot, int(payment_id), int(user_id), _iso(now), mode, decision,
             json.dumps([[c, p] for c, p in reasons], ensure_ascii=False),
             json.dumps(asdict(reading) if reading else {}, ensure_ascii=False),
             json.dumps(exp, ensure_ascii=False),
             float(expected.amount) if expected else None, model, snapshot, outcome),
        )

    def set_outcome(self, log_id: int, decision: str, outcome: str = "") -> None:
        self._write("UPDATE pay_auto_log SET decision = ?, outcome = ? WHERE id = ?", (decision, outcome[:500], int(log_id)))

    def finish(self, log_id: int, *, decision: str, reasons: Sequence[Tuple[str, dict]], reading: Optional[Reading],
               model: str = "", snapshot: str = "", outcome: str = "") -> None:
        """Запись «checking» (создана при получении чека) получает итог."""
        self._write(
            "UPDATE pay_auto_log SET decision = ?, reasons = ?, reading = ?, model = ?, snapshot = ?, outcome = ? WHERE id = ?",
            (decision, json.dumps([[c, p] for c, p in reasons], ensure_ascii=False),
             json.dumps(asdict(reading) if reading else {}, ensure_ascii=False), model, snapshot, outcome[:500],
             int(log_id)))

    def stale_checking(self, older_than: timedelta, now: Optional[datetime] = None) -> List[sqlite3.Row]:
        """Чеки, проверка которых не закончилась (бот перезапустился посреди) - их надо отдать владельцу."""
        cutoff = _iso((_aware_utc(now) or datetime.now(timezone.utc)) - older_than)
        return self._read("SELECT * FROM pay_auto_log WHERE bot = ? AND decision = 'checking' AND created_at < ? "
                          "ORDER BY id", (self.bot, cutoff))

    def get(self, log_id: int) -> Optional[sqlite3.Row]:
        rows = self._read("SELECT * FROM pay_auto_log WHERE id = ?", (int(log_id),))
        return rows[0] if rows else None

    def has_decision(self, payment_id: int) -> bool:
        return bool(self._read("SELECT 1 FROM pay_auto_log WHERE bot = ? AND payment_id = ? LIMIT 1",
                               (self.bot, int(payment_id))))

    def mark_rolled_back(self, log_id: int, outcome: str = "", now: Optional[datetime] = None) -> bool:
        return self._write("UPDATE pay_auto_log SET rolled_back_at = ?, outcome = ? WHERE id = ? AND rolled_back_at IS NULL "
                           "AND decision = 'auto_approved'", (_iso(now), outcome[:500], int(log_id))) > 0

    def auto_count(self, user_id: int, days: int = 30, now: Optional[datetime] = None) -> int:
        since = _iso((_aware_utc(now) or datetime.now(timezone.utc)) - timedelta(days=days))
        sql = ("SELECT COUNT(*) AS n FROM pay_auto_log WHERE user_id = ? AND decision = 'auto_approved' "
               "AND rolled_back_at IS NULL AND created_at >= ?")
        own = int(self._read(sql, (int(user_id), since))[0]["n"])
        try:
            peer = sum(int(r["n"]) for r in self._peer_rows(sql, (int(user_id), since)))
        except PeerUnreadable:
            peer = 0
        return own + peer

    def auto_count_bot(self, days: int = 7, now: Optional[datetime] = None) -> int:
        """Все автооплаты этого бота за `days` дней (общий предел: сколько может пройти фальшивых за неделю)."""
        since = _iso((_aware_utc(now) or datetime.now(timezone.utc)) - timedelta(days=days))
        return int(self._read("SELECT COUNT(*) AS n FROM pay_auto_log WHERE bot = ? AND decision = 'auto_approved' "
                              "AND rolled_back_at IS NULL AND created_at >= ?", (self.bot, since))[0]["n"])

    def auto_list(self, since: datetime, until: Optional[datetime] = None) -> List[sqlite3.Row]:
        until = until or datetime.now(timezone.utc) + timedelta(days=1)
        return self._read("SELECT * FROM pay_auto_log WHERE decision = 'auto_approved' AND created_at >= ? "
                          "AND created_at < ? ORDER BY id", (_iso(since), _iso(until)))

    def day_stats(self, since: datetime, until: Optional[datetime] = None) -> Dict[str, Any]:
        """{'auto': N, 'auto_sum': грн, 'owner': M, 'shadow_yes': .., 'shadow_no': ..} за окно."""
        return _stats(self._read(STATS_SQL, _stats_args(since, until)))

    # -- чеки (повторы в обоих ботах)
    def remember(self, *, payment_id: int, user_id: int, log_id: Optional[int], reading: Optional[Reading],
                 fp: Fingerprint, now: Optional[datetime] = None) -> None:
        self._write(
            "INSERT INTO pay_receipts (bot, payment_id, user_id, log_id, seen_at, amount, dt_minute, payer_last4, op_key, "
            "sha256, unique_id, phash, text_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.bot, int(payment_id), int(user_id), log_id, _iso(now),
             reading.paid_amount() if reading else None, reading.minute_key() if reading else "",
             reading.payer_card_last4 if reading else "", reading.op_key() if reading else "",
             fp.sha256, fp.unique_id, fp.phash, fp.text_hash),
        )

    def find_duplicate(self, payment_id: int, reading: Optional[Reading], fp: Fingerprint,
                       threshold: int = PHASH_THRESHOLD, now: Optional[datetime] = None) -> Optional[Tuple[str, str]]:
        """(дата «дд.мм», бот) первого чека другой оплаты, совпавшего по номеру операции, по связке «сумма +
        минута + карта плательщика», по файлу или по перцептивному отпечатку. Иначе None.
        Чужой журнал есть, но не читается - PeerUnreadable (тогда владельцу)."""
        since = _iso((_aware_utc(now) or datetime.now(timezone.utc)) - timedelta(days=DUP_DAYS))
        sql = "SELECT * FROM pay_receipts WHERE seen_at >= ? ORDER BY id"
        rows = [(r, True) for r in self._read(sql, (since,))] + [(r, False) for r in self._peer_rows(sql, (since,))]
        op = reading.op_key() if reading else ""
        minute = reading.minute_key() if reading else ""
        paid = reading.paid_amount() if reading else None
        payer = reading.payer_card_last4 if reading else ""
        for row, own in rows:
            if own and row["bot"] == self.bot and int(row["payment_id"]) == int(payment_id):
                continue          # та же оплата: человек прислал чек ещё раз
            same = False
            if op and row["op_key"] == op:
                same = True
            elif fp.sha256 and row["sha256"] == fp.sha256:
                same = True
            elif fp.unique_id and row["unique_id"] == fp.unique_id:
                same = True
            elif fp.text_hash and row["text_hash"] == fp.text_hash:
                same = True
            elif minute and payer and paid is not None and row["dt_minute"] == minute and row["payer_last4"] == payer \
                    and row["amount"] is not None and abs(float(row["amount"]) - paid) < 0.005:
                same = True
            elif minute and paid is not None and row["dt_minute"] == minute and not (payer and row["payer_last4"]) \
                    and not (op and row["op_key"]) \
                    and row["amount"] is not None and abs(float(row["amount"]) - paid) < 0.005:
                # Обрезанная или переснятая копия чека без номера операции и без карты плательщика: отпечаток
                # картинки её не ловит (обрезка 20 бит из 256). Та же сумма в ту же минуту - владельцу.
                same = True
            elif fp.phash and row["phash"] and hamming(fp.phash, row["phash"]) <= threshold \
                    and not (op and row["op_key"] and row["op_key"] != op) \
                    and not (minute and row["dt_minute"] and row["dt_minute"] != minute):
                # Снимок целиком не отличает пережатую копию от другого чека того же банка (у них разные
                # только цифры, замер 23.12: копия 1 бит, другой чек 0-4 бита из 256). Поэтому похожая
                # картинка - повтор, только если номер операции и минута не доказывают, что это другой чек.
                same = True
            if same:
                when = _parse_iso(row["seen_at"])
                return (when.strftime("%d.%m") if when else "?"), str(row["bot"])
        return None


STATS_SQL = ("SELECT decision, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM pay_auto_log "
             "WHERE created_at >= ? AND created_at < ? AND rolled_back_at IS NULL GROUP BY decision")


def _stats_args(since: datetime, until: Optional[datetime]) -> tuple:
    return _iso(since), _iso(until or datetime.now(timezone.utc) + timedelta(days=1))


def _stats(rows: Iterable[Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"auto": 0, "auto_sum": 0.0, "owner": 0, "shadow_yes": 0, "shadow_no": 0}
    for row in rows:
        key = "auto" if row["decision"] == "auto_approved" else row["decision"]
        if key in out:
            out[key] += int(row["n"])
        if key == "auto":
            out["auto_sum"] += float(row["s"] or 0)
    return out


def peer_stats(path: str, since: datetime, until: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """То же по журналу другого бота (только чтение). Нет файла или не читается - None."""
    if not path or not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            return _stats(conn.execute(STATS_SQL, _stats_args(since, until)).fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return None


# --------------------------------------------------------------------------- проверка целиком

@dataclass
class Verdict:
    reasons: List[Tuple[str, dict]] = field(default_factory=list)
    reading: Optional[Reading] = None
    fp: Fingerprint = field(default_factory=Fingerprint)
    model: str = ""

    @property
    def accept(self) -> bool:
        return not self.reasons


@dataclass
class Gateway:
    url: str
    key: str = ""
    models: Sequence[str] = DEFAULT_MODELS
    timeout: int = MODEL_TIMEOUT


def check(data: Optional[bytes], *, unique_id: str, payment_id: int, user_id: int, expected: Expected, rules: Rules,
          gateway: Gateway, journal: Journal, extra: Sequence[Tuple[str, dict]] = (),
          now: Optional[datetime] = None, ask: Optional[Callable] = None,
          remember: bool = False, log_id: Optional[int] = None) -> Verdict:
    """Полная проверка одного файла. `extra` - причины бота до модели (новый клиент, запрошенный друг...).
    Модель вызывается всегда (кроме нечитаемого файла): журнал повторов нужен и для чеков, которые решает владелец.
    remember=True: чек записывается в журнал ДО поиска повторов (проверка 23.12: раньше запись шла после, и один
    чек, присланный одновременно к двум оплатам - с двух аккаунтов или в оба бота, - проходил дважды; «сначала
    записать, потом искать» гарантирует, что хотя бы одна из двух проверок увидит другую)."""
    ask = ask or ask_model
    verdict = Verdict(reasons=list(extra))

    def _remember() -> None:
        if not remember:
            return
        try:
            journal.remember(payment_id=payment_id, user_id=user_id, log_id=log_id, reading=verdict.reading,
                             fp=verdict.fp, now=now)
        except Exception:
            logger.exception("receipt_check: could not remember the receipt fingerprint")

    if not data:
        verdict.reasons.append(("download", {}))
        return verdict
    kind = kind_of(data)
    if kind is None:
        verdict.fp = fingerprint(data, None, unique_id)
        verdict.reasons.append(("format", {}))
        _remember()
        return verdict
    plain = ""
    if kind == "pdf":
        plain, signs = pdf_text(data)
        verdict.reasons.extend((s, {}) for s in signs)
        verdict.fp = fingerprint(data, kind, unique_id, plain)
        if len(_norm_text(plain)) < 20:
            verdict.reasons.append(("pdf_no_text", {}))
            parsed, model = None, ""
        else:
            parsed, model = ask(gateway.url, gateway.key, gateway.models, text=plain, timeout=gateway.timeout)
    else:
        verdict.fp = fingerprint(data, kind, unique_id)
        parsed, model = ask(gateway.url, gateway.key, gateway.models, image=data, kind=kind, timeout=gateway.timeout)
    verdict.model = model
    if parsed is None:
        if not any(code == "pdf_no_text" for code, _ in verdict.reasons):
            verdict.reasons.append(("model_down", {}))
    else:
        verdict.reading = Reading.from_model(parsed)
        verdict.reasons.extend(compare(verdict.reading, expected, rules, now))
    _remember()
    try:
        dup = journal.find_duplicate(payment_id, verdict.reading, verdict.fp, rules.phash_threshold, now)
    except PeerUnreadable:
        verdict.reasons.append(("peer_unreadable", {}))
        dup = None
    if dup is not None:
        verdict.reasons.append(("duplicate", {"date": dup[0], "bot": dup[1]}))
    if rules.max_amount and float(expected.amount) > float(rules.max_amount) + 0.005:
        verdict.reasons.append(("limit_sum", {"max": _money(float(rules.max_amount))}))
    if rules.max_per_30d >= 0:
        done = journal.auto_count(user_id, 30, now)
        if done >= rules.max_per_30d:
            verdict.reasons.append(("limit_count", {"n": done}))
    if rules.max_total_7d >= 0:
        total = journal.auto_count_bot(7, now)
        if total >= rules.max_total_7d:
            verdict.reasons.append(("limit_total", {"n": total}))
    return verdict
