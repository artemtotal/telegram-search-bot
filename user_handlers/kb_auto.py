"""Відповіді довідника в чат без власника (23.12.2026).

Просьба Артема: «Потсдамбот хорошо подсказывает… но он мне их присылает, надо, чтобы он
напрямую в чат постил, чтобы меня не дёргало; посмотри, что я отменял, и подкорректируй».
Разбор 42 чернеток: C:\\opt\\scheduled\\lichnoe-2312\\1-answers.md.

Режим ``answers_mode`` у /app/config/bot_switches.json (читається без перезапуску):
  draft — як було: чернетка власнику з кнопками (типово, якщо ключа немає і KB_PROACTIVE=preview);
  auto  — бот відповідає в чат сам, лише коли пройдено всі перевірки нижче, через ``delay_min`` хвилин;
  off   — довідник у чат не відповідає зовсім.
Аварійний вимикач: файл /app/config/AUTO_OFF або /adbot/AUTO_OFF (спільний з рекламним ботом,
змонтовано лише для читання) — режим auto одразу працює як draft. Команди власника в особистих:
/answers, /answers draft|auto|off, /auto_off, /auto_on.

Кожне рішення (відповів / промовчав і чому / прибрали) пишеться в kb.db.proactive (колонки reason,
level, mode, due_at, posted_at, decided_at, bot_msg_id) і потрапляє у вечірнє зведення 21:00
(``summary_text``), миттєво власнику нічого не йде.

Причини мовчання (reason) — кожна виведена з того, що власник відхиляв:
  old            повідомлення старше max_age_min (бот відповідав на давні, змінені питання);
  duplicate      на це повідомлення вже є рядок (двічі відповідав на одне й те саме);
  offer          не питання: оголошення, вакансія, майстер шукає клієнтів (5 відмін);
  contact_no_q   у тексті свій контакт (@нік, посилання, телефон) і немає «?» — пише рекламодавець;
  sensitive      заборонена тема про саму людину: військовий облік, інвалідність, поліція, суд…;
  topic_unsure   тема не з тих, де власник схвалював усе (каталог, побут, документи);
  limit_*        частота: людина за добу, чат за 10 хв, година, доба; repeat_user — те саме питання 3 дні;
  no_kb          довіднику нічого сказати («у довіднику немає…», SKIP де завгодно) (3 відміни);
  self_link      відповідь «радить» саме це повідомлення (оголошення саме себе) (3 з 5 відмін);
  thin / stale   менше 2 конкретних пунктів / жодного пункту з 2024 року чи новішого;
  excluded       після вирізання пунктів із винятками (фірма власника, майстер прибрав картку; kb_exclude) їх
                 лишилося менше min_points;
  people_answered  поки бот чекав, люди вже відповіли з контактом; asker_done — автор написав «вже знайшла»;
  question_deleted питання видалили, поки бот чекав; mode_off — режим вимкнули, поки бот чекав.
"""

import html
import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackContext, CallbackQueryHandler, CommandHandler, Filters

from user_handlers import switches
from user_jobs import kb_common as kb

logger = logging.getLogger(__name__)

BERLIN = pytz.timezone("Europe/Berlin")
MODES = ("draft", "auto", "off")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
KILL_FILES = (
    os.getenv("AUTO_OFF_FILE", "/app/config/AUTO_OFF"),
    os.getenv("AUTO_OFF_SHARED_FILE", "/adbot/AUTO_OFF"),
)
ADBOT_DB = os.getenv("ADBOT_DB_PATH", "/adbot/sqlite.db")
ADBOT_USERNAME = os.getenv("ADBOT_USERNAME", "AdvertisingPotsdam_bot")
TS = "%Y-%m-%d %H:%M:%S"     # як datetime('now') у SQLite: UTC

# Типові значення; перекриваються ключем "answers" у bot_switches.json, наприклад {"answers": {"delay_min": 10}}.
DEFAULTS = {
    "delay_min": 7,          # чекаємо, чи не відповідять люди (люди швидше 10 хв відповіли 1 раз з 11)
    "max_age_min": 30,       # на старіші (змінені, давні) повідомлення не відповідаємо
    "user_hours": 24,        # одній людині не частіше
    "same_days": 3,          # схоже питання тієї ж людини
    "chat_gap_min": 10,
    "per_hour": 3,
    "per_day": 8,
    "night_from": 23,
    "night_to": 7,
    "morning": "07:30",
    "body_max": 700,
    "max_points": 4,
    "short_points": 2,
    "min_points": 2,
    "fresh_year": 2024,
    "strict_topics": True,
    "mask_phones": True,
    "removals_limit": 3,     # стільки прибрань/скарг за 7 днів — і назад у чернетки
    "digest_daily_days": 14,  # перші стільки днів режиму auto рядок у вечірньому зведенні щодня, далі раз на тиждень
}

_db_lock = threading.Lock()
_columns_ready = {"done": False}
_switch_lock = threading.Lock()


# ── Налаштування й режим ──────────────────────────────────────────────────

def setting(name: str):
    raw = switches._file_cfg().get("answers")
    value = raw.get(name) if isinstance(raw, dict) else None
    default = DEFAULTS[name]
    if value is None:
        return default
    try:
        if isinstance(default, bool):
            return str(value).strip().lower() in ("1", "true", "on", "yes")
        if isinstance(default, int):
            return int(value)
        return str(value)
    except (TypeError, ValueError):
        return default


def configured_mode() -> str:
    raw = str(switches._file_cfg().get("answers_mode") or "").strip().lower()
    if raw in MODES:
        return raw
    legacy = os.getenv("KB_PROACTIVE", "preview").strip().lower()
    return {"off": "off", "on": "auto"}.get(legacy, "draft")


def kill_active() -> bool:
    return any(path and os.path.exists(path) for path in KILL_FILES)


def mode() -> str:
    current = configured_mode()
    if current == "auto" and kill_active():
        return "draft"
    return current


def set_mode(value: str) -> None:
    """Пише answers_mode у bot_switches.json атомарно (інші ключі файлу зберігаються)."""
    if value not in MODES:
        raise ValueError(value)
    path = switches.CONFIG_PATH
    with _switch_lock:
        data = {}
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            pass
        data["answers_mode"] = value
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
        switches._cache["mtime"] = None
    track_mode()


# ── Пам'ять режиму для вечірнього зведення (24.12.2026) ────────────────────
# Файл у томі налаштувань (поруч із bot_switches.json):
# {"auto_since": "<UTC>", "seen_mode": "draft|auto|off", "pauses": ["<UTC>", …]}.
# auto_since — початок поточного пробного періоду auto: перше ввімкнення, а також кожне нове ввімкнення після
# того, як бот діяв не як auto (автопауза, /answers draft|off, аварійний AUTO_OFF свій чи спільний):
# після такої перерви власник знову 14 вечорів поспіль бачить рядок. Перезапуск бота дату не скидає.
# seen_mode — останній помічений режим (з урахуванням AUTO_OFF); pauses — коли бот сам повернувся в чернетки
# після прибрань (_after_removal).

_state_lock = threading.Lock()


def _auto_state_path() -> str:
    return os.getenv("KB_AUTO_STATE_PATH") or os.path.join(
        os.path.dirname(switches.CONFIG_PATH) or ".", "answers_auto_state.json")


