"""Кого автовідповіді довідника не радять (23.12.2026).

Бот веде сам власник чату: коли бот без людини радить фірму власника чи його самого, це виглядає як
самореклама. Майстер, що сам прибрав свою картку з каталогу, теж не має з'являтися в автовідповідях.

Джерела винятків (обидва діють у режимах auto і draft однаково; явні питання «потсдамбот …» не чіпаються):
  1. /app/config/bot_switches.json, ключ "answers": {"exclude": {"cards": [id…], "contacts": [ніки, телефони,
     домени], "names": [слова]}} — читається без перезапуску. Конкретні значення лише у файлі на сервері,
     у коді й у git їх немає (репозиторій відкритий).
  2. Картки, які майстер сам прибрав у рекламному боті: catalog_hidden + підтверджений власник картки
     (catalog_claims: нік і телефон) та запит на прибирання (app_settings "catalog_removal:<id>").
     База рекламного бота змонтована лише для читання (/adbot/sqlite.db), кеш HIDDEN_TTL секунд;
     збій читання — лишається попередній кеш (або нічого), винятки з файлу налаштувань діють, відповідь не падає.

Що робиться:
  * filter_cards / filter_raw — до моделі: картка з винятком у назві, контактах чи деталях (або з id зі списку)
    не потрапляє в довідник для моделі; автор картки/повідомлення (поле name / author), що збігся з винятком,
    — не контакт, а хто написав: картку лишаємо, ім'я прибираємо, щоб модель його не назвала.
  * cut_body — після моделі: пункт (і рядок поза пунктами), де все ж є виключений нік, телефон, домен чи слово,
    вирізається; заголовок року без жодного пункту — теж. Порожні списки: текст повертається як був.
"""

import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Dict, Iterable, List, Optional, Set, Tuple

from user_handlers import switches

logger = logging.getLogger(__name__)

ADBOT_DB = os.getenv("ADBOT_DB_PATH", "/adbot/sqlite.db")
HIDDEN_TTL = 300                     # секунд між читаннями бази рекламного бота
CLAIM_STATUSES = ("approved", "confirmed")

_NICK_RE = re.compile(r"^[A-Za-z0-9_]{4,64}$")
_TME_RE = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,64})/?$", re.IGNORECASE)
_PHONE_ONLY_RE = re.compile(r"^[+\d\s()\-/.]+$")
_PHONE_FIND_RE = re.compile(r"\+?\d[\d\s()\-/.]{5,}\d")
_POINT_RE = re.compile(r"^\s*(?:[-•*–—]|\d{1,2}[.)])\s+\S")
_HEAD_RE = re.compile(r"^\s*\S.{0,40}:\s*$")


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def _name_pattern(word: str) -> str:
    """Слово зі списку names (23.12.2026, незалежна перевірка): лише з початку слова, не всередині чужого;
    частини через пробіл, дефіс, «_», крапку або разом («Firma Fake», «Firma-Fake», «FirmaFake»); до 3 літер
    закінчення відмінка («Вербана», «Вербаном») — лише для слів від 5 літер; коротке слово — тільки ціле.
    «lux» не зачепить «Luxemburg» чи «Luxi», «вербан» — «Вербаненко»."""
    raw = [p for p in re.split(r"[\s\-_.]+", word) if p]
    if not raw:
        return ""
    ending = r"\w{0,3}" if len(raw[-1]) >= 5 else ""
    return r"(?<!\w)" + r"[\s\-_.]*".join(re.escape(p) for p in raw) + ending + r"(?!\w)"


def _phone_key(text: str) -> str:
    """Останні 9 цифр: +49 160 …, 0160 … і 0049 160 … — той самий номер."""
    digits = _digits(text)
    return digits[-9:] if len(digits) >= 9 else digits


