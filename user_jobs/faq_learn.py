"""
Weekly job: scan ALL topic categories for new FAQ entries.
For each of 53 categories, fetches recent messages from the DB,
extracts practical facts via Gemini, deduplicates, and auto-saves to faq.json.
Admin gets a summary. No manual intervention needed.

27.12.2026: a busy gateway no longer costs a week. On HTTP 429 we wait as long as
the gateway says, then ask the spare model; categories that still got no answer
(or were cut off by a restart) are kept in faq_learn_missed.json and picked up
by run_faq_learn_missed the next night.
"""

import json
import logging
import os
import re
import threading
import time

from datetime import datetime, timedelta
from typing import List, Dict, Optional

from sqlalchemy import func
from telegram.ext import CallbackContext

from database import Chat, DBSession, Message, User
from user_handlers import msg_ai

logger = logging.getLogger(__name__)

_ADMIN_ID_RAW      = os.getenv("ADMIN_ID", "").strip()
try:
    ADMIN_ID = int(_ADMIN_ID_RAW) if _ADMIN_ID_RAW else None
except ValueError:
    logger.warning("Invalid ADMIN_ID; FAQ admin notifications are disabled")
    ADMIN_ID = None
FAQ_PATH           = os.getenv("FAQ_PATH", "/app/config/faq.json")
LEARN_DAYS         = int(os.getenv("FAQ_LEARN_DAYS", "30"))    # look back N days
MSGS_PER_CAT       = int(os.getenv("FAQ_MSGS_PER_CAT", "100")) # messages fetched per category
SLEEP_BETWEEN      = float(os.getenv("FAQ_SLEEP", "1.5"))       # seconds between AI calls
MISSED_PATH        = os.getenv("FAQ_MISSED_PATH") or os.path.join(os.path.dirname(FAQ_PATH) or ".", "faq_learn_missed.json")
RATE_LIMIT_MAX_WAIT = 120      # longest wait on HTTP 429; told to wait longer -> the spare model at once
RATE_LIMIT_DEFAULT_WAIT = 30   # the gateway did not say how long
MAIN_MODEL_PAUSE   = 300       # main model still silent after the wait: use the spare one this long
GIVE_UP_AFTER      = 3         # so many chunks in a row without any model: leave the rest for the next night

_run_lock = threading.Lock()   # the weekly run and the nightly pick-up both rewrite faq.json

_BOT_ADDRESS_PATTERN = (
    r"(?<!\w)(?:потсдамбот|посдамбот|потсдам\ бот)(?!\w)"
)
_BOT_ADDRESS_RE = re.compile(_BOT_ADDRESS_PATTERN)