def _auto_state() -> dict:
    try:
        with open(_auto_state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_auto_state(data: dict) -> None:
    path = _auto_state_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def track_mode(now: Optional[datetime] = None) -> str:
    """Помітити дійсний режим (mode(), з AUTO_OFF) і початок пробного періоду auto. Повертає mode().

    Кличуть set_mode, tick_job (раз на хвилину: режим міг змінитися правкою bot_switches.json чи файлом AUTO_OFF)
    і саме зведення. Новий період: auto, а дати ще немає або перед цим помітили draft/off.
    Пише файл лише при зміні."""
    current = mode()
    try:
        with _state_lock:
            data = _auto_state()
            seen = data.get("seen_mode")
            changed = False
            if current == "auto" and (not data.get("auto_since") or seen in ("draft", "off")):
                data["auto_since"] = _fmt(now or _now())
                changed = True
                logger.info("Auto answers: auto mode (re)enabled at %s, daily digest lines start again",
                            data["auto_since"])
            if seen != current:
                data["seen_mode"] = current
                changed = True
            if changed:
                _save_auto_state(data)
    except Exception:
        logger.exception("Auto answers: could not remember the auto mode change")
    return current


def auto_since() -> Optional[datetime]:
    return _parse(_auto_state().get("auto_since"))


def note_autopause(now: Optional[datetime] = None) -> None:
    try:
        with _state_lock:
            data = _auto_state()
            pauses = [p for p in data.get("pauses") or [] if isinstance(p, str)]
            pauses.append(_fmt(now or _now()))
            data["pauses"] = pauses[-20:]
            _save_auto_state(data)
    except Exception:
        logger.exception("Auto answers: could not remember the auto pause")


def paused_between(since: datetime, until: datetime) -> bool:
    lo, hi = _fmt(since), _fmt(until)
    return any(isinstance(p, str) and lo <= p < hi for p in _auto_state().get("pauses") or [])


def free_period_days() -> int:
    """Скільки днів між однаковими безкоштовними оголошеннями: те саме число, що в рекламному боті."""
    try:
        con = sqlite3.connect(f"file:{ADBOT_DB}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute("SELECT value FROM app_settings WHERE key = 'commerce.freq_days'").fetchone()
        finally:
            con.close()
        if row and str(row[0]).strip().isdigit():
            return max(1, int(row[0]))
    except Exception:
        pass
    return 14  # 23.12.2026, рішення власника: те саме безкоштовне оголошення не частіше ніж раз на два тижні


# ── Текстові правила (без моделі) ─────────────────────────────────────────

_FLAGS = re.IGNORECASE

# Не питання, а пропозиція: оголошення, вакансія, майстер шукає клієнтів, «кому цікаво, пишіть мені».
_OFFER_RE = re.compile(
    r"(кому\s*-?\s*(?:то|сь|нибудь)?\s*(?:цікаво|интересно)"
    r"|(?:напиш|пиш)[іи]т[еь]\s+(?:мені|мне)|напишите\s+мне"
    r"|(?:напиш|пиш)[іи]т[еь]\s+(?:в|у)\s+(?:лс|л/с|личк|приват|особист|директ)"
    r"|запис\w*\s*[—–:-]?\s*(?:у|в)\s+(?:приват|личк|особист|директ|лс)"
    r"|безкоштовн\w*\s+(?:консультац|занятт|урок|пробн|діагност)|бесплатн\w*\s+(?:консультац|заняти|урок|пробн|диагност)"
    r"|ознайомч\w+\s+консультац|ознакомительн\w+\s+консультац"
    r"|\bпропонуємо\b|\bпредлагаем\b|\bдопоможемо\b|\bпоможем\b|\bищут\b|\bшукають\b"
    r"|\bнабира(?:ю|ем|ємо)\b|\bзапрошу(?:ю|ємо)\b|\bприглаша(?:ю|ем)\b"
    r"|модел(?:ь|і|и|ей|ку|ьку|ки)\s+(?:для|на|з|с)\b|(?:ищу|шукаю|ищем|шукаємо)\s+модел|(?:потрібн|нужн)\w*\s+модел"
    r"|(?:в|у)\s+(?:нов\w+\s+)?(?:команду|проект|проєкт)\b|\bвакансі|\bваканси|\bтребу[ею]тся\b"
    r"|потрібн\w*\s+працівник|шукаємо\s+працівник|ищем\s+сотрудник|\bзарплат|оплата\s+(?:щодня|щоденно|каждый день|ежедневно)"
    r"|компаньйонк|компаньонк|співмешканк|\bсусідк|\bсоседк"
    r"|\bпродам\b|\bпродаю\b|\bпродається\b|\bздам\b|\bсдам\b|\bздаю\b|\bсдаю\b|\bвіддам\b|\bотдам\b"
    r"|надаю\s+послуг|оказываю\s+услуг|запис\s+відкрит|запись\s+открыт)",
    _FLAGS,
)
_CONTACT_RE = re.compile(r"(@[A-Za-z0-9_]{4,}|https?://|t\.me/|www\.|instagram|инстаграм|інстаграм|(?:\+|\b0)\d[\d\s()\-/]{8,}\d)", _FLAGS)
# Теми, де автоматична відповідь у публічному чаті шкодить: про саму людину, право, силові органи.
_SENSITIVE_RE = re.compile(
    r"(інвалідн|инвалидн|\bgdb\b|schwerbehind|діагноз|диагноз|онкол|психіатр|психиатр|депрес|суїцид|суицид"
    r"|військов|военн|воєнн|військовозобов|военнообяз|\bтцк\b|\bвлк\b|мобіліз|мобилиз|резерв\s*\+|повістк|повестк|ухилян|уклоняв"
    r"|кримінальн|уголовн|поліці|полици|\bpolizei|\bсуд(?:у|ом|і|е|ы|ов)?\b|насильств|насили|побил|избил|домашн\w+\s+насил"
    r"|\bпомер|\bумер|\bсмерт|похорон|політик|политик)",
    _FLAGS,
)
# Питання про правила самого чату: відповідь готовим текстом правил, а не довідником.
_RULES_RE = re.compile(
    r"(правил\w*\s+(?:чату|чата|групи|группы)"
    r"|(?:коли|когда)\s+(?:тут\s+)?(?:можна|можно)\s+(?:публікувати|розміщувати|викладати|писати|давати|публиковать|размещать|выкладывать|писать|давать)\s+(?:\w+\s+)?(?:оголошен|реклам|объявлен)"
    r"|(?:у|в)\s+(?:які|какие)\s+дні\s+(?:можна|можно)|в\s+какие\s+дни\s+можно"
    r"|(?:можна|можно)\s+(?:тут\s+|в\s+чаті\s+|в\s+чате\s+|у\s+групі\s+|в\s+группе\s+)?(?:публікувати|розміщувати|викласти|опублікувати|публиковать|размещать|выложить|опубликовать)\s+(?:\w+\s+)?(?:оголошен|реклам|объявлен)"
    r"|як\s+(?:розмістити|дати|опублікувати)\s+(?:рекламу|оголошення)|как\s+(?:разместить|дать|опубликовать)\s+(?:рекламу|объявление))",
    _FLAGS,
)
# Рівень Б: адміністративні й правові питання — відповідаємо з приміткою «не юридична порада».
_LEGAL_RE = re.compile(
    r"(jobcenter|джобцентр|джоб\s*центр|ausl[äa]nderbeh|ausl[äa]nderamt|§\s*24|параграф\w*\s*24|aufenthalt|посвідк|вид\s+на\s+жительств"
    r"|fiktion|b[üu]rgergeld|бюргергельд|sozialamt|соціальн\w+\s+допомог|социальн\w+\s+помощ|пособи|kindergeld|kinderzuschlag"
    r"|wohngeld|lastenzuschuss|elterngeld|familienkasse|widerspruch|bescheid|einb[üu]rgerung|громадянств|гражданств"
    r"|тимчасов\w+\s+захист|временн\w+\s+защит|захист\w*\s+(?:у|в)\s|rente\b|пенсі|пенси|krankenkasse|anmeld|ummeld|b[üu]rgeramt"
    r"|ausweis|reisepass|паспорт|довіреніст|доверенност|нотаріус|нотариус|beglaubig|завір|завер|апостил|документ)",
    _FLAGS,
)
# Рівень А без розділу каталогу: побутові «де / як», які власник схвалював усі.
_EVERYDAY_RE = re.compile(
    r"(аптек|apothek|валют|обмін|обмен|поменять|поміняти|телевізор|телевизор|утиліз|утилиз|wertstoff|sperrm[üu]ll|сміття|мусор"
    r"|здати|сдать|вивезти|вывезти|rundfunk|радіо|радио|\bard\b|\bzdf\b|\bgez\b|робот[уиа]|работ[уыа]|minijob|мини\s*-?\s*джоб|міні\s*-?\s*джоб"
    r"|teilzeit|підробіт|подработ|квартир|житл|жиль|wohnung|кімнат|комнат|переїх|переех|переїзд|переезд|перевез|перевоз|umzug"
    r"|торт|кондитер|магазин|купити|купить|придбати|ремонт|майстер|мастер|лікар|врач|\barzt|клінік|клиник|стоматолог|зубн"
    r"|школ|садок|садик|\bkita\b|курс|урок|репетитор|німецьк|немецк|квиток|билет|ticket|банк|konto|рахун|сч[её]т|\bsim\b|тариф"
    r"|інтернет|интернет|пошт|почт|посилк|посылк|ветеринар|собак|кіт\b|кот\b|котик|тварин|животн|дитяч|детск|дитин|ребен|ребён"
    r"|фото|перукар|парикмах|барбер|манікюр|маникюр|мейк|макіяж|макияж|візаж|визаж|make-?up|перевест\w*\s+(?:речі|вещи|меблі|мебель)|юрист|адвокат|перекладач|переводчик|переклад|перевод|ключ|сантехн|електрик|электрик"
    r"|\w{2,}олог|ортопед|педіатр|педиатр|терапевт|хірург|хирург|окуліст|окулист|\bлор\b|лікарн|больниц|krankenhaus|praxis|аналіз|анализ|авто|машин|шин|автомеханік|автомеханик|прибиран|уборк|няня|няню|бебісит|babysit|психолог|логопед|масаж|массаж)",
    _FLAGS,
)
# Довіднику нічого сказати.
_NO_KB_RE = re.compile(
    r"(\bSKIP\b|довідник\w*[^\n]{0,80}?\b(?:немає|нема)\b|\bнемає\s+(?:інформації|конкретн\w*|даних|відомостей)"
    r"|нічого\s+не\s+знайд|не\s+знайшов|не\s+знайдено|нічого\s+(?:схожого|подібного)\s+не)",
    re.IGNORECASE,
)
_TG_LINK_RE = re.compile(r"https?://t\.me/(?:c/\d+|[A-Za-z0-9_]+)/(?:\d+/)?(\d+)")
_POINT_RE = re.compile(r"^\s*(?:[-•*–—]|\d{1,2}[.)])\s+\S")
_YEAR_RE = re.compile(r"\b20(\d\d)\b")
_SOURCES_RE = re.compile(r"\n\s*Джерела з чату:.*\Z", re.DOTALL)
# Мобільні номери приватних осіб (німецькі 015x/016x/017x, українські): у чат не пишемо, лишається посилання.
_MOBILE_RE = re.compile(
    r"(?:\+|00)\s?49[\s()\-/]*0?1[5-7]\d(?:[\s()\-/]*\d){6,9}"
    r"|\b01[5-7]\d(?:[\s()\-/]*\d){6,9}"
    r"|(?:\+|00)\s?380(?:[\s()\-/]*\d){9}"
)
_DONE_RE = re.compile(
    r"(вже\s+знайш|уже\s+нашл|уже\s+нашёл|уже\s+нашел|знайшла|знайшов|\bнашла\b|вже\s+не\s+(?:треба|потрібно|актуально)"
    r"|уже\s+не\s+(?:надо|нужно|актуально)|питання\s+закрит|вопрос\s+закрыт|всім\s+дякую|всем\s+спасибо)",
    _FLAGS,
)
_CRITIC_RE = re.compile(
    r"(не\s+те\b|не\s+то\b|не\s+про\s+те|неправильн|не\s+правильн|вже\s+не\s+працю|уже\s+не\s+работа|застарі|устарел"
    r"|неактуальн|не\s+актуальн|бот\W{0,3}\s*(?:прибер|видали|удали|убери)|прибери|удали\s+это|видали\s+це)",
    _FLAGS,
)
_WORD_RE = re.compile(r"[^\W\d_]{4,}", re.UNICODE)


# Службові відправники Telegram: «Telegram» (автопересилання з каналу), анонімний адмін, «від імені каналу».
SERVICE_USER_IDS = {777000, 1087968824, 136817688}


def foreign_source(message) -> Optional[str]:
    """Не людина з чату пише своє питання: бот, канал, анонімний адмін, пересилання, «via @bot».

    23.12.2026 (перевірка): на такі повідомлення не відповідаємо ні довідником, ні підказкою каталогу.
    Пересланий чужий текст — не питання автора (і питання з іншого чату бот вже не «наздожене»)."""
    user = getattr(message, "from_user", None)
    if user is None or getattr(user, "is_bot", False) or getattr(user, "id", 0) in SERVICE_USER_IDS:
        return "bot"
    if getattr(message, "sender_chat", None) is not None or getattr(message, "is_automatic_forward", False):
        return "channel"
    if any(getattr(message, name, None) for name in
           ("forward_date", "forward_from", "forward_from_chat", "forward_sender_name", "forward_origin")):
        return "forward"
    if getattr(message, "via_bot", None) is not None:
        return "via_bot"
    return None


def pre_reason(text: str) -> Optional[str]:
    """Причина мовчати ще до довідника й моделі; "rules" — відповісти текстом правил; None — йдемо далі."""
    text = (text or "").strip()
    if _RULES_RE.search(text) and ("?" in text or "підкаж" in text.lower() or "подскаж" in text.lower()):
        return "rules"
    if _OFFER_RE.search(text):
        return "offer"
    if _CONTACT_RE.search(text) and "?" not in text:
        return "contact_no_q"
    if _SENSITIVE_RE.search(text):
        return "sensitive"
    return None


def topic_level(text: str) -> str:
    """A — каталог або побут (власник схвалював усе), B — право/документи (з приміткою), C — решта."""
    try:
        from user_handlers import masters_hint

        cat = masters_hint.match(text)
    except Exception:
        cat = None
    if _LEGAL_RE.search(text or ""):
        return "B"
    if cat or _EVERYDAY_RE.search(text or ""):
        return "A"
    return "C"


def _points(body: str) -> int:
    lines = [ln for ln in (body or "").splitlines() if _POINT_RE.match(ln)]
    return max(len(lines), len(re.findall(r"→\s*https?://", body or "")))


def post_reason(body: str, msg_id: int, min_points: int = 2, fresh_year: int = 2024) -> Optional[str]:
    """Причина не публікувати вже готову відповідь моделі."""
    body = body or ""
    if not body.strip():
        return "no_kb"
    if _NO_KB_RE.search(body):
        return "no_kb"
    if msg_id and any(int(m) == int(msg_id) for m in _TG_LINK_RE.findall(body)):
        return "self_link"
    if _points(_SOURCES_RE.sub("", body)) < min_points:
        return "thin"
    years = [2000 + int(y) for y in _YEAR_RE.findall(body)]
    if not any(y >= fresh_year for y in years):
        return "stale"
    return None


def cut_excluded(body: str) -> Tuple[str, int]:
    """23.12.2026: модель усе ж назвала виключений контакт (фірма власника, майстер прибрав картку) — пункт геть.

    (текст, скільки вирізано); список винятків порожній або збій — текст той самий."""
    try:
        from user_handlers import kb_exclude

        return kb_exclude.cut_body(body, kb_exclude.current())
    except Exception:
        logger.exception("Auto answer: exclusion check failed")
        return body, 0


def _split_points(body: str) -> List[Tuple[List[str], str]]:
    """[(заголовки перед пунктом, пункт)]; хвіст без пункту — останнім елементом із пунктом ""."""
    out: List[Tuple[List[str], str]] = []
    pending: List[str] = []
    for line in body.strip().splitlines():
        if _POINT_RE.match(line):
            out.append((pending, line.rstrip()))
            pending = []
        elif line.strip():
            pending.append(line.rstrip())
    if pending:
        out.append((pending, ""))
    return out


def _render(groups: List[Tuple[List[str], str]]) -> str:
    lines: List[str] = []
    for heads, point in groups:
        if heads:
            if lines:
                lines.append("")
            lines.extend(heads)
        if point:
            lines.append(point)
    return "\n".join(lines).strip()


def _shorten_point(point: str, limit: int) -> str:
    if len(point) <= limit:
        return point
    text, arrow, link = point.partition("→")
    link = (arrow + link).strip()
    room = max(40, limit - len(link) - 2)
    cut = text[:room].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
    return (cut + " " + link).strip()


def mask_phones(body: str, note: str) -> str:
    return _MOBILE_RE.sub(note, body or "")


def trim_body(body: str, max_points: int, max_chars: int) -> str:
    """Не більше max_points пунктів і max_chars знаків; посилання «→…» у пункті зберігається."""
    body = _SOURCES_RE.sub("", (body or "").strip())
    groups = _split_points(body)
    kept: List[Tuple[List[str], str]] = []
    count = 0
    for heads, point in groups:
        if point:
            if count >= max_points:
                break
            count += 1
            kept.append((heads, point))
        elif count < max_points:
            kept.append((heads, point))
    if not any(p for _, p in kept):
        return body[:max_chars].rstrip()
    text = _render(kept)
    while len(text) > max_chars and sum(1 for _, p in kept if p) > 1:
        # прибираємо з кінця: спершу хвіст без пункту, потім останній пункт
        kept.pop()
        while kept and not kept[-1][1] and len(kept) > 1:
            kept.pop()
        text = _render(kept)
    if len(text) > max_chars:
        heads, point = next((h, p) for h, p in kept if p)
        head_len = sum(len(h) + 1 for h in heads)
        kept = [(heads, _shorten_point(point, max_chars - head_len))]
        text = _render(kept)
    return text


def _stems(text: str) -> set:
    return {w.lower()[:6] for w in _WORD_RE.findall(text or "")}


def similar(a: str, b: str) -> bool:
    sa, sb = _stems(a), _stems(b)
    if not sa or not sb:
        return False
    return len(sa & sb) / float(len(sa | sb)) >= 0.35


def compose(body: str, question: str, level: str, bot_username: str, short: bool = False) -> str:
    import i18n

    points = setting("short_points") if short else setting("max_points")
    if setting("mask_phones"):
        body = mask_phones(body, i18n.t("autoans.phone_hidden", "uk"))
    text = i18n.t("autoans.header", "uk") + "\n\n" + trim_body(body, points, setting("body_max"))
    if level == "B":
        text += "\n\n" + i18n.t("autoans.legal", "uk")
    from user_handlers.kb_search import _HOUSING_RE

    if _HOUSING_RE.search(question or "") and bot_username:
        text += "\n\n" + i18n.t("autoans.housing", "uk", bot=bot_username)
    text += "\n\n" + i18n.t("autoans.more", "uk")
    return text


def rules_text() -> str:
    import i18n

    days = free_period_days()
    if days in (7, 14):
        period = i18n.t(f"autoans.period.{days}", "uk")
    else:
        period = i18n.t("autoans.period.n", "uk", n=days)
    return i18n.t("autoans.rules", "uk", period=period)


# ── База ──────────────────────────────────────────────────────────────────

_NEW_COLUMNS = (
    ("reason", "TEXT NOT NULL DEFAULT ''"),
    ("level", "TEXT NOT NULL DEFAULT ''"),
    ("mode", "TEXT NOT NULL DEFAULT ''"),
    ("asked_at", "TEXT"),
    ("due_at", "TEXT"),
    ("posted_at", "TEXT"),
    ("decided_at", "TEXT"),
    ("bot_msg_id", "INTEGER"),
    ("short", "INTEGER NOT NULL DEFAULT 0"),
)


def ensure_columns(store) -> None:
    if _columns_ready["done"]:
        return
    have = {r[1] for r in store.execute("PRAGMA table_info(proactive)").fetchall()}
    for name, decl in _NEW_COLUMNS:
        if name not in have:
            store.execute(f"ALTER TABLE proactive ADD COLUMN {name} {decl}")
    store.execute("CREATE INDEX IF NOT EXISTS idx_proactive_msg ON proactive(chat_id, msg_id)")
    store.execute("CREATE INDEX IF NOT EXISTS idx_proactive_status ON proactive(status, due_at)")
    store.commit()
    _columns_ready["done"] = True


def _open():
    store = kb.connect()
    ensure_columns(store)
    return store


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fmt(when: datetime) -> str:
    """UTC-рядок; наївний час вважаємо UTC (housing_monitor передає datetime.utcnow())."""
    if when.tzinfo is None:
        return when.strftime(TS)
    return when.astimezone(timezone.utc).strftime(TS)


def _parse(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:19], TS).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def due_time(now: datetime, delay_min: int, night_from: int, night_to: int, morning: str) -> datetime:
    """now + затримка; якщо потрапляє в ніч — на ранок (morning, за Берліном)."""
    due = now + timedelta(minutes=delay_min)
    local = due.astimezone(BERLIN)
    hour = local.hour
    night = (hour >= night_from or hour < night_to) if night_from > night_to else (night_from <= hour < night_to)
    if not night:
        return due
    try:
        mh, mm = [int(x) for x in morning.split(":", 1)]
    except ValueError:
        mh, mm = night_to, 30
    day = local.date() if hour < night_to else (local + timedelta(days=1)).date()
    target = BERLIN.localize(datetime(day.year, day.month, day.day, mh, mm))
    return target.astimezone(timezone.utc)


def _counted_auto() -> str:
    # 23.12.2026 (перевірка): 'working' теж рахується — інакше два питання, що прийшли, поки модель думає
    # (5–60 с), обидва проходять межі «чат раз на 10 хв» і «одна людина раз на добу».
    return "status IN ('working', 'scheduled', 'sent', 'removed', 'criticized')"


def auto_limit_reason(store, chat_id: int, user_id: Optional[int], question: str, now: datetime) -> Optional[str]:
    counted = _counted_auto()
    if user_id:
        since = _fmt(now - timedelta(hours=setting("user_hours")))
        if store.execute(f"SELECT 1 FROM proactive WHERE {counted} AND user_id = ? AND created_at >= ?",
                         (user_id, since)).fetchone():
            return "limit_user"
        since = _fmt(now - timedelta(days=setting("same_days")))
        for row in store.execute(
                "SELECT question FROM proactive WHERE user_id = ? AND created_at >= ? "
                "AND status IN ('scheduled', 'sent', 'preview', 'removed', 'criticized')", (user_id, since)):
            if similar(row["question"], question):
                return "repeat_user"
    since = _fmt(now - timedelta(minutes=setting("chat_gap_min")))
    if store.execute(f"SELECT 1 FROM proactive WHERE {counted} AND chat_id = ? AND created_at >= ?",
                     (chat_id, since)).fetchone():
        return "limit_chat"
    if store.execute(f"SELECT COUNT(*) FROM proactive WHERE {counted} AND created_at >= ?",
                     (_fmt(now - timedelta(hours=1)),)).fetchone()[0] >= setting("per_hour"):
        return "limit_hour"
    if store.execute(f"SELECT COUNT(*) FROM proactive WHERE {counted} AND created_at >= ?",
                     (_fmt(now - timedelta(days=1)),)).fetchone()[0] >= setting("per_day"):
        return "limit_day"
    return None


def _record(chat_id: int, msg_id: int, user_id: Optional[int], question: str, status: str, reason: str,
            current_mode: str, level: str = "", asked_at: Optional[datetime] = None) -> int:
    with _db_lock:
        store = _open()
        try:
            row_id = store.execute(
                "INSERT INTO proactive(chat_id, msg_id, user_id, question, status, reason, mode, level, asked_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (chat_id, msg_id, user_id, (question or "")[:1000], status, reason, current_mode, level,
                 _fmt(asked_at) if asked_at else None),
            ).lastrowid
            store.commit()
            return int(row_id)
        finally:
            store.close()