class Rules:
    """Нормалізований список винятків."""

    def __init__(self, cards: Iterable = (), contacts: Iterable = (), names: Iterable = ()):
        self.cards: Set[int] = set()
        self.nicks: Set[str] = set()
        self.phones: Set[str] = set()
        self.domains: Set[str] = set()
        self.names: Set[str] = set()
        for raw in cards or ():
            try:
                self.cards.add(int(raw))
            except (TypeError, ValueError):
                continue
        for raw in contacts or ():
            self.add_contact(raw)
        for raw in names or ():
            word = str(raw or "").strip().lower()
            if len(word) >= 3:
                self.names.add(word)
        self._compile()

    def add_contact(self, raw) -> None:
        value = str(raw or "").strip()
        if not value:
            return
        tme = _TME_RE.match(value)
        if value.startswith("@") or tme:
            nick = (tme.group(1) if tme else value[1:]).strip().lower()
            if _NICK_RE.match(nick):
                self.nicks.add(nick)
            return
        if _PHONE_ONLY_RE.match(value) and len(_digits(value)) >= 7:
            self.phones.add(_phone_key(value))
            return
        if "." in value and " " not in value:
            host = re.sub(r"^(?:https?://)?(?:www\.)?", "", value.lower()).rstrip("/")
            if len(host) >= 4:
                self.domains.add(host)
            return
        if _NICK_RE.match(value):
            self.nicks.add(value.lower())
            return
        if len(value) >= 3:
            self.names.add(value.lower())

    def merge(self, other: "Rules") -> "Rules":
        out = Rules()
        out.cards = self.cards | other.cards
        out.nicks = self.nicks | other.nicks
        out.phones = self.phones | other.phones
        out.domains = self.domains | other.domains
        out.names = self.names | other.names
        out._compile()
        return out

    def _compile(self) -> None:
        parts = [r"(?<![A-Za-z0-9_])@?" + re.escape(n) + r"(?![A-Za-z0-9_])" for n in sorted(self.nicks)]
        parts += [r"(?<![a-z0-9\-])" + re.escape(d) + r"(?![a-z0-9\-])" for d in sorted(self.domains)]
        self._text_re = re.compile("|".join(parts), re.IGNORECASE) if parts else None
        names = [_name_pattern(n) for n in sorted(self.names)]
        names = [p for p in names if p]
        self._name_re = re.compile("|".join(names), re.IGNORECASE) if names else None

    def empty(self) -> bool:
        return not (self.cards or self.nicks or self.phones or self.domains or self.names)

    def text_hits(self, text: str) -> bool:
        """Чи є в тексті виключений нік, телефон, домен або слово."""
        if not text:
            return False
        if self._text_re is not None and self._text_re.search(text):
            return True
        if self._name_re is not None and self._name_re.search(text):
            return True
        if self.phones:
            for found in _PHONE_FIND_RE.findall(text):
                digits = _digits(found)
                if len(digits) < 7:
                    continue
                for key in self.phones:
                    # повний номер (9 останніх цифр) — шукаємо всередині запису; короткий — лише точний збіг,
                    # щоб 7 цифр не «знайшлися» всередині чужого довгого номера
                    if (len(key) >= 9 and key in digits) or _phone_key(digits) == key:
                        return True
        return False

    def card_hits(self, card: dict) -> bool:
        try:
            if int(card.get("id") or 0) in self.cards:
                return True
        except (TypeError, ValueError):
            pass
        return any(self.text_hits(str(card.get(field) or "")) for field in ("title", "contacts", "details"))


EMPTY = Rules()


# ── Джерела ────────────────────────────────────────────────────────────────

_cfg_cache: Dict[str, object] = {"data": None, "rules": EMPTY}


def config_rules() -> Rules:
    raw = switches._file_cfg().get("answers")
    exclude = raw.get("exclude") if isinstance(raw, dict) else None
    if not isinstance(exclude, dict):
        return EMPTY
    if _cfg_cache["data"] is exclude:
        return _cfg_cache["rules"]  # type: ignore[return-value]

    def _list(key: str) -> list:
        value = exclude.get(key)
        return value if isinstance(value, list) else []

    rules = Rules(_list("cards"), _list("contacts"), _list("names"))
    _cfg_cache.update(data=exclude, rules=rules)
    return rules


_hidden_lock = threading.Lock()
_hidden: Dict[str, object] = {"at": None, "rules": EMPTY, "count": 0}


REMOVAL_PREFIX = "catalog_removal:"


def _claim_contacts(row) -> List[str]:
    out = []
    if row["username"]:
        out.append("@" + str(row["username"]).lstrip("@"))
    if row["phone"]:
        out.append(str(row["phone"]))
    return out


def _read_hidden() -> Tuple[Rules, int]:
    """(контакти прибраних майстрами карток, скільки карток прибрано зараз).

    Прибрана майстром картка — це (а) рядок catalog_hidden без restored_at (сховав сам, одразу) або
    (б) запит на прибирання catalog_removal:<id> зі статусом "done" (старий шлях: попросив, адмін прибрав;
    підтвердження власника при цьому знімається, тому беремо нік із запиту й заявки самого автора запиту)."""
    con = sqlite3.connect(f"file:{ADBOT_DB}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        hidden = {str(r["card_id"]) for r in con.execute(
            "SELECT card_id FROM catalog_hidden WHERE COALESCE(restored_at, '') = ''")}
        removals: Dict[str, dict] = {}
        try:
            for row in con.execute("SELECT key, value FROM app_settings WHERE key LIKE ?", (REMOVAL_PREFIX + "%",)):
                key = str(row["key"] or "")
                if not key.startswith(REMOVAL_PREFIX):
                    continue
                try:
                    payload = json.loads(row["value"] or "{}")
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    removals[key[len(REMOVAL_PREFIX):]] = payload
        except sqlite3.Error:
            pass
        done = {cid for cid, p in removals.items() if p.get("status") == "done"} - hidden
        contacts: List[str] = []
        if hidden:
            ids = sorted(hidden)
            marks = ",".join("?" * len(ids))
            statuses = ",".join("?" * len(CLAIM_STATUSES))
            for row in con.execute(
                    f"SELECT username, phone FROM catalog_claims WHERE card_id IN ({marks}) AND status IN ({statuses})",
                    tuple(ids) + CLAIM_STATUSES):
                contacts.extend(_claim_contacts(row))
        for cid in sorted(done):
            try:
                requester = int(removals[cid].get("user_id") or 0)
            except (TypeError, ValueError):
                requester = 0
            if requester:
                for row in con.execute(
                        "SELECT username, phone FROM catalog_claims WHERE card_id = ? AND user_id = ? "
                        "AND status IN ('approved', 'confirmed', 'revoked')", (cid, requester)):
                    contacts.extend(_claim_contacts(row))
        for cid in sorted(hidden | done):
            username = (removals.get(cid) or {}).get("username")
            if username:
                contacts.append("@" + str(username).lstrip("@"))
        return Rules(contacts=contacts), len(hidden | done)
    finally:
        con.close()