# ── All topic categories
CATEGORIES = [
    # ── Medical ──────────────────────────────────────────────────────────────
    {"name": "Терапевт / Hausarzt",
     "search": ["терапевт", "hausarzt", "семейный врач", "сімейний лікар", "116117"]},
    {"name": "Педіатр / Kinderarzt",
     "search": ["педіатр", "педиатр", "kinderarzt", "дитячий лікар", "детский врач"]},
    {"name": "Стоматолог / Zahnarzt",
     "search": ["стоматолог", "zahnarzt", "зубной", "зубний"]},
    {"name": "Гінеколог / Frauenarzt",
     "search": ["гінеколог", "гинеколог", "gynäkologe", "frauenarzt"]},
    {"name": "Ортопед / Травматолог",
     "search": ["ортопед", "травматолог", "orthopäde"]},
    {"name": "Невролог / Психолог / Психіатр",
     "search": ["невролог", "психолог", "психіатр", "psychiater", "neurologe"]},
    {"name": "Офтальмолог / Augenarzt",
     "search": ["офтальмолог", "окулист", "augenarzt", "окуліст"]},
    {"name": "Дерматолог / Hautarzt",
     "search": ["дерматолог", "hautarzt"]},
    {"name": "Онколог / Кардіолог / Уролог / Ендокринолог",
     "search": ["онколог", "кардіолог", "кардиолог", "уролог", "ендокринолог"]},
    {"name": "Логопед / Ерготерапевт",
     "search": ["логопед", "ergo", "ерготерапевт", "мовлення"]},
    {"name": "Медичний перекладач",
     "search": ["перекладач лікар", "переводчик врач", "dolmetscher arzt"]},
    {"name": "Krankenversicherung / Страховка",
     "search": ["krankenversicherung", "страховка", "страхування", "AOK", "TK", "Barmer"]},
    {"name": "Ліки / Рецепт / Аптека",
     "search": ["рецепт", "rezept", "ліки", "лекарства", "аптека", "apotheke"]},
    # ── Documents / Government ────────────────────────────────────────────────
    {"name": "Ausländerbehörde / ВНЖ",
     "search": ["ausländerbehörde", "aufenthaltstitel", "внж", "fiktionsbescheinigung"]},
    {"name": "Jobcenter / Bürgergeld",
     "search": ["jobcenter", "bürgergeld", "ausbildung", "beralter", "берате"]},
    {"name": "Sozialamt",
     "search": ["sozialamt", "соціальний", "социальный"]},
    {"name": "Familienkasse / Kindergeld",
     "search": ["familienkasse", "kindergeld", "kinderzuschlag", "кіндергельт"]},
    {"name": "Паспорт / Посольство / Консульство",
     "search": ["паспорт", "посольство", "консульство", "закордонний паспорт", "embassy"]},
    {"name": "Anmeldung / Реєстрація",
     "search": ["anmeldung", "прописка", "реєстрація", "meldeadresse"]},
    {"name": "BAMF / Інтеграційний курс / Zuweisung",
     "search": ["bamf", "zuweisung", "цувайзунг", "integrationskurs", "infopoint"]},
    {"name": "Wohngeld",
     "search": ["wohngeld", "вонгельд", "субсидія на житло"]},
    {"name": "Steuer / Finanzamt / Податки",
     "search": ["steuer", "steuernummer", "finanzamt", "податок", "налог"]},
    # ── Housing ───────────────────────────────────────────────────────────────
    {"name": "Пошук квартири / WBS",
     "search": ["wohnung", "квартира", "житло", "wbs", "wohnungssuche"]},
    {"name": "Kaution / Залог",
     "search": ["kaution", "залог", "завдаток", "kautionshilfe"]},
    {"name": "Меблі / Kleinanzeigen / Безкоштовно",
     "search": ["kleinanzeigen", "меблі безкоштовно", "мебель бесплатно", "меблі б/в"]},
    {"name": "Ремонт / Handwerker / Майстер",
     "search": ["handwerker", "майстер", "ремонт", "сантехнік", "електрик"]},
    # ── Transport ─────────────────────────────────────────────────────────────
    {"name": "VBB / Deutschlandticket / Проїзний",
     "search": ["vbb", "deutschlandticket", "mobilitätsticket", "проїзний"]},
    {"name": "Авто / Führerschein / TÜV",
     "search": ["führerschein", "водійські права", "tüv", "kfz", "haftpflicht"]},
    # ── Work & Education ──────────────────────────────────────────────────────
    {"name": "Робота / Minijob / Arbeit",
     "search": ["arbeit", "minijob", "робота", "работа", "teilzeit"]},
    {"name": "Курси німецької / Sprachkurs",
     "search": ["sprachkurs", "deutschkurs", "курс мови", "vhs", "volkshochschule"]},
    {"name": "Диплом / Визнання освіти / Anabin",
     "search": ["anabin", "диплом", "визнання", "studium", "anerkennung"]},
    {"name": "Репетитор / Nachhilfe",
     "search": ["репетитор", "nachhilfe", "навчання дітей"]},
    # ── Financial & Legal ─────────────────────────────────────────────────────
    {"name": "Банк / Konto / Sparkasse",
     "search": ["konto", "банк", "рахунок", "sparkasse", "volksbank"]},
    {"name": "Юрист / Rechtsberatung / Anwalt",
     "search": ["rechtsberatung", "anwalt", "юрист", "правова допомога", "адвокат"]},
    {"name": "Переклади / Присяжний перекладач",
     "search": ["beglaubigte übersetzung", "присяжний перекладач", "переклад документів"]},
    # ── Food & Social ─────────────────────────────────────────────────────────
    {"name": "Tafel / Їжа безкоштовно / DRK",
     "search": ["tafel", "lebensmittel", "їжа безкоштовно", "гуманитарка", "drk"]},
    {"name": "AWO / Caritas / Консультації організацій",
     "search": ["awo", "caritas", "diakonie", "migrationsberatung", "kindermut",
                "schillertreff", "neuendorfer", "sellostrasse"]},
    {"name": "Психологічна допомога / Криза / Trauma",
     "search": ["психолог безкоштовно", "психолог бесплатно", "травма", "криза", "krisenchat"]},
    {"name": "Домашнє насилля / Frauenhaus",
     "search": ["домашнє насилля", "frauenhaus", "насилля", "насилие"]},
    # ── Children & Education ──────────────────────────────────────────────────
    {"name": "Школа / Schule",
     "search": ["schule", "schulamt", "школа", "willkommensklasse"]},
    {"name": "Kita / Дитячий садок",
     "search": ["kita", "krippe", "kindergarten", "дитячий садок", "kita platz"]},
    {"name": "Дитячі гуртки / Sportverein",
     "search": ["sportverein", "спортивна секція", "гурток", "кружок", "kinder sport"]},
    {"name": "Літній табір / Sommercamp",
     "search": ["sommercamp", "feriencamp", "літній табір", "летний лагерь"]},
    # ── Recreation & Culture ──────────────────────────────────────────────────
    {"name": "Заходи / Events для українців",
     "search": ["захід для українців", "концерт", "veranstaltung", "захід"]},
    {"name": "Басейн / Fitnessstudio / Schwimmbad",
     "search": ["schwimmbad", "басейн", "fitnessstudio", "gym", "wellenbad"]},
    {"name": "Бібліотека / Stadtbibliothek",
     "search": ["bibliothek", "stadtbibliothek", "бібліотека"]},
    {"name": "Музеї / Культура",
     "search": ["museum", "музей", "ausstellung", "kostenlos museum"]},
    # ── Practical everyday ────────────────────────────────────────────────────
    {"name": "Інтернет / SIM / Провайдер",
     "search": ["sim karte", "провайдер", "mobilfunk", "internet zuhause"]},
    {"name": "Розпечатати / Відсканувати / Copy-Shop",
     "search": ["drucken", "розпечатати", "copy shop", "сканувати"]},
    {"name": "Перукар / Friseur",
     "search": ["friseur", "перукар", "стрижка", "парикмахер"]},
    {"name": "Швея / Ательє / Ремонт одягу",
     "search": ["швея", "ательє", "ремонт одягу", "schneiderin"]},
    {"name": "Слюсар / Schlüsseldienst",
     "search": ["schlüsseldienst", "слюсар", "замок", "schlüssel"]},
    {"name": "Посилки / Nova Poshta / Перевезення Україна-Германія",
     "search": ["нова пошта", "nova poshta", "посилка", "перевезення"]},
]