def _update(row_id: int, **fields) -> None:
    if not fields:
        return
    keys = ", ".join(f"{k} = ?" for k in fields)
    with _db_lock:
        store = _open()
        try:
            store.execute(f"UPDATE proactive SET {keys} WHERE id = ?", tuple(fields.values()) + (row_id,))
            store.commit()
        finally:
            store.close()


def _seen(chat_id: int, msg_id: int) -> bool:
    with _db_lock:
        store = _open()
        try:
            return store.execute("SELECT 1 FROM proactive WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                                 (chat_id, msg_id)).fetchone() is not None
        finally:
            store.close()


# ── Обробка нового питання ────────────────────────────────────────────────

SUPPRESS_HINT = ("duplicate", "old", "sensitive", "rules")


def process(message, user, text: str, context: CallbackContext) -> Tuple[bool, bool]:
    """Повертає (handled, suppress_hint).

    handled=False — не наша справа (режим off або це не питання): kb_search поводиться як раніше.
    suppress_hint=True — підказку каталогу не слати (вже відповіли / відповідь чекає / тема заборонена)."""
    from user_handlers import kb_search

    current = mode()
    if current == "off":
        return False, False
    if foreign_source(message):
        return True, True
    chat_id, msg_id = message.chat_id, message.message_id
    pre = pre_reason(text)
    is_question = kb_search.looks_like_question(text)
    if pre != "rules" and not is_question:
        return False, False
    asked = message.date
    if asked is not None and asked.tzinfo is None:
        asked = asked.replace(tzinfo=timezone.utc)
    now = _now()
    if _seen(chat_id, msg_id):
        return True, True
    if asked is not None and (now - asked) > timedelta(minutes=setting("max_age_min")):
        _record(chat_id, msg_id, user.id, text, "silent", "old", current, asked_at=asked)
        return True, True
    if pre and pre != "rules":
        _record(chat_id, msg_id, user.id, text, "silent", pre, current, asked_at=asked)
        return True, pre in SUPPRESS_HINT
    if pre != "rules" and not kb_search.ready():
        return False, False
    level = "A" if pre == "rules" else topic_level(text)
    if current == "auto" and level == "C" and setting("strict_topics"):
        _record(chat_id, msg_id, user.id, text, "silent", "topic_unsure", current, level, asked)
        return True, False
    # Перевірка меж і запис 'working' — під одним замком: обробник run_async, повідомлення йдуть паралельно.
    row_id = None
    with _db_lock:
        store = _open()
        try:
            if current == "auto":
                limit = auto_limit_reason(store, chat_id, user.id, text, now)
            else:
                limit = None if kb_search._limits_ok(store, chat_id, user.id) else "limit_draft"
            if not limit:
                row_id = int(store.execute(
                    "INSERT INTO proactive(chat_id, msg_id, user_id, question, status, reason, mode, level, asked_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (chat_id, msg_id, user.id, (text or "")[:1000], "working", "", current, level,
                     _fmt(asked) if asked else None)).lastrowid)
                store.commit()
        finally:
            store.close()
    if limit:
        _record(chat_id, msg_id, user.id, text, "silent", limit, current, level, asked)
        return True, pre == "rules"
    link = getattr(message, "link", "") or ""
    if pre == "rules":
        body, sources = rules_text(), []
        reason = None
    else:
        try:
            body, sources = kb_search.answer(text, proactive=True, auto=(current == "auto"), exclude_msg_id=msg_id)
        except Exception:
            logger.exception("Auto answer: model failed")
            body, sources = "", []
        body, cut = cut_excluded(body)
        if cut and _points(body) < setting("min_points"):
            reason = "excluded"
        else:
            reason = post_reason(body, msg_id, setting("min_points"), setting("fresh_year"))
    if reason:
        _update(row_id, status="silent", reason=reason, answer=(body or "")[:4000])
        logger.info("Auto answer: silent (%s) for message %s", reason, msg_id)
        return True, False
    bot_username = getattr(context.bot, "username", "") or ""
    if current == "draft":
        if pre == "rules":
            final = body
        else:
            from user_handlers.source_line import normalize_source_line as _normalize_source_line

            final = _normalize_source_line(kb_search._proactive_text(body, text, bot_username), sources[:3])
            if level == "B":
                import i18n

                final = final.replace("\n\nПитайте ще:", "\n\n" + i18n.t("autoans.legal", "uk") + "\n\nПитайте ще:", 1)
        status = "error"
        if ADMIN_ID:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("📤 Відповісти в чаті", callback_data=f"kbp:send:{row_id}"),
                InlineKeyboardButton("✖ Ні", callback_data=f"kbp:skip:{row_id}"),
            ]])
            try:
                context.bot.send_message(
                    ADMIN_ID,
                    f"🤖 Автовідповідь (чернетка)\nПитання: {text[:500]}\n{link}\n\n— — —\n{final}"[:4000],
                    reply_markup=keyboard, parse_mode=None, disable_web_page_preview=True,
                )
                status = "preview"
            except Exception:
                logger.exception("Proactive preview to admin failed")
        _update(row_id, status=status, answer=final)
        return True, pre == "rules"
    final = body if pre == "rules" else compose(body, text, level, bot_username)
    due = due_time(now, setting("delay_min"), setting("night_from"), setting("night_to"), setting("morning"))
    _update(row_id, status="scheduled", answer=final, due_at=_fmt(due))
    logger.info("Auto answer: scheduled for message %s at %s", msg_id, _fmt(due))
    return True, True