def hidden_rules(now: Optional[float] = None) -> Rules:
    now = time.monotonic() if now is None else now
    with _hidden_lock:
        at = _hidden["at"]
        if at is not None and now - at < HIDDEN_TTL:  # type: ignore[operator]
            return _hidden["rules"]  # type: ignore[return-value]
        try:
            rules, count = _read_hidden()
            _hidden.update(rules=rules, count=count)
        except Exception as exc:
            # таблиці ще немає, база недоступна чи заблокована: лишаємо, що було
            logger.warning("Answers exclude: ad bot catalog not readable: %s", exc)
        _hidden["at"] = now
        return _hidden["rules"]  # type: ignore[return-value]


def current() -> Rules:
    """Усі винятки зараз. Будь-який збій — порожній список, відповідь іде як раніше."""
    try:
        own = config_rules()
    except Exception:
        logger.exception("Answers exclude: settings not readable")
        own = EMPTY
    try:
        hidden = hidden_rules()
    except Exception:
        logger.exception("Answers exclude: hidden cards failed")
        hidden = EMPTY
    if hidden.empty():
        return own
    if own.empty():
        return hidden
    return own.merge(hidden)


# ── До моделі ───────────────────────────────────────────────────────────────

def filter_cards(cards: List[dict], rules: Rules) -> List[dict]:
    if rules.empty():
        return cards
    out = []
    for card in cards:
        if rules.card_hits(card):
            continue
        if card.get("name") and rules.text_hits(str(card["name"])):
            card = dict(card, name="")
        out.append(card)
    return out


def filter_raw(raw: List[dict], rules: Rules) -> List[dict]:
    if rules.empty():
        return raw
    out = []
    for message in raw:
        if rules.text_hits(str(message.get("text") or "")):
            continue
        if message.get("author") and rules.text_hits(str(message["author"])):
            message = dict(message, author="")
        out.append(message)
    return out


# ── Після моделі ────────────────────────────────────────────────────────────

def cut_body(body: str, rules: Rules) -> Tuple[str, int]:
    """(текст без пунктів із винятками, скільки вирізано). Нічого не знайдено — текст той самий, байт у байт."""
    if not body or rules.empty():
        return body, 0
    lines = body.split("\n")
    if not any(rules.text_hits(line) for line in lines):
        return body, 0
    # блоки: пункт (з рядками-продовженнями з відступом), окремий рядок тексту, порожній рядок
    blocks: List[List] = []
    for line in lines:
        if _POINT_RE.match(line):
            blocks.append(["point", [line]])
        elif not line.strip():
            blocks.append(["blank", [line]])
        elif blocks and blocks[-1][0] == "point" and (line[:1].isspace() or not _HEAD_RE.match(line)):
            # продовження пункту: з відступом або без нього («Контакт: @…» одразу під пунктом) — інакше
            # вирізався б лише рядок з контактом, а назва фірми в самому пункті лишилася б
            blocks[-1][1].append(line)
        else:
            blocks.append(["text", [line]])
    removed = 0
    drop = set()
    for index, (kind, block_lines) in enumerate(blocks):
        if kind != "blank" and any(rules.text_hits(line) for line in block_lines):
            drop.add(index)
            removed += 1
    # заголовок («2026:») без жодного пункту після вирізання — теж геть
    for index, (kind, block_lines) in enumerate(blocks):
        if index in drop or kind != "text" or not _HEAD_RE.match(block_lines[0]):
            continue
        had_points = kept_points = False
        for later in range(index + 1, len(blocks)):
            if blocks[later][0] == "text":
                break
            if blocks[later][0] == "point":
                had_points = True
                kept_points = kept_points or later not in drop
        if had_points and not kept_points:
            drop.add(index)
    out: List[str] = []
    for index, (kind, block_lines) in enumerate(blocks):
        if index in drop:
            continue
        if kind == "blank":
            if out and out[-1].strip():
                out.append("")
            continue
        out.extend(block_lines)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out), removed