EXTRACT_PROMPT = """\
Ти аналітик чату жителів Потсдама. Тема: "{category}".

Знайди до 3 найкорисніших практичних фактів із повідомлень нижче.
Хороші факти: конкретна адреса, телефон, посилання, ім'я фахівця, графік роботи, ціна, порада.
Пропускай: суперечки, скарги, запитання без відповіді, флуд, рекламу.

Формат СТРОГО:
ENTRY_START
KEYWORDS: слово1, слово2, слово3
ANSWER: конкретна практична відповідь (до 400 символів)
DATE: РРРР-ММ-ДД
ENTRY_END

Якщо корисних фактів немає — виведи тільки: NONE

Повідомлення:
{messages}"""


# ── Helpers ───────────────────────────────────────────────────────────────────

def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        logger.error(f"Failed to load {path}: {e}")
        return default


def _save_json(path, data) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.error(f"Failed to save {path}: {e}")
        return False


def _parse_response(raw: str, chunk_date: str) -> List[Dict]:
    if not raw or raw.strip().upper() == "NONE":
        return []
    entries = []
    for block in raw.split("ENTRY_START"):
        block = block.strip()
        if "ENTRY_END" not in block:
            continue
        block = block.split("ENTRY_END")[0].strip()
        fields = {}
        for line in block.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                fields[k.strip().upper()] = v.strip()
        kw_raw = fields.get("KEYWORDS", "")
        answer = fields.get("ANSWER", "").strip()[:400]
        date = fields.get("DATE", chunk_date)
        keywords = [k.strip() for k in kw_raw.split(",") if k.strip()]
        if keywords and len(answer) >= 15:
            if not answer.endswith((".", "!", "?")):
                answer = answer.rstrip(",; ") + "."
            entries.append({"keywords": keywords, "answer": answer, "source_date": date})
    return entries