# ── Відправка за таймером ─────────────────────────────────────────────────

def people_check(chat_id: int, msg_id: int, asker_id: Optional[int]) -> Tuple[Optional[str], bool]:
    """(причина мовчати або None, коротка версія?) за повідомленнями чату в bot.db."""
    try:
        main = kb.main_db()
        try:
            replies = main.execute(
                "SELECT from_id, text FROM message WHERE from_chat = ? AND reply_to_msg_id = ?",
                (chat_id, msg_id)).fetchall()
            own = main.execute(
                "SELECT text FROM message WHERE from_chat = ? AND from_id = ? AND id > ? ORDER BY id LIMIT 30",
                (chat_id, asker_id or 0, msg_id)).fetchall()
        finally:
            main.close()
    except Exception:
        logger.warning("Auto answer: chat history not readable", exc_info=True)
        return None, False
    others = [r for r in replies if r["from_id"] != asker_id]
    if any(_CONTACT_RE.search(r["text"] or "") for r in others):
        return "people_answered", False
    if any(_DONE_RE.search(r["text"] or "") for r in own) or any(
            r["from_id"] == asker_id and _DONE_RE.search(r["text"] or "") for r in replies):
        return "asker_done", False
    return None, bool(others)


def _markup(row_id: int, question: str, rules: bool = False):
    import i18n
    from user_handlers import kb_search

    rows: List[List[InlineKeyboardButton]] = []
    if rules:
        rows.append([InlineKeyboardButton(i18n.t("autoans.btn.adbot", "uk"),
                                          url=f"https://t.me/{ADBOT_USERNAME}?start=chat")])
    else:
        base = kb_search._proactive_markup(question)
        if base is not None:
            rows.extend([list(r) for r in base.inline_keyboard])
    rows.append([InlineKeyboardButton(i18n.t("autoans.btn.remove", "uk"), callback_data=f"kba:rm:{row_id}")])
    return InlineKeyboardMarkup(rows)


def _short_version(row) -> str:
    """Коротка версія вже готової відповіді: перші short_points пунктів."""
    import i18n

    text = row["answer"] or ""
    header = i18n.t("autoans.header", "uk")
    footer = "\n\n" + i18n.t("autoans.more", "uk")
    body = text[len(header):] if text.startswith(header) else text
    body = body.split(footer)[0]
    tail = ""
    legal = i18n.t("autoans.legal", "uk")
    if legal in body:
        body = body.replace("\n\n" + legal, "")
        tail = "\n\n" + legal
    return header + "\n\n" + trim_body(body, setting("short_points"), setting("body_max")) + tail + footer


LATE_MIN = 30     # відповідь, що чекала, але час минув більш ніж на стільки хвилин (бот лежав), не йде


def send_pace(chat_id: int, now: datetime):
    """None — можна слати; datetime — відкласти до цього часу (чат раз на chat_gap_min); рядок — причина мовчати."""
    with _db_lock:
        store = _open()
        try:
            last = store.execute(
                "SELECT MAX(posted_at) FROM proactive WHERE chat_id = ? AND posted_at IS NOT NULL AND mode = 'auto'",
                (chat_id,)).fetchone()[0]
            hour = store.execute(
                "SELECT COUNT(*) FROM proactive WHERE posted_at >= ? AND mode = 'auto'",
                (_fmt(now - timedelta(hours=1)),)).fetchone()[0]
            day = store.execute(
                "SELECT COUNT(*) FROM proactive WHERE posted_at >= ? AND mode = 'auto'",
                (_fmt(now - timedelta(days=1)),)).fetchone()[0]
        finally:
            store.close()
    if day >= setting("per_day"):
        return "limit_day"
    if hour >= setting("per_hour"):
        return "limit_hour"
    last_at = _parse(last)
    gap = timedelta(minutes=setting("chat_gap_min"))
    if last_at is not None and now - last_at < gap:
        return last_at + gap
    return None