def _is_duplicate(new_entry: Dict, existing: List[Dict]) -> bool:
    new_kw = {
        str(keyword).strip().casefold()
        for keyword in new_entry.get("keywords", [])
        if str(keyword).strip()
    }
    if not new_kw:
        return False

    for entry in existing:
        ex_kw = {
            str(keyword).strip().casefold()
            for keyword in entry.get("keywords", [])
            if str(keyword).strip()
        }
        if not ex_kw:
            continue
        overlap_ratio = len(new_kw & ex_kw) / min(len(new_kw), len(ex_kw))
        if overlap_ratio >= 0.6:
            return True
    return False


def _fetch_category_messages(session, chat_ids, keywords, days, limit) -> List[str]:
    """Fetch recent messages matching any of the category keywords."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    seen = set()
    msgs = []
    for kw in keywords:
        rows = (
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat.in_(chat_ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
            .filter(Message.date >= cutoff)
            .filter(func.coalesce(Message.text_lower, "").like(f"%{kw.lower()}%"))
            .order_by(Message.date.desc())
            .limit(limit)
            .all()
        )
        for msg, user in rows:
            # Filtered here, not with SQL REGEXP: its Python callback deadlocks
            # the shared connection (see msg_ai._exclude_bot_address).
            if msg._id in seen or _BOT_ADDRESS_RE.search(msg.text_lower or ""):
                continue
            seen.add(msg._id)
            uname = (user.username or user.fullname or "?") if user else "?"
            date_str = msg.date.strftime("%Y-%m-%d") if hasattr(msg.date, "strftime") else ""
            text = (msg.text or "").strip().replace("\n", " ")[:300]
            msgs.append(f"[{date_str}] @{uname}: {text}")
        if len(msgs) >= limit:
            break
    return msgs[:limit]


# ── Model with patience ───────────────────────────────────────────────────────

class _PatientModel:
    """Main model -> wait as told on 429 and ask again -> spare model -> only then a failure."""

    def __init__(self):
        self.main_paused_until = 0.0

    def _ask_main(self, prompt: str) -> msg_ai.AiReply:
        reply = msg_ai.ai_request(prompt, max_tokens=2048, timeout=30)
        if reply.status != 429:
            return reply
        wait = RATE_LIMIT_DEFAULT_WAIT if reply.retry_after is None else reply.retry_after
        if wait <= RATE_LIMIT_MAX_WAIT:
            logger.info(f"  Model is busy, waiting {wait:.0f} s")
            time.sleep(wait + 1)
            reply = msg_ai.ai_request(prompt, max_tokens=2048, timeout=30)
            wait = reply.retry_after or 0
        if not reply.text:
            self.main_paused_until = time.time() + max(wait, MAIN_MODEL_PAUSE)
        return reply

    def ask(self, prompt: str) -> Optional[str]:
        """The answer or None when no model answered (nothing useful is "NONE", so an empty reply is a failure too)."""
        reasons = []
        if time.time() >= self.main_paused_until:
            reply = self._ask_main(prompt)
            if reply.text:
                return reply.text
            reasons.append(reply.reason or "empty reply")
        spare = msg_ai.FAST_AI_MODEL
        if spare != msg_ai.AI_MODEL:
            reply = msg_ai.ai_request(prompt, max_tokens=2048, timeout=60, model=spare)
            if reply.text:
                return reply.text
            reasons.append(f"{spare}: {reply.reason or 'empty reply'}")
        msg_ai._queue_ai_failure("автообучение FAQ, " + ", ".join(reasons or ["модель на паузе"]))
        return None


# ── Categories the model did not get to ───────────────────────────────────────

def _load_missed() -> List[str]:
    names = _load_json(MISSED_PATH, [])
    return [n for n in names if isinstance(n, str)] if isinstance(names, list) else []


def _save_missed(names: List[str]) -> None:
    if names or os.path.exists(MISSED_PATH):
        _save_json(MISSED_PATH, names)


# ── Main job ──────────────────────────────────────────────────────────────────

def _faq_quiet(added: int, total: int, failed: int = 0, catch_up: bool = False) -> bool:
    """23.12.2026: итог автообучения (вс 04:00, ночью) админу не шлём — только журнал тишины.
    В сводку попадёт строка, если FAQ не пополнялся QUIET_FAQ_STALE_WEEKS недель подряд. QUIET_RULES=0 — как было."""
    try:
        from user_jobs import evening_quiet

        return evening_quiet.info_instead_of_message("faq:catchup" if catch_up else "faq:learn",
                                                     f"FAQ автообучение: +{added}", added=int(added),
                                                     total=int(total), failed=int(failed))
    except Exception:
        logger.exception("Could not note the FAQ result quietly")
        return False


def run_faq_learn(context: CallbackContext) -> None:
    """Scheduler entry point — immediately hands off to a daemon thread
    so the job-queue thread is freed and the bot stays responsive."""
    t = threading.Thread(target=_faq_learn_worker, args=(context,), daemon=True, name="faq-learn")
    t.start()


def run_faq_learn_missed(context: CallbackContext) -> None:
    """Nightly: only the categories the last run could not finish. Nothing missed - nothing to do."""
    missed = _load_missed()
    if not missed:
        return
    t = threading.Thread(target=_faq_learn_worker, args=(context, missed), daemon=True, name="faq-learn")
    t.start()


def _faq_learn_worker(context: CallbackContext, only: Optional[List[str]] = None) -> None:
    if not _run_lock.acquire(blocking=False):
        logger.info("FAQ category-learn job is already running, skipping")
        return
    try:
        _learn(context, only)
    except Exception:
        logger.exception("FAQ category-learn job failed; unfinished categories stay for the next night")
    finally:
        _run_lock.release()


def _learn(context: CallbackContext, only: Optional[List[str]] = None) -> None:
    """Scan the topic categories (all of them, or `only` these names) and extract new FAQ entries."""
    catch_up = only is not None
    categories = [c for c in CATEGORIES if not catch_up or c["name"] in only]
    logger.info(f"FAQ category-learn job started ({'pick-up, ' if catch_up else ''}{len(categories)} categories)")

    session = DBSession()
    try:
        chat_ids = [c.id for c in session.query(Chat).filter(Chat.enable == 1).all()]
    finally:
        session.close()

    if not chat_ids:
        logger.info("No active chats, skipping FAQ learn")
        return

    existing_faq = _load_json(FAQ_PATH, [])
    all_entries = list(existing_faq)  # working copy for dedup
    new_entries = []
    missed = []
    silent_in_a_row = 0
    model = _PatientModel()
    # Results are saved at the end, so until then everything counts as missed: a restart loses nothing.
    _save_missed([c["name"] for c in categories])

    total_cats = len(categories)
    for idx, cat in enumerate(categories, 1):
        name = cat["name"]
        keywords = cat["search"]
        if silent_in_a_row >= GIVE_UP_AFTER:
            missed.append(name)
            continue
        logger.info(f"\n[{idx}/{total_cats}] {name}")

        session = DBSession()
        try:
            msgs = _fetch_category_messages(session, chat_ids, keywords, LEARN_DAYS, MSGS_PER_CAT)
        finally:
            session.close()

        if not msgs:
            logger.info("  0 messages found, skipping")
            continue

        logger.info(f"  {len(msgs)} messages found")

        # Process in chunks of 50 messages
        chunk_size = 50
        for i in range(0, len(msgs), chunk_size):
            chunk = msgs[i:i + chunk_size]
            chunk_date = chunk[0][1:11] if chunk else ""
            prompt = EXTRACT_PROMPT.format(category=name, messages="\n".join(chunk))

            raw = model.ask(prompt)
            if raw is None:
                logger.warning("  No model answered, the category is left for the next night")
                missed.append(name)
                silent_in_a_row += 1
                break
            silent_in_a_row = 0

            entries = _parse_response(raw, chunk_date)
            for entry in entries:
                if _is_duplicate(entry, all_entries):
                    logger.info(f"  Duplicate: {entry['keywords'][:3]}")
                    continue
                kw3 = ", ".join(entry["keywords"][:3])
                ans80 = entry["answer"][:80]
                logger.info(f"  + [{kw3}]: {ans80}...")
                new_entries.append(entry)
                all_entries.append(entry)

            time.sleep(SLEEP_BETWEEN)

    if missed:
        logger.warning(f"No model answer for {len(missed)} of {total_cats} categories, next try the next night")
    missed_note = f"Модель не відповіла: {len(missed)} категорій, доберу наступної ночі\n" if missed else ""

    if not new_entries:
        _save_missed(missed)
        logger.info(f"No new FAQ entries found ({total_cats} categories checked)")
        if ADMIN_ID is not None and not _faq_quiet(0, len(existing_faq), len(missed), catch_up) and not catch_up:
            try:
                context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        f"🤖 FAQ авто-навчання: нічого нового за {LEARN_DAYS} днів\n"
                        f"({total_cats - len(missed)} категорій перевірено, дублікатів не рахується)\n"
                        f"{missed_note}"
                        f"Всього в FAQ: {len(existing_faq)}"
                    )
                )
            except Exception:
                pass
        return

    # Save (re-read first: with the waits the run is longer, the admin may have edited the FAQ meanwhile)
    existing_faq = _load_json(FAQ_PATH, existing_faq)
    updated_faq = existing_faq + new_entries
    if not _save_json(FAQ_PATH, updated_faq):
        logger.error("Failed to save updated faq.json")   # everything stays missed: next night again
        return
    _save_missed(missed)

    logger.info(f"\n{'='*60}")
    logger.info(f"Done! Added {len(new_entries)} new entries. FAQ total: {len(updated_faq)}")

    # Summary to admin (grouped by category hint from keywords)
    summary_lines = []
    for e in new_entries:
        kw = ", ".join(e.get("keywords", [])[:3])
        ans = e.get("answer", "")[:80]
        summary_lines.append(f"• [{kw}]: {ans}")

    # Send in chunks (Telegram 4096 char limit)
    header = (
        f"🤖 FAQ авто-навчання: +{len(new_entries)} нових записів\n"
        f"({total_cats - len(missed)} категорій • {LEARN_DAYS} днів • всього в FAQ: {len(updated_faq)})\n"
        f"{missed_note}\n"
    )
    body = "\n".join(summary_lines)
    full_text = header + body
    chunk_size_tg = 3800
    if ADMIN_ID is None:
        logger.warning("ADMIN_ID is not set; FAQ summary notification skipped")
        return
    if _faq_quiet(len(new_entries), len(updated_faq), len(missed), catch_up):
        return
    for i in range(0, len(full_text), chunk_size_tg):
        try:
            context.bot.send_message(chat_id=ADMIN_ID, text=full_text[i:i + chunk_size_tg])
        except Exception as e:
            logger.error(f"Failed to notify admin: {e}")