def send_due(bot, now: Optional[datetime] = None) -> int:
    """Відправляє відповіді, чий час настав. Повертає, скільки пішло в чат."""
    now = now or _now()
    with _db_lock:
        store = _open()
        try:
            rows = store.execute(
                "SELECT * FROM proactive WHERE status = 'scheduled' AND due_at <= ? ORDER BY due_at LIMIT 10",
                (_fmt(now),)).fetchall()
            store.execute("UPDATE proactive SET status = 'error', reason = 'stuck' WHERE status = 'working' "
                          "AND created_at < ?", (_fmt(now - timedelta(minutes=30)),))
            store.commit()
        finally:
            store.close()
    sent = 0
    for row in rows:
        current = mode()
        if current != "auto":
            if current == "draft" and ADMIN_ID:
                _to_draft(bot, row)
            else:
                _update(row["id"], status="silent", reason="mode_off")
            continue
        # 23.12.2026 (перевірка): бот лежав (перезапуск, збій) і час давно минув — не наздоганяємо вчорашнє.
        due = _parse(row["due_at"])
        if due is not None and now - due > timedelta(minutes=LATE_MIN):
            _update(row["id"], status="silent", reason="late")
            continue
        # ніч могла настати, поки чекали: переносимо на ранок
        later = due_time(now, 0, setting("night_from"), setting("night_to"), setting("morning"))
        if later > now + timedelta(minutes=1):
            _update(row["id"], due_at=_fmt(later))
            continue
        # 23.12.2026 (перевірка): кілька відповідей, що чекали ранку, не сиплемо в чат разом — межі за фактом відправки.
        pace = send_pace(row["chat_id"], now)
        if isinstance(pace, datetime):
            _update(row["id"], due_at=_fmt(pace))
            continue
        if pace:
            _update(row["id"], status="silent", reason=pace)
            continue
        reason, short = people_check(row["chat_id"], row["msg_id"], row["user_id"])
        if reason:
            _update(row["id"], status="silent", reason=reason)
            continue
        is_rules = row["answer"].startswith(rules_text()[:20])
        text = _short_version(row) if short and not is_rules else row["answer"]
        try:
            posted = bot.send_message(
                row["chat_id"], text, reply_to_message_id=row["msg_id"], allow_sending_without_reply=False,
                parse_mode=None, disable_web_page_preview=True,
                reply_markup=_markup(row["id"], row["question"] or "", rules=is_rules),
            )
        except Exception as exc:
            gone = "not found" in str(exc).lower()
            _update(row["id"], status="silent" if gone else "error", reason="question_deleted" if gone else "send_failed")
            logger.warning("Auto answer: not sent for row %s: %s", row["id"], exc)
            continue
        _update(row["id"], status="sent", posted_at=_fmt(_now()), bot_msg_id=getattr(posted, "message_id", None),
                short=1 if short else 0, answer=text)
        sent += 1
        try:
            from user_handlers import masters_hint

            if masters_hint.enabled() and masters_hint.match(row["question"] or "") is not None:
                masters_hint.note_sent(row["chat_id"], row["user_id"] or 0)
        except Exception:
            pass
    return sent


def _to_draft(bot, row) -> None:
    """Вимкнули авто, поки відповідь чекала: як раніше — чернетка власнику."""
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📤 Відповісти в чаті", callback_data=f"kbp:send:{row['id']}"),
        InlineKeyboardButton("✖ Ні", callback_data=f"kbp:skip:{row['id']}"),
    ]])
    try:
        bot.send_message(ADMIN_ID, f"🤖 Автовідповідь (чернетка)\nПитання: {(row['question'] or '')[:500]}\n\n— — —\n"
                                   f"{row['answer']}"[:4000],
                         reply_markup=keyboard, parse_mode=None, disable_web_page_preview=True)
        _update(row["id"], status="preview", mode="draft")
    except Exception:
        logger.exception("Auto answer: draft to admin failed")
        _update(row["id"], status="error", reason="draft_failed")


def tick_job(context: CallbackContext) -> None:
    try:
        # режим міг змінитися правкою bot_switches.json чи файлом AUTO_OFF, а не командою: пробний період для зведення
        track_mode()
    except Exception:
        logger.exception("Auto answer: auto mode bookkeeping failed")
    try:
        send_due(context.bot)
    except Exception:
        logger.exception("Auto answer tick failed")


# ── Прибрати відповідь: кнопка й відповідь-скарга ──────────────────────────

def _is_chat_admin(bot, chat_id: int, user_id: int) -> bool:
    if ADMIN_ID and user_id == ADMIN_ID:
        return True
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return getattr(member, "status", "") in ("creator", "administrator")
    except Exception:
        return False


def _after_removal(bot) -> None:
    """3 прибрання чи скарги за 7 днів — режим сам повертається в чернетки (рядок у зведенні)."""
    with _db_lock:
        store = _open()
        try:
            count = store.execute(
                "SELECT COUNT(*) FROM proactive WHERE status IN ('removed', 'criticized') AND decided_at >= ?",
                (_fmt(_now() - timedelta(days=7)),)).fetchone()[0]
        finally:
            store.close()
    if count >= setting("removals_limit") and configured_mode() == "auto":
        try:
            set_mode("draft")
        except Exception:
            logger.exception("Auto answer: could not switch back to drafts")
            return
        note_autopause()
        try:
            from user_jobs import admin_digest

            admin_digest.queue("answers:rollback",
                               f"🟡 Автоответы сами вернулись в черновики\nПричина: убрали или пожаловались {count} раз за 7 дней",
                               kind="warn")
        except Exception:
            pass


def remove_answer(bot, row_id: int, by_user: int, how: str) -> str:
    """Видаляє відповідь бота. Повертає ключ тексту для людини."""
    with _db_lock:
        store = _open()
        try:
            row = store.execute("SELECT * FROM proactive WHERE id = ?", (row_id,)).fetchone()
        finally:
            store.close()
    if row is None or row["status"] != "sent" or not row["bot_msg_id"]:
        return "autoans.remove_gone"
    if by_user != row["user_id"] and not _is_chat_admin(bot, row["chat_id"], by_user):
        return "autoans.remove_denied"
    try:
        bot.delete_message(row["chat_id"], row["bot_msg_id"])
    except Exception:
        logger.warning("Auto answer: could not delete bot message %s", row["bot_msg_id"], exc_info=True)
    who = "asker" if by_user == row["user_id"] else "admin"
    _update(row_id, status=how, reason=f"by_{who}", decided_at=_fmt(_now()))
    _after_removal(bot)
    return "autoans.removed"


def on_button(update: Update, context: CallbackContext) -> None:
    import i18n

    query = update.callback_query
    try:
        _, action, raw = query.data.split(":", 2)
        row_id = int(raw)
    except ValueError:
        query.answer()
        return
    if action != "rm":
        query.answer()
        return
    key = remove_answer(context.bot, row_id, query.from_user.id, "removed")
    query.answer(i18n.t(key, "uk"), show_alert=key != "autoans.removed")


def maybe_criticism(message, user, context: CallbackContext) -> bool:
    """Відповідь на повідомлення бота «не те / застаріло / бот, прибери» від автора питання чи адміна."""
    replied = getattr(message, "reply_to_message", None)
    if replied is None or replied.from_user is None or not replied.from_user.is_bot:
        return False
    if not _CRITIC_RE.search(message.text or ""):
        return False
    with _db_lock:
        store = _open()
        try:
            row = store.execute("SELECT id FROM proactive WHERE chat_id = ? AND bot_msg_id = ? AND status = 'sent'",
                                (message.chat_id, replied.message_id)).fetchone()
        finally:
            store.close()
    if row is None:
        return False
    key = remove_answer(context.bot, int(row["id"]), user.id, "criticized")
    return key == "autoans.removed"


# ── Вечірнє зведення (21:00, разом з іншими рядками housing_monitor) ───────

REASON_LABELS = {
    "offer": "объявление/вакансия", "contact_no_q": "пишет рекламодатель", "sensitive": "запретная тема",
    "topic_unsure": "тема не из уверенных", "limit_user": "предел на человека", "repeat_user": "повтор вопроса",
    "limit_chat": "предел чата", "limit_hour": "предел в час", "limit_day": "предел в сутки", "limit_draft": "предел",
    "no_kb": "нет в справочнике", "self_link": "советовал само объявление", "thin": "мало пунктов",
    "stale": "только старое", "people_answered": "люди уже ответили", "asker_done": "автор уже нашёл",
    "question_deleted": "вопрос удалили", "mode_off": "режим выключен", "old": "старое/изменённое сообщение",
    "late": "опоздал (бот не работал)", "excluded": "остались только исключённые контакты",
}


def _mask(text: str, limit: int = 60) -> str:
    out = re.sub(r"https?://\S+|t\.me/\S+", "[ссылка]", text or "")
    out = re.sub(r"@\w+", "@…", out)
    out = re.sub(r"\+?\d[\d\s\-()/]{6,}\d", "[номер]", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out[:limit] + ("…" if len(out) > limit else "")


def _window_rows(since: datetime, until: datetime):
    with _db_lock:
        store = _open()
        try:
            rows = store.execute(
                "SELECT * FROM proactive WHERE created_at >= ? AND created_at < ? ORDER BY id",
                (_fmt(since), _fmt(until))).fetchall()
            removed = store.execute(
                "SELECT COUNT(*) FROM proactive WHERE status IN ('removed', 'criticized') "
                "AND decided_at >= ? AND decided_at < ?", (_fmt(since), _fmt(until))).fetchone()[0]
        finally:
            store.close()
    return rows, removed


def summary_text(since: datetime, until: datetime, label: str = "", examples: bool = True,
                 hint: Optional[str] = None) -> str:
    try:
        rows, removed = _window_rows(since, until)
    except Exception:
        logger.exception("Auto answer summary failed")
        return ""
    return _summary_from(rows, removed, label, examples, hint)


def _summary_from(rows, removed: int, label: str = "", examples: bool = True, hint: Optional[str] = None) -> str:
    if not rows and not removed:
        return ""
    sent = [r for r in rows if r["status"] in ("sent", "removed", "criticized") and r["mode"] == "auto"]
    shorts = sum(1 for r in sent if r["short"])
    silent = [r for r in rows if r["status"] == "silent"]
    drafts = [r for r in rows if r["mode"] == "draft" and r["status"] in ("preview", "sent", "rejected")]
    waiting = sum(1 for r in rows if r["status"] == "scheduled")
    if not sent and not silent and not removed and not waiting:
        return ""
    by_reason: Dict[str, int] = {}
    for r in silent:
        by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + 1
    reasons = ", ".join(f"{REASON_LABELS.get(k, k)} {v}" for k, v in sorted(by_reason.items(), key=lambda kv: -kv[1]))
    head = f"🤖 <b>Автоответы в чате</b>{label} (режим: {mode()}): "
    parts = []
    if sent:
        parts.append(f"ответил {len(sent)}" + (f" (коротко {shorts})" if shorts else ""))
    if drafts:
        parts.append(f"черновиков вам {len(drafts)}")
    if waiting:
        parts.append(f"ждут утра {waiting}")
    parts.append(f"промолчал {len(silent)}" + (f": {reasons}" if reasons else ""))
    parts.append(f"убрали {removed}")
    lines = [head + "; ".join(parts) + "."]
    if examples:
        shown = [r for r in sent[:2]] + [r for r in silent[:3]]
        for r in shown[:3]:
            what = "ответил" if r in sent else "молчал: " + REASON_LABELS.get(r["reason"], r["reason"])
            lines.append(f"• «{html.escape(_mask(r['question']))}» → {html.escape(what)}")
    lines.append(hint if hint is not None else "Вернуть черновики: /answers draft · выключить всё: /auto_off")
    return "\n".join(lines)


def digest_item(since: datetime, until: datetime, weekly: bool = False,
                now: Optional[datetime] = None) -> Optional[dict]:
    """Рядок автовідповідей для зведення 21:00 за правилами тиші (24.12.2026).

    Обіцяно Артему: після ввімкнення auto він щовечора бачить один такий рядок і судить, як бот справляється.
    - auto, перші digest_daily_days днів з ввімкнення (перше або нове після draft/off/AUTO_OFF, див. track_mode) — щодня (kind "info", «Для сведения»);
    - за добу прибрали хоч одну відповідь бота або спрацювала автопауза (сам повернувся в чернетки) —
      завжди, у «Требует тебя» (kind "need"), навіть якщо режим уже draft через ту саму автопаузу;
    - далі — раз на тиждень (weekly=True: той самий день, що й інші тижневі рядки) одним рядком за 7 днів;
    - draft і off без автопаузи — рядка немає. None — рядка немає.
    Помилка бази не глушить «Требует тебя»: якщо була автопауза, рядок усе одно буде."""
    now = now or _now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    paused = paused_between(since, until)
    current = track_mode(now)
    if current != "auto" and not paused:
        return None
    started = auto_since()
    try:
        rows, removed = _window_rows(since, until)
    except Exception:
        logger.exception("Auto answer digest line failed")
        if not paused:
            raise
        rows, removed = [], 0
    if paused or removed:
        hint = ("Снова включить: /answers auto · оставить черновики: ничего не делать" if current != "auto"
                else "Вернуть черновики: /answers draft · выключить всё: /auto_off")
        text = _summary_from(rows, removed, hint=hint)
        if paused:
            pause = "🟡 Автоответы сами вернулись в черновики (убирали ответы бота)"
            text = pause + ("\n" + text if text else "\n" + hint)
        return {"key": "answers", "kind": "need", "text": text, "paused": paused}
    days = setting("digest_daily_days")
    if started is None or now - started < timedelta(days=max(0, days)):
        day_no = 1 if started is None else (now - started).days + 1
        label = f" · день {day_no} из {days}"
        text = _summary_from(rows, removed, label=label) or (
            f"🤖 <b>Автоответы в чате</b>{label} (режим: {current}): за сутки подходящих вопросов не было.")
        return {"key": "answers", "kind": "info", "text": text}
    if not weekly:
        return None
    try:
        week_rows, week_removed = _window_rows(until - timedelta(days=7), until)
    except Exception:
        logger.exception("Auto answer weekly line failed")
        raise
    text = _summary_from(week_rows, week_removed, label=" за неделю", examples=False, hint="")
    if not text:
        text = f"🤖 <b>Автоответы в чате</b> за неделю (режим: {current}): подходящих вопросов не было."
    return {"key": "week:answers", "kind": "week", "text": text.rstrip("\n")}


# ── Команди власника ─────────────────────────────────────────────────────

def _stats_text() -> str:
    since = _fmt(_now() - timedelta(days=7))
    with _db_lock:
        store = _open()
        try:
            rows = store.execute("SELECT status, reason FROM proactive WHERE created_at >= ?", (since,)).fetchall()
        finally:
            store.close()
    counts: Dict[str, int] = {}
    for r in rows:
        key = r["status"] if r["status"] != "silent" else "silent:" + (r["reason"] or "")
        counts[key] = counts.get(key, 0) + 1
    lines = [f"Режим: <b>{configured_mode()}</b>" + (" (действует как draft: аварийный выключатель AUTO_OFF)"
                                                     if kill_active() and configured_mode() == "auto" else "")]
    lines.append("За 7 дней: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "ничего"))
    lines.append("Менять: /answers draft | auto | off · аварийно: /auto_off, снять: /auto_on")
    return "\n".join(lines)


def owner_command(update: Update, context: CallbackContext) -> None:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or not ADMIN_ID or user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    command = parts[0].lstrip("/").split("@")[0].lower() if parts else ""
    try:
        if command == "auto_off":
            path = KILL_FILES[0]
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(_fmt(_now()) + " /auto_off\n")
            message.reply_text("⛔ Автоответы снова черновиками вам (файл AUTO_OFF). Вернуть: /auto_on", parse_mode=None)
            return
        if command == "auto_on":
            try:
                os.remove(KILL_FILES[0])
            except FileNotFoundError:
                pass
            extra = ""
            if kill_active():
                extra = "\nНо стоит общий выключатель рекламного бота: /auto_on в @" + ADBOT_USERNAME
            message.reply_text("✅ Выключатель снят." + extra, parse_mode=None)
            return
        if len(parts) >= 2 and parts[1].lower() in MODES:
            set_mode(parts[1].lower())
            message.reply_text(f"Готово: answers_mode = {parts[1].lower()}", parse_mode=None)
        message.reply_text(_stats_text(), parse_mode="HTML")
    except Exception:
        logger.exception("answers command failed")
        message.reply_text("Не вышло, смотри журнал.", parse_mode=None)


callback_handler = CallbackQueryHandler(on_button, pattern=r"^kba:")
command_handler = CommandHandler(["answers", "auto_off", "auto_on"], owner_command, filters=Filters.chat_type.private)
