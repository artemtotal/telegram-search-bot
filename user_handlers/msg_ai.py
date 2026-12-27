"""
AI-powered chat assistant handler.
Search priority: 1) FAQ, 2) vector search (ChromaDB), 3) keyword fallback.
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, time as dtime, timedelta
from typing import List, Dict, NamedTuple, Optional

import pytz
import requests
from sqlalchemy import func, or_
from telegram import Update
from telegram.ext import CallbackContext, MessageHandler, Filters

from database import Chat, DBSession, Message, SlowSearch, User
from user_jobs.local_embeddings import LOCAL_COLLECTION
from user_handlers import kb_search, search_speed

# ── ChromaDB (lazy init) ──────────────────────────────────────────────────
_chroma_col = None
_chroma_count = 0        # cached once at init; avoids repeated col.count() calls that hang on WSL2
_chroma_failed = False   # set to True after first col.query() timeout; skips ChromaDB thereafter

def _get_chroma():
    """Legacy test hook; live Chroma access is isolated in a subprocess."""
    return None

logger = logging.getLogger(__name__)

TRIGGER_WORD       = os.getenv("AI_TRIGGER_WORD", "потсдамбот").lower()
TRIGGER_ALIASES    = tuple(dict.fromkeys((
    TRIGGER_WORD, "посдамбот", "потсдам бот",
)))
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
AI_MODEL           = os.getenv("AI_MODEL", "auto/best-fast")
FAQ_PATH           = os.getenv("FAQ_PATH", "/app/config/faq.json")
CHAT_USERNAME      = os.getenv("CHAT_USERNAME", "")

# ── Search limits ─────────────────────────────────────────────────────────
CONTEXT_MESSAGES_RECENT = 20
CHAIN_WINDOW = 2
RECENCY_CUTOFF_DAYS = 365
RECENCY_PENALTY_DAYS = 730
VACANCY_RECENT_DAYS = int(os.getenv("VACANCY_RECENT_DAYS", "90"))
# Vector results below this cosine-similarity score are noise and are
# dropped instead of polluting the LLM context (prevents "answers by vibes").
VEC_MIN_SCORE = float(os.getenv("VEC_MIN_SCORE", "0.35"))
PER_KW_ANCHOR = 12   # messages per anchor word (direct from user query)
PER_KW_BROAD  = 6    # messages per expanded keyword
MAX_CONTEXT   = 15000
SLOW_SEARCH_FALLBACK_SECONDS = int(os.getenv("SLOW_SEARCH_FALLBACK_SECONDS", "45") or 45)
KEYWORD_SEARCH_BUDGET_SECONDS = float(os.getenv("KEYWORD_SEARCH_BUDGET_SECONDS", "25") or 25)
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
# Plan A, 31.10.2026: fast model for query terms and ranking, older years always
# searched, no interim "still searching" post in the chat.
FAST_AI_MODEL = os.getenv("FAST_AI_MODEL", "gemini/gemini-3-flash-preview")
ALWAYS_SEARCH_HISTORY = os.getenv("ALWAYS_SEARCH_HISTORY", "1") == "1"
SLOW_FALLBACK_TO_CHAT = os.getenv("SLOW_FALLBACK_TO_CHAT", "0") == "1"

OPENROUTER_URL = os.getenv(
    "OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions"
)
def _vector_search(query: str, n_results: int = 50,
                   since_days: Optional[int] = None) -> List[Dict]:
    """Run ONNX outside the Telegram process and search Qdrant."""
    if os.getenv("VECTOR_BACKEND", "qdrant").lower() != "qdrant":
        return []
    try:
        payload = {
            "query": query[:2000],
            "n_results": n_results,
            "since_days": since_days,
        }
        result = subprocess.run(
            [sys.executable, "-m", "user_jobs.qdrant_vector_search_worker"],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=60,
            env=os.environ.copy(),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "vector subprocess failed").strip()
            raise RuntimeError(detail[-1000:])
        return json.loads(result.stdout)
    except Exception as e:
        logger.warning(f"Isolated vector search failed: {e}")
        return []

# ── Prompts ───────────────────────────────────────────────────────────────
SYSTEM_PROMPT_FAQ = """
Ти — бот-помічник мешканців Потсдама. Тобі надана готова довідкова інформація.
Дай відповідь на питання користувача на основі цієї інформації.
ВАЖНО: відповідай ТІЛЬКИ українською мовою, незалежно від мови запитання.
Максимум 1500 символів. Будь конкретним.
Якщо в довідці є посилання — обов'язково включи їх у відповідь.
""".strip()

SYSTEM_PROMPT_CHAT = """
Ти — бот-помічник групового чату мешканців Потсдама.
Сьогоднішня дата: {today}.
Повідомлення в чаті написані російською, українською та німецькою — використовуй всі однаково.

Правила відповіді:
- МОВА: відповідай ТІЛЬКИ українською мовою, незалежно від мови запитання.
- Пріоритет свіжим повідомленням — завжди дивись на дату.
- Не здавайся: якщо свіжого немає, але про це писали раніше — дай і старе, з роком.
- Якщо відповіді з різних років — групуй за роками, від свіжих до старих
  (напр. «2026: …», «2024–2025: …», «2022–2023: …»). Якщо одну людину/сервіс
  радили кілька разів — скажи, скільки разів і чи хвалили.
- Якщо є ДОВІДКОВА ІНФОРМАЦІЯ (FAQ) — це перевірені дані, вони мають найвищий пріоритет.
- Якщо FAQ немає або він неповний — використовуй виключно КОНТЕКСТ З ЧАТУ (повідомлення учасників).
- Не вигадуй того, чого немає в контексті.
- В контексті чату можуть бути ЧУЖІ ПИТАННЯ без відповіді (люди теж шукають майстра/лікаря/тд) —
  це НЕ факти і НЕ контакти, ігноруй такі повідомлення, використовуй лише конкретні відповіді/пропозиції.
- Якщо є кілька джерел — узагальни все в один зв'язний текст.
- Якщо інформації немає взагалі — скажи чесно одним реченням.
- Пиши повні речення, не обривай текст.
- Якщо в контексті є →https://t.me/... посилання — постав його після відповідного факту.
- ФОРМАТ: підбирай залежно від запиту:
    • Просте питання → 2-4 речення.
    • Запит на контакти/список/кроки → нумерований або маркований список.
    • Зведення/аналіз → структурований текст з підзаголовками.
- Не вигадуй і не став `@` перед іменами авторів. Публічне ім'я користувача може бути відсутнє.
- Не додавай власний рядок "Джерело" — бот сам поставить перевірене посилання на повідомлення.
- Для подій: дата, час, місце, як зареєструватися.
- Для вакансій: використовуй тільки оголошення не старші 90 днів, спочатку
  показуй найсвіжіші; дата публікації обов'язкова. Не називай вакансію
  актуальною, якщо в повідомленні немає явної пропозиції роботи.

КРИТИЧНО ВАЖЛИВО щодо пошуку майстрів/послуг/контактів:
- Коли шукають "хто робить X", "майстри", "послуги" — ШУКАЙ В КОНТЕКСТІ:
  • Повідомлення де ХТОСЬ ПРОПОНУЄ послугу (я/роблю/роблю/приймаю/є вільний/писати в ЛС)
  • Рекомендації від інших ("рекомендую @username", "зверніться до")
  • Конкретні контакти та посилання
- НЕ подавай як відповідь повідомлення де люди ПИТАЮТЬ "хто робить?", "порадьте" — це не контакти!
- Якщо в контексті є і питання, і відповідь — наводь ТІЛЬКИ відповідь/пропозицію.
- Позначка «(відповідь на питання: «...»)» означає, що це порада у відповідь на чуже
  питання: рекомендація стосується теми того питання, навіть якщо спеціальність
  у самій відповіді не названа.
- Якщо одного лікаря/майстра/праксис радять кілька різних людей — назви його першим
  і скажи, що його радили неодноразово; додай важливі деталі (мова, адреса, як записатися).

КРИТИЧНО ВАЖЛИВО — щорічні/повторювані події (свята, фестивалі, ярмарки):
- Перед відповіддю ОБОВ'ЯЗКОВО звір рік повідомлення з поточною датою ({today}).
- Якщо в контексті є деталі про подію МИНУЛИХ років (рік повідомлення < поточний рік) — це НЕ підтвердження що подія буде цього року.
- Якщо є питання людей "чи буде цього року" БЕЗ відповіді на нього — чесно скажи, що торік подія була (вкажи дату/місце), але підтвердження на поточний рік в чаті ще немає.
- НЕ стверджуй "так, подія відбудеться" лише на основі інформації за минулий рік.
""".strip()

# ── Temporal detection ────────────────────────────────────────────────────
TEMPORAL_WORDS = [
    "неделю", "недел", "тиждень", "woche",
    "сегодня", "сьогодні", "сегодні", "heute",
    "завтра", "morgen",
    "выходные", "вихідні", "wochenende",
    "ивент", "івент", "event", "veranstaltung",
    "мероприят", "афиша", "розклад", "расписание",
    "ближайш", "найближч",
    "в этом году", "цього року", "этот год", "цей рік",
    # summary/analysis queries — treat as temporal to pull recent messages
    "сводку", "сводка", "зведення", "за сутки", "за добу",
    "последние дни", "останні дні", "last week", "за тиждень",
]

_VACANCY_QUERY_RE = re.compile(
    r"(ваканс|ищу\s+работ|шукаю\s+робот|працевлашт|трудоустр|"
    r"\bjob\b|\bjobs\b|stellenangebot|stellenanzeige|arbeitsstelle)",
    re.IGNORECASE,
)
_VACANCY_MESSAGE_RE = re.compile(
    r"(ваканс|требуетс|требуются|ищем\s+(?:сотруд|работник|водител|повар|"
    r"уборщ|продав)|потрібн\w*\s+(?:праців|воді|кухар|прибира)|"
    r"шукаємо\s+(?:праців|воді|кухар|прибира)|stellenangebot|stellenanzeige|"
    r"wir\s+suchen|mitarbeiter\w*\s+gesucht)",
    re.IGNORECASE,
)
_NON_VACANCY_QUERY_RE = re.compile(
    r"(стоимост\w*\s+работ|вартир|wohnung|робот(?:а|-пылесос)|robot(?:er)?\b)",
    re.IGNORECASE,
)
_JOB_APPLICATION_ADVICE_RE = re.compile(
    r"(как\s+(?:правильно\s+)?(?:подават|откликат|состав|напис|проход)|"
    r"як\s+(?:правильно\s+)?(?:подават|відгукуват|скласт|написат|проход)|"
    r"порад\w*\s+(?:по|щодо|для)|совет\w*\s+(?:по|для)|"
    r"резюм|lebenslauf|bewerbung|anschreiben|собеседован|співбесід|"
    r"vorstellungsgespr)",
    re.IGNORECASE,
)

# ── Chat-history intent detection
# These phrases signal the user wants to search/analyse the actual chat, not get a canned FAQ answer.
_CHAT_HISTORY_PHRASES = [
    # "what did people say/write in the chat about X"
    "в чате", "из чата", "в переписке", "из переписки",
    "в чаті", "у чаті", "з чату", "у переписці",  # Ukrainian both prepositions
    "что писали", "что говорили", "что обсуждали", "что давали", "писали про",
    "що писали", "що говорили", "що обговорювали", "що давали", "писали про",
    "упоминал", "упомин", "згадувал", "згадув",
    "какие советы", "какие контакты", "какие рекомендации",
    "які поради", "які контакти", "які рекомендації",
    # imperative search / compile commands
    "найди", "знайди", "найдіть", "знайдіть",
    "собери", "зібери",
    "покажи", "покажіть",
    "составь", "склади", "підготуй", "подготовь",
    # analysis / summary requests
    "сводку", "сводка", "зведення",
    "проанализируй", "проаналізуй",
    "анализ переписк", "аналіз переписк",
    "частые вопросы", "часті питання",
    "закреплённ", "закріплен",
    # "I just arrived" → needs guide synthesised from chat
    "только приехал", "только прибыл", "только прибыла",
    "тільки приїхав", "тільки приїхала", "тільки прибув",
]


def _is_chat_history_query(query: str) -> bool:
    """True if the query is about the chat itself (history search, analysis, summaries).
    These must skip FAQ and go directly to the full keyword+Gemini pipeline.
    """
    q = query.lower()
    return any(phrase in q for phrase in _CHAT_HISTORY_PHRASES)

RU_MONTHS = ["", "января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]
UA_MONTHS = ["", "січня", "лютого", "березня", "квітня", "травня", "червня",
             "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]

# Common words to exclude from anchor search
_STOP_WORDS = {
    # Russian
    "чаті", "чате", "чату", "буде", "немає", "нема", "треба", "можна",
    "знаєш", "знаете", "знаешь", "знает", "есть", "нету", "нет",
    "хочу", "хочете", "потсдам", "potsdam", "бота", "боте", "ботe",
    "скажи", "скажіть", "розкажи", "розкажіть", "покажи", "покажіть",
    # Ukrainian common words that pollute anchor search
    "добрий", "ранок", "робить", "роблю", "робить", "хтось", "хто",
    "будь ласка", "ласка", "порадьте", "порада", "поради",
    "який", "яка", "яке", "які", "якого", "якої",
    "мій", "моя", "моє", "мої", "твій", "твоя",
    "сьогодні", "завтра", "вчора", "нині",
    "може", "можливо", "треба", "треба", "варто",
    "привіт", "дякую", "дякую", "прошу",
    # German common
    "hallo", "danke", "bitte", "guten", "morgen",
    # Generic
    "когось", "кого", "чого", "нього",
}


# ── FAQ ───────────────────────────────────────────────────────────────────

def _load_faq() -> List[Dict]:
    try:
        with open(FAQ_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        logger.warning(f"FAQ file not found: {FAQ_PATH}")
        return []
    except Exception as e:
        logger.error(f"Failed to load FAQ: {e}")
        return []


def _search_faq(query: str, faq: List[Dict]) -> Optional[str]:
    """Find matching FAQ entries. Returns all entries with score >= 2, combined.
    For broad topic queries (e.g. 'AWO', 'Tafel') multiple entries are merged
    so the user gets a comprehensive answer, not just a single fact.
    """
    if not faq:
        return None
    query_lower = query.lower()
    query_words = set(query_lower.split())
    scored: List[tuple] = []
    for entry in faq:
        keywords = [k.lower() for k in entry.get("keywords", [])]
        score = 0
        for kw in keywords:
            if len(kw) < 3:  # skip tiny keywords ("ЕС", "ТК") — cause false substring hits
                continue
            if kw in query_lower:
                score += 2
            elif any(kw in w or w in kw for w in query_words if len(w) > 4):
                score += 1
        if score >= 3:
            scored.append((score, entry))
    if not scored:
        return None
    # Sort by score descending, keep top 8 to avoid context overflow
    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:8]
    if len(top) == 1:
        return top[0][1].get("answer", "")
    # Multiple entries: combine into one context block separated by "---"
    parts = []
    for _, entry in top:
        parts.append(entry.get("answer", ""))
    return "\n---\n".join(parts)


# ── Query parsing ─────────────────────────────────────────────────────────

def _extract_query(text: str) -> Optional[str]:
    if not text:
        return None
    trigger_re = re.compile(
        r"(?<!\w)(?:" + "|".join(
            re.escape(alias) for alias in sorted(TRIGGER_ALIASES, key=len, reverse=True)
        ) + r")(?!\w)",
        re.IGNORECASE,
    )
    match = trigger_re.search(text)
    if match is None:
        return None
    prefix = text[:match.start()].rstrip()
    suffix = text[match.end():].lstrip()
    if prefix and suffix and prefix[-1:] in ",.:;!?—-" and suffix[:1] in ",.:;!?—-":
        suffix = suffix[1:].lstrip()
    query = f"{prefix} {suffix}".strip()
    query = re.sub(r"^[\s,.:;!—-]+|[\s,.:;!—-]+$", "", query)
    query = re.sub(r"\s+([,.:;!?])", r"\1", query)
    return query if query else None


def _is_temporal_query(query: str) -> bool:
    q = query.lower()
    return any(w in q for w in TEMPORAL_WORDS)


def _is_job_application_advice_query(query: str) -> bool:
    """Return True for CV/application/interview guidance, not job listings."""
    return bool(_JOB_APPLICATION_ADVICE_RE.search(query or ""))


def _is_vacancy_query(query: str) -> bool:
    """Return True only when the user requests actual current job openings."""
    text = query or ""
    return bool(
        _VACANCY_QUERY_RE.search(text)
        and not _NON_VACANCY_QUERY_RE.search(text)
        and not _is_job_application_advice_query(text)
    )


def _prioritize_vacancy_candidates(messages: List[Dict],
                                    now: Optional[datetime] = None) -> List[Dict]:
    """Keep only fresh vacancy posts and order them newest-first."""
    cutoff = (now or datetime.utcnow()) - timedelta(days=VACANCY_RECENT_DAYS)
    dedup: Dict[int, Dict] = {}
    for message in messages:
        message_id = message.get("id")
        date_obj = message.get("date_obj")
        text = message.get("text") or ""
        if message_id in dedup or date_obj is None or date_obj < cutoff:
            continue
        if not _VACANCY_MESSAGE_RE.search(text):
            continue
        dedup[message_id] = message
    return sorted(
        dedup.values(),
        key=lambda message: message.get("date_obj") or datetime.min,
        reverse=True,
    )


_SERVICE_QUERY_HINTS = [
    "мастер", "мастера", "майстер", "майстри", "услуг", "послуг",
    "предлагал", "предлагали", "предлагает", "пропонував", "пропонували", "пропонує",
    "реклам", "контакт", "специалист", "спеціаліст", "парикмах", "перукар",
    "стриж", "зачіс", "причес", "уклад", "колорист", "барбер", "friseur", "friseurin",
    "муж на час", "чоловік на годину", "бытов", "побутов", "мелкий ремонт", "дрібний ремонт",
    "сборк", "збірк", "мебел", "мебл", "установк", "встановлен", "кухн",
    "подключ", "підключ", "электроприбор", "електроприлад", "техник", "технік",
    "перевоз", "перевез", "перевіз", "посыл", "посилк", "транспорт",
    # ── медицина / здоровье ────────────────────────────────────────────
    "лікар", "лікаря", "врач", "врача", "доктор", "стоматолог", "зубн",
    "терапевт", "педіатр", "педиатр", "ортопед", "дерматолог", "гінеколог",
    "гинеколог", "окуліст", "окулист", "хірург", "хирург", "невролог",
    "кардіолог", "кардиолог", "психолог", "психотерап", "логопед", "лор ",
    "узи", "узд", "масаж", "массаж", "физиотерап", "фізіотерап", "мануал",
    "костоправ", "остеопат", "медсестр", "медбрат", "капельниц",
    "гастроэ", "гастрое", "gastroent", "колоноскоп", "гастроскоп", "фгс", "ендокринолог",
    "эндокринолог", "уролог", "алерголог", "аллерголог", "ревматолог",
    "пульмонолог", "нефролог", "онколог", "психіатр", "психиатр", "hno",
    "arzt", "ärzt", "praxis", "праксис",
    # ── красота / уход ─────────────────────────────────────────────────
    "манікюр", "маникюр", "педикюр", "брів", "бров", "вій", "ресниц",
    "косметолог", "візаж", "визаж", "макіяж", "макияж", "епіляц", "депіляц",
    "шугаринг", "тату", "нігт", "ногт", "грумер", "грумінг", "груминг",
    # ── еда / кондитер ─────────────────────────────────────────────────
    "торт", "тортик", "випічк", "випечк", "кондитер", "десерт", "бенто",
    "пряник", "капкейк", "кейтеринг", "домашн", "готую їж", "готовлю ед",
    # ── цветы / флорист ────────────────────────────────────────────────
    "флорист", "букет", "композиці", "квіткар",
    # ── уборка ─────────────────────────────────────────────────────────
    "прибирання", "уборк", "клінінг", "клининг", "reinigung", "putzen",
    "мийк вікон", "мытьё окон", "мытье окон",
    # ── няня / образование / репетитор ─────────────────────────────────
    "няня", "нянь", "репетитор", "вчитель", "учитель", "викладач",
    "навчання", "занятт", "тренер", "інструктор", "инструктор",
    # ── юрист / документы / перевод ────────────────────────────────────
    "юрист", "адвокат", "перекладач", "переводчик", "нотаріус", "нотариус",
    "übersetz", "dolmetsch", "консультаці", "steuerберат", "податков консульт",
    # ── авто ───────────────────────────────────────────────────────────
    "автомайстер", "автосервіс", "автосервис", "шиномонтаж", "автоелектрик",
    "автоэлектрик", "перегін авто", "перегон авто", "запчаст", "механік",
    # ── фото / видео ───────────────────────────────────────────────────
    "фотограф", "відеограф", "видеограф", "фотосес", "фотозйомк", "зйомк",
    "съёмк", "съемк", "оператор відео",
    # ── обобщённые формулировки поиска исполнителя ─────────────────────
    "скиньте контакт", "киньте контакт", "поділіться контакт", "поделитесь контакт",
    "хто робить", "кто делает", "хто надає", "хто може зробити",
]

_CARRIER_TOPIC_RE = re.compile(
    r"(перевоз|перевез|перевіз|посыл|посилк|пасажир|пассажир|нова\s+пошт|"
    r"новая\s+почт|транспорт|вантаж|грузоперев)",
    re.IGNORECASE,
)


def _is_carrier_query(query: str) -> bool:
    text = query or ""
    return bool(
        _CARRIER_TOPIC_RE.search(text)
        or re.search(
            r"(виїхати|виїзд|уехать|выехать|їхати|ехать).*"
            r"(україн|украин|німеч|герман)",
            text,
            re.IGNORECASE,
        )
    )


_PROVIDER_NAME_ALIASES = {
    "дмитрий": ("дмитр", "dmitry", "dmitrii", "dmytro", "dmytr"),
    "дмитро": ("дмитр", "dmitry", "dmitrii", "dmytro", "dmytr"),
    "дима": ("дима", "dima", "dmytro", "dmytr"),
}

_PROVIDER_TERM_NOISE = {
    "муж", "час", "нужен", "нужна", "нужны", "ищу", "ищем", "найди",
    "подскажите", "посоветуйте", "кто", "хто", "шукаю", "потрібен",
    "потрібна", "майстер", "мастер", "специалист", "спеціаліст",
    "электрик", "електрик", "сантехник", "сантехнік", "ремонт", "мебели",
    "мебель", "меблів", "услуги", "послуги", "бытовой", "побутовий",
}

_SEEKER_PATTERNS = [
    r"\bищу\b", r"\bшукаю\b", r"\bищем\b", r"\bшукаємо\b",
    r"\bнужн\w*\b", r"\bпотрібн\w*\b", r"\bцікавить\b", r"\bинтересует\b",
    r"\bкто\b.*\b(делает|робить|стрижет|стриж|знает|знає|ищет|ищу|шукає)",
    r"\bхто\w*\b.*\b(робить|стриже|знає|може|шукає|шукаю)",
    r"порекомендуйте", r"порадьте", r"посоветуйте", r"підкажіть", r"подскажите",
    r"может кто", r"можливо хтось", r"kennt jemand", r"suche", r"gesucht",
]

_PROVIDER_PATTERNS = [
    r"\bроблю\b", r"\bделаю\b", r"\bнадаю\b", r"\bпредлагаю\b", r"\bпропоную\b",
    r"\bдопоможу\b", r"\bпомогу\b", r"\bвиконую\b", r"\bвыполняю\b",
    r"\bпрацюю\b", r"\bработаю\b", r"\bзапрошую\b", r"\bприглашаю\b",
    r"\bстригу\b", r"\bподстригу\b", r"\bпостригу\b", r"\bстригти\b",
    r"хто\w*\s+шука\w+\s+(барбер|перукар|парикмах|майстр)",
    r"\bзапис\b", r"\bзаписываю\b", r"\bприймаю\b", r"\bпринимаю\b",
    r"\bвільн[а-яіїє]*\b.*\b(час|місц)", r"\bсвободн[а-я]*\b.*\b(окн|мест|врем)",
    r"\bпишіть\b.*\b(лс|особист|direct)", r"\bпишите\b.*\b(лс|личк|direct)",
    r"friseur", r"friseurin", r"biete", r"mache", r"schneide",
]

_RECOMMEND_PATTERNS = [
    r"рекоменд", r"раджу", r"советую", r"зверніться", r"обратитесь",
    r"можу порадити", r"могу посоветовать", r"хороший мастер", r"гарний майстер",
    r"хорош[а-я]+\s+(стоматолог|врач|доктор|мастер|майстер|friseur|специалист|перукар|лікар|dentist)",
    r"гарн[а-я]+\s+(стоматолог|врач|лікар|майстер|перукар)",
    r"можна\s+(до|к)\s+(врач|доктор|лікар|стоматолог|zahnarzt|praxis)",
    r"є\s+(праксис|praxis|хорош)",
    r"есть\s+(праксис|praxis|хорош)",
    r"можете\s+(звернутись|обратиться|пойти|записатись)",
    r"записуйтесь|записывайтесь|запишіться|запишитесь",
    r"напишіть\s+(йому|їй|в|у)",
    r"контакт\w*\s+(стоматолог|врач|лікар|майстер|перукар)",
]

_HAIR_TOPIC_RE = re.compile(
    r"(стриж|зачіс|зачес|причес|уклад|волос|перукар|парикмах|friseur|friseurin|barber|барбер|колорист|фарбув|окрашив|мелирован)",
    re.IGNORECASE,
)

_HANDYMAN_TOPIC_RE = re.compile(
    r"(муж\s+на\s+час|чоловік\s+на\s+годину|майстр|мастер|ремонт|сантех|"
    r"електрик|электрик|мебл|кухн|побутов|бытов|технік|техник)",
    re.IGNORECASE,
)

# Additional service families. Each entry pairs a query detector with the
# topic a candidate offer must also match, so e.g. a dentist search does not
# surface a groomer or a carrier just because they carry a strong provider
# signal. Order matters: the first family whose query pattern matches wins.
_MEDICAL_TOPIC_RE = re.compile(
    r"(лікар|лікув|врач|доктор|стоматолог|зубн|zahnarzt|терапевт|педіатр|"
    r"педиатр|ортопед|дерматолог|гінеколог|гинеколог|окуліст|окулист|хірург|"
    r"хирург|невролог|кардіолог|кардиолог|психолог|психотерап|логопед|"
    r"масаж|массаж|физиотерап|фізіотерап|мануал|костоправ|остеопат|"
    r"praxis|праксис|клінік|клиник|медсестр|медбрат|arzt|ärzt|гастро(?!ном|паб)|gastro(?!nom)|"
    r"колоноскоп|гастроскоп|фгс|[еэ]ндокринолог|уролог|ал+ерголог|ревматолог|"
    r"пульмонолог|нефролог|онколог|психіатр|психиатр|\bлор\b|\bhno\b)",
    re.IGNORECASE,
)
_BEAUTY_TOPIC_RE = re.compile(
    r"(манікюр|маникюр|педикюр|брів|бров|вій|ресниц|косметолог|візаж|визаж|"
    r"макіяж|макияж|епіляц|депіляц|шугаринг|тату|нігт|ногт|грумер|грумінг|груминг|"
    r"перукар|парикмах|стриж|friseur|барбер|barber|колорист)",
    re.IGNORECASE,
)
_FOOD_TOPIC_RE = re.compile(
    r"(торт|тортик|випічк|випечк|кондитер|десерт|бенто|пряник|капкейк|"
    r"кейтеринг|печу|пеку|випікаю|готую\s+їж|домашн\w*\s+(їж|еда|обід|обед))",
    re.IGNORECASE,
)
_FLORIST_QUERY_RE = re.compile(
    r"(флорист|букет|квіткар|квітков|цветочн|композиці\w*\s+(?:з\s+)?квіт|"
    r"композици\w*\s+(?:из\s+)?цвет)",
    re.IGNORECASE,
)
_FLORIST_OFFER_RE = re.compile(
    r"(флорист|квіткар|квітков\w*\s+магазин|цветочн\w*\s+магазин|"
    r"(?:збираю|складаю|роблю|делаю|собираю|оформляю)\w*\s+(?:весільн\w*\s+)?букет|"
    r"(?:букет|композиці\w*\s+(?:з\s+)?квіт|композици\w*\s+(?:из\s+)?цвет)\w*\s+на\s+(?:замовлення|заказ))",
    re.IGNORECASE,
)
_CLEANING_TOPIC_RE = re.compile(
    r"(прибирання|прибираю|уборк|убираю|клінінг|клининг|reinigung|putzen|мийк|мыть)",
    re.IGNORECASE,
)
_TUTOR_TOPIC_RE = re.compile(
    r"(няня|нянь|репетитор|вчител|учител|викладач|навчання|занятт|тренер|інструктор|инструктор)",
    re.IGNORECASE,
)
_LEGAL_TOPIC_RE = re.compile(
    r"(юрист|адвокат|перекладач|переводчик|нотаріус|нотариус|übersetz|"
    r"dolmetsch|консультаці|steuerber|податков)",
    re.IGNORECASE,
)
_AUTO_TOPIC_RE = re.compile(
    r"(автомайстер|автосервіс|автосервис|шиномонтаж|автоелектрик|автоэлектрик|"
    r"перегін\s+авто|перегон\s+авто|запчаст|механік|ремонт\s+авто)",
    re.IGNORECASE,
)
_PHOTO_TOPIC_RE = re.compile(
    r"(фотограф|відеограф|видеограф|фотосес|фотозйомк|зйомк|съёмк|съемк)",
    re.IGNORECASE,
)

# Specific subtopics must run before broad service families. Otherwise a
# dentist query would admit any medical offer (massage, psychologist, etc.).
def _topic_re(pattern: str):
    return re.compile(pattern, re.IGNORECASE)

_SPECIFIC_TOPIC_FAMILIES = [
    # Medical specialties
    (_topic_re(r"(стоматолог|зубн|zahnarzt|dentist)"),
     _topic_re(r"(стоматолог|зубн|zahnarzt|dentist|zahnärzt|zahnmedizin)")),
    (_topic_re(r"(мануал|костоправ|остеопат|масаж|массаж|физиотерап|фізіотерап)"),
     _topic_re(r"(мануал|костоправ|остеопат|масаж|массаж|физиотерап|фізіотерап|physiotherap)")),
    (_topic_re(r"(психолог|психотерап)"), _topic_re(r"(психолог|психотерап|psycholog|psychotherap)")),
    (_topic_re(r"(логопед|дефектолог)"), _topic_re(r"(логопед|дефектолог|logopäd)")),
    (_topic_re(r"(педіатр|педиатр|дитяч\w*\s+лікар|детск\w*\s+врач)"),
     _topic_re(r"(педіатр|педиатр|kinderarzt|дитяч\w*\s+лікар|детск\w*\s+врач)")),
    (_topic_re(r"(ортопед)"), _topic_re(r"(ортопед|orthopäd)")),
    (_topic_re(r"(дерматолог|шкірн\w*\s+лікар|кожн\w*\s+врач)"),
     _topic_re(r"(дерматолог|hautarzt|шкірн\w*\s+лікар|кожн\w*\s+врач)")),
    (_topic_re(r"(гінеколог|гинеколог)"), _topic_re(r"(гінеколог|гинеколог|gynäkolog|frauenarzt)")),
    (_topic_re(r"(окуліст|окулист|офтальмолог)"), _topic_re(r"(окуліст|окулист|офтальмолог|augenarzt)")),
    (_topic_re(r"(хірург|хирург)"), _topic_re(r"(хірург|хирург|chirurg)")),
    (_topic_re(r"(невролог)"), _topic_re(r"(невролог|neurolog)")),
    (_topic_re(r"(кардіолог|кардиолог)"), _topic_re(r"(кардіолог|кардиолог|kardiolog)")),
    (_topic_re(r"(гастро(?!ном|паб)|gastro(?!nom)|колоноскоп|гастроскоп|\bфгс|\bфгдс|[еэ]ндоскоп)"),
     _topic_re(r"(гастро(?!ном|паб)|gastro(?!nom)|колоноскоп|koloskop|гастроскоп|\bфгс|\bфгдс|[еэ]ндоскоп|endoskop)")),
    (_topic_re(r"([еэ]ндокринолог|endokrinolog)"), _topic_re(r"([еэ]ндокринолог|endokrinolog)")),
    (_topic_re(r"(уролог|urolog)"), _topic_re(r"(уролог|urolog)")),
    (_topic_re(r"(\bлор\b|\bhno\b|отоларинголог)"), _topic_re(r"(\bлор\b|\bhno\b|отоларинголог)")),
    (_topic_re(r"(ал+ерголог|allergolog)"), _topic_re(r"(ал+ерголог|allergolog)")),
    (_topic_re(r"(ревматолог|rheumatolog)"), _topic_re(r"(ревматолог|rheumatolog)")),
    (_topic_re(r"(психіатр|психиатр|psychiat)"), _topic_re(r"(психіатр|психиатр|psychiat)")),
    # Beauty specialties
    (_topic_re(r"(манікюр|маникюр|педикюр|нігт|ногт)"),
     _topic_re(r"(манікюр|маникюр|педикюр|нігт|ногт|nail)")),
    (_topic_re(r"(ресниц|вій|бров|брів)"), _topic_re(r"(ресниц|вій|бров|брів|lash|brow)")),
    (_topic_re(r"(грумер|грумінг|груминг)"), _topic_re(r"(грумер|грумінг|груминг|groom)")),
    # Legal/document specialties
    (_topic_re(r"(перекладач|переводчик|übersetz|dolmetsch)"),
     _topic_re(r"(перекладач|переводчик|übersetz|dolmetsch)")),
    (_topic_re(r"(нотаріус|нотариус)"), _topic_re(r"(нотаріус|нотариус|notar)")),
    # Education/care specialties
    (_topic_re(r"(няня|нянь)"), _topic_re(r"(няня|нянь|babysit|kinderbetreuung)")),
    (_topic_re(r"(репетитор|вчител|учител|викладач)"),
     _topic_re(r"(репетитор|вчител|учител|викладач|nachhilfe|unterricht)")),
]

# Ordered broad families: (query-side detector, offer-side topic).
_TOPIC_FAMILIES = [
    (_FLORIST_QUERY_RE, _FLORIST_OFFER_RE),
    (_FOOD_TOPIC_RE, _FOOD_TOPIC_RE),
    (_BEAUTY_TOPIC_RE, _BEAUTY_TOPIC_RE),
    (_MEDICAL_TOPIC_RE, _MEDICAL_TOPIC_RE),
    (_AUTO_TOPIC_RE, _AUTO_TOPIC_RE),
    (_PHOTO_TOPIC_RE, _PHOTO_TOPIC_RE),
    (_TUTOR_TOPIC_RE, _TUTOR_TOPIC_RE),
    (_LEGAL_TOPIC_RE, _LEGAL_TOPIC_RE),
    (_CLEANING_TOPIC_RE, _CLEANING_TOPIC_RE),
]

_PROVIDER_OFFER_PATTERN = (
    r"(?i)(?:\b(?:допоможу|помогу|пропоную|предлагаю|надаю|роблю|делаю|"
    r"виконую|выполняю|ремонтирую|збираю|собираю|підключаю|подключаю)\b|"
    r"\b(?:пишіть|пишите)\b.*\b(?:лс|особист|личн|direct)\b)"
)


_PROVIDER_OFFER_STEMS = (
    "допоможу", "помогу", "пропоную", "предлагаю", "надаю", "роблю", "делаю",
    "виконую", "выполняю", "ремонтирую", "збираю", "собираю", "підключаю",
    "подключаю", "пишіть", "пишите",
)
_CARRIER_OFFER_STEMS = (
    "перевоз", "перевез", "перевіз", "посыл", "посилк", "пасажир", "пассажир",
    "нова пошт", "новая почт", "транспорт", "вантаж", "грузоперев",
)


def _is_hair_query(query: str) -> bool:
    return bool(_HAIR_TOPIC_RE.search(query))


_HAIR_SERVICE_KEYWORDS = [
    "барбер", "barber", "перукар", "парикмахер", "friseur", "friseurin",
    "стрижка", "стрижки", "стригу", "підстригаю", "подстригу", "постригу",
    "роблю стрижки", "делаю стрижки", "чоловічі стрижки", "мужские стрижки",
    "дитячі стрижки", "детские стрижки", "стрижка бороди", "борода",
    "зачіска", "зачіски", "укладка", "укладки", "фарбування волосся",
    "окрашивание волос", "колорист", "колорування", "мелірування", "мелирование",
]


def _matches_query_topic(query: str, msg: Dict) -> bool:
    """Keep provider offers inside the service family requested by the user."""
    # A reply such as "Praxis Mailahn, говорит на английском" never names the
    # specialty; the question it answers does.
    text = f"{msg.get('question') or ''}\n{msg.get('text') or ''}"
    if _is_carrier_query(query):
        return bool(_CARRIER_TOPIC_RE.search(text))
    if _is_hair_query(query):
        return bool(_HAIR_TOPIC_RE.search(text))
    if _HANDYMAN_TOPIC_RE.search(query or ""):
        return bool(_HANDYMAN_TOPIC_RE.search(text))
    # Specific specialties first (dentist, physiotherapist, notary, etc.).
    for query_re, offer_re in _SPECIFIC_TOPIC_FAMILIES:
        if query_re.search(query or ""):
            return bool(offer_re.search(text))
    # Then broad service families (medical, beauty, food, florist, …).
    for query_re, offer_re in _TOPIC_FAMILIES:
        if query_re.search(query or ""):
            return bool(offer_re.search(text))
    return True


def _is_service_provider_query(query: str) -> bool:
    """User asks for people who provide/advertised a service, not people who search for it."""
    q = query.lower()
    return _is_carrier_query(query) or any(h in q for h in _SERVICE_QUERY_HINTS)


def _provider_author_terms(query: str) -> List[str]:
    """Return an explicit username or person name, never an arbitrary query word."""
    words = re.findall(r"@?[\w.-]{3,}", query or "", flags=re.UNICODE)
    usernames = [word.lstrip("@").strip(".-").lower() for word in words if word.startswith("@")]
    if usernames:
        return list(dict.fromkeys(usernames))

    # Known aliases are safe even when the user types the name in lowercase.
    for word in reversed(words):
        clean = word.strip(".-").lower()
        aliases = _PROVIDER_NAME_ALIASES.get(clean)
        if aliases:
            return list(dict.fromkeys(aliases))

    # Arbitrary names are accepted only when explicitly capitalized. This avoids
    # treating conjunctions and grammatical words such as "или" or "годину" as
    # provider names while still supporting "электрик Сергей".
    for word in reversed(words):
        clean = word.strip(".-")
        lowered = clean.lower()
        if (
            clean[:1].isupper()
            and lowered not in _STOP_WORDS
            and lowered not in _PROVIDER_TERM_NOISE
        ):
            return [lowered]
    return []


def _provider_signal_score(msg: Dict) -> int:
    """Deterministic score: offers/recommendations/contacts beat seeker questions."""
    text = (msg.get("text") or "").lower()
    score = 0
    if any(re.search(p, text) for p in _PROVIDER_PATTERNS):
        score += 4
    if any(re.search(p, text) for p in _RECOMMEND_PATTERNS):
        score += 3
    if re.search(r"(@\w{3,}|https?://|t\.me/|instagram|insta|whatsapp|wa\.me|телеграм|telegram)", text):
        score += 2
    if re.search(r"(доктор|dr\.|praxis|pra\.|zahnarzt|стоматолог|стоматология|лікар|клініка|клиника|med\.)", text):
        score += 1
    if re.search(r"[\d\s\-\(\)\+]{6,}", text) and re.search(r"(тел|фон|call|anruf|дзвон)", text):
        score += 1
    if re.search(r"(стриж|зачіс|причес|уклад|перукар|парикмах|friseur|barber|барбер|колорист)", text):
        score += 1
    if any(re.search(p, text) for p in _SEEKER_PATTERNS):
        score -= 5
    return score


def _phone_count(text: str) -> int:
    """Count plausible international phone numbers, including compact replies."""
    return len(re.findall(
        r"(?:\+\d[\d\s()\-]{8,}\d|(?<![\d-])\d{10,13}(?!\d))",
        text or "",
    ))


def _carrier_signal_score(msg: Dict) -> int:
    text = msg.get("text") or ""
    score = _provider_signal_score(msg)
    if _CARRIER_TOPIC_RE.search(text):
        score += 4
    score += min(_phone_count(text), 3) * 3
    if re.search(r"(україн|украин|німеч|герман|берлін|берлин|потсдам|чернів|львів)", text, re.IGNORECASE):
        score += 1
    return score


def _prioritize_provider_candidates(messages: List[Dict], query: str) -> List[Dict]:
    """Prefer concrete provider contacts; carrier questions without answers are noise."""
    dedup: Dict[int, Dict] = {}
    for message in messages:
        dedup.setdefault(message.get("id"), message)

    if _is_carrier_query(query):
        ranked = []
        for message in dedup.values():
            text = message.get("text") or ""
            if _BOT_ADDRESS_RE.search(text):
                continue
            score = _carrier_signal_score(message)
            if not _CARRIER_TOPIC_RE.search(text) and _phone_count(text) < 2:
                continue
            if _phone_count(text) == 0 and _provider_signal_score(message) <= 1:
                continue
            ranked.append((score, message.get("date", ""), message))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return _group_provider_history([item[2] for item in ranked])

    # Keep offers inside the requested service family (a dentist search must not
    # surface a groomer). Fall back to the unfiltered list if the topic filter
    # would leave us with nothing to answer from. Within a topic, concrete
    # offers/recommendations beat newer seeker questions deterministically.
    all_messages = list(dedup.values())
    on_topic = [m for m in all_messages if _matches_query_topic(query, m)]
    pool = on_topic or all_messages
    scored = sorted(
        pool,
        key=lambda message: (
            _provider_signal_score(message),
            _phone_count(message.get("text") or ""),
            message.get("date", ""),
        ),
        reverse=True,
    )
    return _group_provider_history(scored)


def _is_vector_ready() -> bool:
    """Qdrant readiness is independent from the retired Chroma test hook."""
    return os.getenv("VECTOR_BACKEND", "shadow").lower() == "qdrant"


def _filter_provider_candidates(messages: List[Dict], query: str = "") -> List[Dict]:
    """For service-provider queries, drop pure seeker messages and sort likely providers first."""
    dedup: Dict[int, Dict] = {}
    for m in messages:
        dedup.setdefault(m.get("id"), m)
    provider_like = []
    for m in dedup.values():
        text = (m.get("text") or "").lower().strip()
        if _BOT_ADDRESS_RE.search(text):
            continue
        if "barberini" in text or "museum-barberini" in text:
            continue
        if re.search(r"(монтаж|напольн|покрыт|спортивн.*пол|работник|працівник|ваканс|командировк|трудоустр)", text):
            continue
        if _matches_query_topic(query, m) and _provider_signal_score(m) > 1:
            provider_like.append(m)
    provider_like.sort(key=lambda m: (_provider_signal_score(m), m.get("date", "")), reverse=True)
    return provider_like


def _group_provider_history(messages: List[Dict]) -> List[Dict]:
    """Keep several confirmations per provider instead of isolated posts."""
    groups: Dict[str, List[Dict]] = {}
    order: List[str] = []
    for message in messages:
        key = (message.get("user") or f"message:{message.get('id')}").lower()
        if key not in groups:
            groups[key] = []
            order.append(key)
        if len(groups[key]) < 4:
            groups[key].append(message)
    return [message for key in order for message in groups[key]]


def _search_provider_offers(session, chat_ids: List[int], query: str,
                            scan_limit: int = 5000,
                            result_limit: int = 40) -> List[Dict]:
    """Find direct all-history service offers and keep the newest per author."""
    if not chat_ids:
        return []
    offer_pattern = _PROVIDER_OFFER_PATTERN
    stems = _PROVIDER_OFFER_STEMS
    if _is_carrier_query(query):
        offer_pattern = (
            r"(?i)(?:перевоз|перевез|перевіз|посыл|посилк|пасажир|пассажир|"
            r"нова\s+пошт|новая\s+почт|транспорт|вантаж|грузоперев)"
        )
        stems = _CARRIER_OFFER_STEMS
    # LIKE on the pattern's stems narrows the rows in SQL; the exact pattern
    # is applied here (see _exclude_bot_address for why not REGEXP).
    rows = (
        _exclude_bot_address(
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat.in_(chat_ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
            .filter(or_(*[_TL.like(f"%{stem}%") for stem in stems]))
        )
        .order_by(Message.date.desc())
        .limit(scan_limit * 2)
        .all()
    )
    offer_re = re.compile(offer_pattern)
    rows = [
        (msg, user) for msg, user in rows if offer_re.search(msg.text_lower or "")
    ][:scan_limit]
    row_dicts = _rows_to_dicts(rows)
    if _is_carrier_query(query):
        candidates = _prioritize_provider_candidates(row_dicts, query)
    else:
        candidates = _filter_provider_candidates(row_dicts, query)
    newest_by_author: Dict[str, Dict] = {}
    for message in candidates:
        key = (message.get("user") or f"message:{message.get('id')}").lower()
        newest_by_author.setdefault(key, message)
    return list(newest_by_author.values())[:result_limit]


# Answers sit below the question: explicit replies (stored since July 2026)
# or, in older history, the next few messages of the same thread.
ANSWER_WINDOW_ROWS = 30
ANSWER_WINDOW_HOURS = 24
# Real answers are short; long neighbours are digests and ads.
ANSWER_WINDOW_MAX_CHARS = 600

_QUESTION_RE = re.compile(
    r"(\?|\bищу\b|\bищем\b|\bшукаю\b|\bшукаємо\b|\bнужн|\bпотрібн|подска|підказ|"
    r"підкаж|порад|посовет|порекоменд|кто\s+(?:знает|может)|хто\s+(?:знає|може)|"
    r"kennt\s+jemand|\bsuche\b)",
    re.IGNORECASE,
)

# A neighbouring message counts as an answer only if it reads like advice or
# experience, not like an unrelated ad that happened to land in the window.
_ANSWER_HINT_RE = re.compile(
    r"(доктор|dr\.|praxis|праксис|лікар|врач|клінік|клиник|klinik|arzt|ärzt|"
    r"рекоменд|советую|раджу|порадж|ходил|ходила|ходим|ходили|ходжу|хожу|"
    r"записал|записув|записыв|запиш|звернітьс|обратитесь|"
    r"у\s+нас\s+(?:був|була|был)|нам\s+(?:допом|помог))",
    re.IGNORECASE,
)

_OTHER_SERVICE_RES = (
    _CARRIER_TOPIC_RE, _HAIR_TOPIC_RE, _FOOD_TOPIC_RE, _AUTO_TOPIC_RE,
    _PHOTO_TOPIC_RE, _CLEANING_TOPIC_RE, _TUTOR_TOPIC_RE,
)


def _is_foreign_service_post(query: str, text: str) -> bool:
    """A carrier or bakery ad posted under a doctor question is not an answer."""
    return any(
        topic_re.search(text) and not topic_re.search(query or "")
        for topic_re in _OTHER_SERVICE_RES
    ) and not _matches_query_topic(query, {"text": text})


def _search_answers_to_questions(session, chat_ids: List[int], query: str,
                                 terms: List[str], question_limit: int = 60,
                                 per_term: int = 80,
                                 deadline: Optional[float] = None) -> List[Dict]:
    """Collect what people answered under earlier questions on the same topic.

    Recommendations like "Praxis Mailahn, говорит по-английски" rarely repeat
    the specialty the asker named, so text search alone never finds them.
    Each returned answer carries the question text under "question".
    """
    terms = [t for t in dict.fromkeys(terms) if t and len(t) >= 3][:12]
    if not chat_ids or not terms:
        return []

    base_q = _exclude_bot_address(
        session.query(Message)
        .filter(Message.from_chat.in_(chat_ids))
        .filter(Message.text.isnot(None))
        .filter(Message.text != "")
    )
    questions: Dict[int, Message] = {}
    for term in terms:
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("Answer search time budget exhausted at term %r", term)
            break
        rows = (
            base_q.filter(_TL.like(_like_pattern(term)))
            .order_by(Message.date.desc())
            .limit(per_term)
            .all()
        )
        for row in rows:
            text = row.text or ""
            if (
                row._id not in questions
                and _QUESTION_RE.search(text)
                and _matches_query_topic(query, {"text": text})
            ):
                questions[row._id] = row
    ordered = sorted(questions.values(), key=lambda m: m.date, reverse=True)[:question_limit]
    if not ordered:
        return []

    explicit: Dict[tuple, List] = {}
    ids_by_chat: Dict[int, set] = {}
    for question in ordered:
        ids_by_chat.setdefault(question.from_chat, set()).add(question.id)
    for chat_id, ids in ids_by_chat.items():
        rows = (
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat == chat_id)
            .filter(Message.reply_to_msg_id.in_(ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
            .all()
        )
        for msg, user in rows:
            explicit.setdefault((chat_id, msg.reply_to_msg_id), []).append((msg, user))

    results: List[Dict] = []
    seen: set = set()
    for question in ordered:
        replies = explicit.get((question.from_chat, question.id), [])
        reply_ids = {msg._id for msg, _ in replies}
        window = (
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat == question.from_chat)
            .filter(Message._id > question._id)
            .filter(Message._id <= question._id + ANSWER_WINDOW_ROWS)
            .filter(Message.date <= question.date + timedelta(hours=ANSWER_WINDOW_HOURS))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
            .order_by(Message._id)
            .all()
        )
        for msg, user in replies + window:
            if msg._id in seen or msg.from_id == question.from_id:
                continue
            is_reply = msg._id in reply_ids
            # In a forum chat the window mixes topics; a message replying to
            # something else is part of another conversation.
            if not is_reply and msg.reply_to_msg_id not in (None, question.reply_to_msg_id):
                continue
            answer = _rows_to_dicts([(msg, user)])[0]
            text = answer["text"]
            if _BOT_ADDRESS_RE.search(text) or _is_foreign_service_post(query, text):
                continue
            score = _provider_signal_score(answer)
            if is_reply:
                if score < 1 and not (score == 0 and len(text) >= 25):
                    continue
            elif (
                score < 1
                or len(text) > ANSWER_WINDOW_MAX_CHARS
                or not _ANSWER_HINT_RE.search(text)
            ):
                continue
            answer["question"] = re.sub(r"\s+", " ", question.text or "").strip()[:300]
            seen.add(msg._id)
            results.append(answer)
    logger.info(
        "Answers under %d topic questions: %d messages", len(ordered), len(results),
    )
    return results


def _get_anchor_words(query: str) -> List[str]:
    """Words from the original query worth anchoring DB search on."""
    return [
        w.lower().strip("?!.,;:") for w in query.split()
        if len(w.strip("?!.,;:")) > 4
        and w.lower().strip("?!.,;:") not in _STOP_WORDS
    ]


def _get_upcoming_date_patterns(days_ahead: int = 14) -> List[str]:
    """Date string patterns for today + N days to search in message text."""
    today = datetime.utcnow()
    patterns = []
    for delta in range(0, days_ahead + 1):
        d = today + timedelta(days=delta)
        day, month = d.day, d.month
        patterns.append(f"{day:02d}.{month:02d}")
        patterns.append(f"{day}.{month:02d}")
        if 1 <= month <= 12:
            patterns.append(f"{day} {RU_MONTHS[month]}")
            patterns.append(f"{day} {UA_MONTHS[month]}")
    seen = set()
    result = []
    for p in patterns:
        if p not in seen:
            seen.add(p)
            result.append(p)
    return result


# ── DB search ─────────────────────────────────────────────────────────────

# Messages addressed to the bot itself (questions, not community answers) must
# never end up in the answer context — they pollute it with unanswered queries.
_BOT_ADDRESS_PATTERN = (
    r"(?<!\w)(?:" + "|".join(
        re.escape(alias) for alias in sorted(TRIGGER_ALIASES, key=len, reverse=True)
    ) + r")(?!\w)"
)
_BOT_ADDRESS_RE = re.compile(_BOT_ADDRESS_PATTERN, re.IGNORECASE)


# Cyrillic-safe lowercase text expression (SQLite lower() is ASCII-only,
# so Message.text.ilike() silently misses capitalized Cyrillic words).
_TL = func.coalesce(Message.text_lower, "")


# SQL filters here must stay native (LIKE), never REGEXP. SQLite runs REGEXP
# through a Python callback that needs the GIL while it holds the connection
# mutex; the bot shares one connection (StaticPool) between threads, so any
# thread touching the DB while holding the GIL deadlocked the whole process
# (watchdog restarts on 2026-08-18 and 2026-10-04). Exact regexes run in
# Python on the fetched rows instead.
def _exclude_bot_address(q):
    for alias in TRIGGER_ALIASES:
        q = q.filter(~_TL.like(f"%{alias}%"))
    return q


# Ukrainian and Russian spell the same word with different vowels
# ("гастроентеролог" / "гастроэнтеролог" / "гастроэнтэролог"), so those
# vowels become single-character LIKE wildcards inside longer words.
_VOWEL_VARIANTS_RE = re.compile(r"[еэєёиіыї]")


def _like_pattern(word: str) -> str:
    word = re.sub(r"[%_\\]", "", word.lower())
    if len(word) >= 6:
        word = _VOWEL_VARIANTS_RE.sub("_", word)
    return f"%{word}%"


def _search_keyword_ids(session, chat_ids: List[int],
                        keywords: List[str],
                        anchor_words: Optional[List[str]] = None,
                        since: Optional[datetime] = None,
                        before: Optional[datetime] = None,
                        deadline: Optional[float] = None) -> List[int]:
    """Search message text with separate per-keyword quotas and date bounds."""
    if not chat_ids:
        return []

    seen: set = set()
    result: List[int] = []
    base_q = _exclude_bot_address(
        session.query(Message._id)
        .filter(Message.from_chat.in_(chat_ids))
        .filter(Message.text.isnot(None))
        .filter(Message.text != "")
    )
    if since is not None:
        base_q = base_q.filter(Message.date >= since)
    if before is not None:
        base_q = base_q.filter(Message.date < before)

    def _collect(words: List[str], per_kw: int) -> None:
        for word in words:
            if deadline is not None and time.monotonic() >= deadline:
                logger.warning("Keyword search time budget exhausted; returning %d ids", len(result))
                return
            if not word:
                continue
            rows = (
                base_q.filter(_TL.like(_like_pattern(word)))
                .order_by(Message.date.desc())
                .limit(per_kw)
                .all()
            )
            for (pk,) in rows:
                if pk not in seen:
                    seen.add(pk)
                    result.append(pk)

    _collect(anchor_words or [], PER_KW_ANCHOR)
    _collect(keywords or [], PER_KW_BROAD)
    return result


def _get_message_ids_by_keywords(session, chat_ids: List[int],
                                  keywords: List[str],
                                  anchor_words: Optional[List[str]] = None) -> List[int]:
    """Backward-compatible all-history keyword search."""
    return _search_keyword_ids(session, chat_ids, keywords, anchor_words)


def _search_provider_authors(session, chat_ids: List[int],
                             terms: List[str], limit: int = 40):
    """Find all-history messages by matching provider fullname or username."""
    if not chat_ids or not terms:
        return []
    normalized_terms = [
        term.lower().lstrip("@").strip()
        for term in terms
        if term.lower().lstrip("@").strip()
    ]
    if not normalized_terms:
        return []

    matching_user_ids = []
    for user in session.query(User).all():
        fullname = (user.fullname or "").lower()
        username = (user.username or "").lower()
        if any(term in fullname or term in username for term in normalized_terms):
            matching_user_ids.append(user.id)
    if not matching_user_ids:
        return []

    return (
        _exclude_bot_address(
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat.in_(chat_ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
            .filter(Message.from_id.in_(matching_user_ids))
        )
        .order_by(Message.date.desc())
        .limit(limit)
        .all()
    )


def _fetch_chain(session, center_ids: List[int], window: int = CHAIN_WINDOW) -> List[Dict]:
    """Fetch surrounding messages as conversation chains."""
    if not center_ids:
        return []
    all_pks = set()
    for pk in center_ids:
        for offset in range(-window, window + 1):
            all_pks.add(pk + offset)
    rows = (
        _exclude_bot_address(
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message._id.in_(all_pks))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
        )
        .order_by(Message.date.desc())
        .all()
    )
    return _rows_to_dicts(rows)

def _search_recently_posted(session, chat_ids: List[int],
                             days: int = 7, limit: int = 60) -> List[Dict]:
    """Messages posted in the last N days (for event queries)."""
    if not chat_ids:
        return []
    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = (
        _exclude_bot_address(
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat.in_(chat_ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
        )
        .filter(Message.date >= cutoff)
        .order_by(Message.date.desc())
        .limit(limit)
        .all()
    )
    return _rows_to_dicts(rows)


def _search_recent(session, chat_ids: List[int],
                   limit: int = CONTEXT_MESSAGES_RECENT) -> List[Dict]:
    """Most recent messages for general context."""
    if not chat_ids:
        return []
    cutoff = datetime.utcnow() - timedelta(days=RECENCY_CUTOFF_DAYS)
    rows = (
        _exclude_bot_address(
            session.query(Message, User)
            .outerjoin(User, Message.from_id == User.id)
            .filter(Message.from_chat.in_(chat_ids))
            .filter(Message.text.isnot(None))
            .filter(Message.text != "")
        )
        .filter(Message.date >= cutoff)
        .order_by(Message.date.desc())
        .limit(limit)
        .all()
    )
    return _rows_to_dicts(rows)


def _search_keywords_with_fallback(session, chat_ids: List[int],
                                    keywords: List[str],
                                    anchor_words: Optional[List[str]] = None,
                                    provider_query: bool = False,
                                    full_history: bool = False) -> List[Dict]:
    """Search recent text, preserving an independent all-history provider quota."""
    if full_history:
        ids = _search_keyword_ids(session, chat_ids, keywords, anchor_words)
        logger.info(f"Keyword search (all time, requested): {len(ids)} ids")
        return _fetch_chain(session, ids)

    recent_days = int(os.getenv("SEARCH_RECENT_DAYS", "730"))
    cutoff = datetime.utcnow() - timedelta(days=recent_days)
    deadline = time.monotonic() + KEYWORD_SEARCH_BUDGET_SECONDS
    want_history = bool(provider_query or ALWAYS_SEARCH_HISTORY)

    def _recent():
        return _search_keyword_ids(
            session, chat_ids, keywords, anchor_words, since=cutoff, deadline=deadline,
        )

    def _older(own_session: bool = False):
        # 05.12.2026: in a thread, a DB session of its own (a session is not shared between threads).
        sess = DBSession() if own_session else session
        try:
            return _search_keyword_ids(
                sess, chat_ids, keywords, anchor_words, before=cutoff, deadline=deadline,
            )
        finally:
            if own_session:
                sess.close()

    if want_history and search_speed.parallel_enabled():
        # Recent years and older years do not depend on each other: run both at once.
        found = search_speed.run_parallel({"recent": _recent, "older": lambda: _older(True)})
        recent_ids = found.get("recent") or []
        historical_ids = found.get("older") or []
    else:
        recent_ids = _recent()
        historical_ids = _older() if want_history else []
    logger.info(f"Keyword search (last {recent_days}d): {len(recent_ids)} ids")

    # 31.10.2026: older years always get their own quota (not only for provider
    # questions) - the chat's busiest year 2022 holds a lot of answers.
    if want_history:
        logger.info(f"Provider keyword quota (older history): {len(historical_ids)} ids")
        ids = list(dict.fromkeys(recent_ids + historical_ids))
    elif len(recent_ids) < 5:
        logger.info("Too few recent results, falling back to full history search")
        ids = _search_keyword_ids(session, chat_ids, keywords, anchor_words)
        logger.info(f"Keyword search (all time): {len(ids)} ids")
    else:
        ids = recent_ids

    return _fetch_chain(session, ids)


def _shorten_link(full_link: str) -> str:
    """https://t.me/UkrainischesBrandenburg/255241  →  t.me/…/255241"""
    if not full_link:
        return ""
    # Extract message ID (last path segment)
    parts = full_link.rstrip("/").split("/")
    if len(parts) >= 2:
        return f"t.me/…/{parts[-1]}"
    return full_link


def _rows_to_dicts(rows) -> List[Dict]:
    results = []
    for msg, user in rows:
        username = (user.username or user.fullname or "") if user else ""
        msg_date = msg.date if hasattr(msg.date, "year") else None
        date_str = msg.date.strftime("%Y-%m-%d %H:%M") if hasattr(msg.date, "strftime") else str(msg.date)[:16]
        full_link = (msg.link or "") if hasattr(msg, "link") else ""
        results.append({
            "text": (msg.text or "").strip(),
            "user": username,
            "date": date_str,
            "date_obj": msg_date,
            "id": msg._id,
            "link": full_link,
            "short_link": _shorten_link(full_link),
        })
    return results


def _rrf_merge(ranked_lists: List[List[Dict]], k: int = 60) -> List[Dict]:
    """Reciprocal Rank Fusion: merge several ranked result lists into one.
    Items appearing high in multiple lists float to the top."""
    scores: Dict = {}
    first_seen: Dict = {}
    for lst in ranked_lists:
        for rank, m in enumerate(lst):
            mid = m["id"]
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + rank + 1)
            first_seen.setdefault(mid, m)
    ordered = sorted(scores, key=scores.get, reverse=True)
    return [first_seen[mid] for mid in ordered]


def _question_prefix(msg: Dict, limit: int = 200) -> str:
    question = msg.get("question")
    return f"(відповідь на питання: «{question[:limit]}») " if question else ""


def _build_context(msgs: List[Dict]) -> str:
    """Deduplicate, truncate by relevance order, present newest-first.

    Incoming order is relevance (RRF + rerank), so truncation keeps the
    most relevant items; the final chronological sort is only for display.
    """
    seen_ids: set = set()
    combined = []
    for m in msgs:
        if m["id"] in seen_ids:
            continue
        seen_ids.add(m["id"])
        combined.append(m)
    selected = []
    total_len = 0
    for m in combined:
        # Telegram display names are not public usernames. Prefixing every
        # stored author with '@' creates fake account mentions such as @Maria.
        author = (m.get("user") or "Учасник").strip()
        text = re.sub(
            r"(^|\n)(\[(?:[^\]\n]+|reply to)\]\s*)@([^:\n]+):",
            r"\1\2\3:",
            m["text"],
        )
        line = f"[{m['date']}] {author}: {_question_prefix(m)}{text}"
        if m.get("link"):
            line += f" →{m['link']}"
        if total_len + len(line) > MAX_CONTEXT:
            break
        selected.append((m, line))
        total_len += len(line) + 1
    selected.sort(key=lambda t: t[0]["date"], reverse=True)
    return "\n".join(line for _, line in selected)


def _normalize_source_line(answer: str, messages: List[Dict]) -> str:
    """Replace model-generated author mentions with a verified message link."""
    body_lines = [
        line for line in (answer or "").splitlines()
        if not re.match(r"^\s*(?:Джерело|Источник)\s*:", line, re.IGNORECASE)
    ]
    body = "\n".join(body_lines).rstrip()
    sources = []
    seen_links = set()
    # Messages the answer actually quotes come first.
    cited = [m for m in messages if m.get("link") and m["link"] in body]
    for message in cited + [m for m in messages if m not in cited]:
        link = message.get("link")
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        sources.append(message)
        if len(sources) >= 5:
            break
    if not sources:
        return body

    source_lines = []
    for source in sources:
        date = str(source.get("date") or "")[:10]
        label = f"{date} — {source['link']}" if date else source["link"]
        source_lines.append(f"• {label}")
    suffix = "Джерела з чату:\n" + "\n".join(source_lines)
    return f"{body}\n\n{suffix}" if body else suffix


# ── OpenRouter / OmniRoute calls ──────────────────────────────────────────

def _queue_ai_failure(reason: str) -> None:
    """02.12.2026: отказ модели - строкой в дневную сводку админу (user_jobs/admin_digest), не сообщением."""
    try:
        from user_jobs import admin_digest

        admin_digest.queue("ai:call", f"🟡 ИИ-модель не ответила (шлюз)\nПричина: {reason}", kind="warn")
    except Exception:
        logger.exception("Could not queue the AI failure")


AI_BUSY_TEXT = "Зараз не можу відповісти, спробуйте за годину."
from user_jobs import health_beat  # 02.12.2026: серия заглушек «спробуйте за годину» видна внешнему сторожу
from user_jobs import ai_mark  # 27.12.2026: удачный ответ модели виден вечерней сводке из всех путей


class AiReply(NamedTuple):
    """One model call: text on success; otherwise why it failed (reason is "" for an empty reply)."""
    text: str
    reason: str = ""
    status: Optional[int] = None
    retry_after: Optional[float] = None   # seconds the gateway asked to wait (429)


_RESET_AFTER_RE = re.compile(r"reset after\s+((?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)(?![a-z])\s*)+)", re.IGNORECASE)
_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)(?![a-z])", re.IGNORECASE)
_DURATION_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}


def _retry_after(response) -> Optional[float]:
    """How long the gateway asked to wait: "(reset after 37s)" in the body or the Retry-After header."""
    match = _RESET_AFTER_RE.search(str(getattr(response, "text", "") or ""))
    if match:
        return sum(float(n) * _DURATION_UNITS[unit.lower()] for n, unit in _DURATION_RE.findall(match.group(1)))
    try:
        return max(0.0, float((response.headers or {}).get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return None


def ai_request(prompt: str, max_tokens: int = 8192, timeout: int = 90,
               model: Optional[str] = None) -> AiReply:
    """Call the configured OpenAI-compatible endpoint once. A failure is only logged: the caller decides
    whether it is final (_queue_ai_failure) or there is still a retry or another model to try."""
    headers = {
        "Content-Type": "application/json",
    }
    if OPENROUTER_API_KEY:
        headers["Authorization"] = f"Bearer {OPENROUTER_API_KEY}"
    payload = {
        "model": model or AI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream": False,
    }
    try:
        resp = requests.post(OPENROUTER_URL, headers=headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"].strip()
    except requests.exceptions.Timeout:
        logger.error("OpenRouter API timeout")
        return AiReply("", "timeout")
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else "?"
        body = e.response.text[:200] if e.response is not None else ""
        logger.error(f"OpenRouter HTTP error: {status} {body}")
        return AiReply("", f"HTTP {status}", status if isinstance(status, int) else None,
                       _retry_after(e.response) if status == 429 else None)
    except Exception as e:
        logger.error(f"OpenRouter error: {e}")
        return AiReply("", type(e).__name__)
    if text:
        ai_mark.ok(payload["model"])
    return AiReply(text)


def _call_ai(prompt: str, max_tokens: int = 8192, timeout: int = 90,
             model: Optional[str] = None) -> str:
    """One call without retries: the text, "RATE_LIMIT" on HTTP 429, "" on any other failure."""
    reply = ai_request(prompt, max_tokens=max_tokens, timeout=timeout, model=model)
    if reply.reason:
        _queue_ai_failure(reply.reason)
    return "RATE_LIMIT" if reply.status == 429 else reply.text


def _normalize_query(query: str) -> str:
    """Compress a long/messy query into a concise search intent (1-2 sentences).
    Only called when query is longer than 120 chars.
    """
    prompt = (
        f"Витягни основне питання з цього повідомлення одним коротким реченням (до 80 символів).\n"
        f"ПРАВИЛА:\n"
        f"- Тільки те, що є в тексті — не додавай нічого від себе.\n"
        f"- Якщо місто не вказане — НЕ додавай жодне місто.\n"
        f"- Без вступу і пояснень. Мова — як у питанні.\n\n"
        f"Повідомлення: {query}"
    )
    # 01.12.2026: простий переказ питання - швидка модель (~1-2 с), а не
    # міркуюча комбінація AI_MODEL (до 15 с, коли шлюз завантажений).
    normalized = _call_ai(prompt, max_tokens=100, timeout=10, model=FAST_AI_MODEL)
    if not normalized or normalized == "RATE_LIMIT":
        normalized = _call_ai(prompt, max_tokens=100, timeout=15)
    if normalized and normalized != "RATE_LIMIT":
        normalized = normalized.strip().strip('"')
        logger.info(f"Normalized query: {normalized!r}")
        return normalized
    logger.warning("Query normalization failed, using original query")
    return query


LLM_TERMS_PROMPT = """
Користувач шукає в історії чату українців у Потсдамі. Чат пишуть українською,
російською й німецькою. Дай слова для текстового пошуку (LIKE '%слово%'), щоб
знайти повідомлення з відповіддю: синоніми, як це називають люди в чаті, назви
послуг/професій, німецькі терміни. Пиши основи слів без закінчень (напр.
"перевез", "вантажн", "грузчик", "переїзд", "переезд", "umzug", "sprinter").
Від 8 до 20 штук, кожне 3–20 символів, малими літерами.
Поверни ТІЛЬКИ JSON-масив рядків.
Запит: {query}
""".strip()


def _llm_search_terms(query: str) -> List[str]:
    """Plan A, 31.10.2026: search words in ru/uk/de from a fast model.

    Hand-written synonym lists only cover topics someone thought of; this
    makes "грузчики" also find "перевезення меблів" / "Umzug" / "Sprinter".

    05.12.2026: a short, simple question (1-3 significant words with known
    synonyms) gets its words locally, without waiting for the model
    (PB_LOCAL_TERMS=0 turns this off).
    """
    local = search_speed.local_terms(query)
    if local is not None:
        logger.info(f"Local search terms (no model): {local}")
        return local
    raw = _call_ai(LLM_TERMS_PROMPT.format(query=query[:300]), max_tokens=400,
                   timeout=20, model=FAST_AI_MODEL)
    match = re.search(r"\[.*\]", raw or "", re.S)
    if not match:
        return []
    try:
        terms = json.loads(match.group())
    except ValueError:
        return []
    result = []
    for term in terms:
        term = str(term).strip().lower()
        if 3 <= len(term) <= 30 and term not in result:
            result.append(term)
    logger.info(f"LLM search terms: {result[:20]}")
    return result[:20]


def _expand_keywords(query: str) -> List[str]:
    """Expand query into RU+UA+DE keywords for DB search using local synonym tables (free, no API calls)."""
    query_lower = query.lower().strip()
    words = [w.strip("?!.,;:") for w in query_lower.split() if len(w.strip("?!.,;:")) > 2]

    SYNONYMS = search_speed.SYNONYMS

    # Find matching synonyms and also include original query words
    result = set()
    for w in words:
        result.add(w)
        # Check exact match
        if w in SYNONYMS:
            for s in SYNONYMS[w]:
                result.add(s)
        # Check substring match (e.g. "стоматолог" matches "стоматологи")
        for key, syns in SYNONYMS.items():
            if key in w or w in key:
                for s in syns:
                    result.add(s)

    if _is_carrier_query(query):
        result.update({
            "перевезення", "перевозчик", "перевізник", "перевозка",
            "посилки", "посылки", "пасажирські перевезення",
        })

    # Add keyword variants with city name (common search pattern)
    has_city = any(c in query_lower for c in ["потсдам", "potsdam", "берлин", "berlin"])
    if has_city:
        result_copy = list(result)
        for kw in result_copy:
            result.add(f"{kw} потсдам")
            result.add(f"{kw} potsdam")

    final = [kw for kw in result if kw]
    logger.info(f"Local keyword expansion: {len(final)} keywords")
    return final if final else query.split()


def _job_application_advice_keywords(query: str) -> List[str]:
    """Cross-language terms for durable CV/application/interview guidance."""
    keywords = set(_get_anchor_words(query))
    keywords.update({
        "резюме", "резюме для работодателя", "lebenslauf",
        "bewerbung", "bewerbungsunterlagen", "anschreiben",
        "мотивационное письмо", "мотиваційний лист",
        "собеседование", "співбесіда", "vorstellungsgespräch",
        "поиск работы", "пошук роботи", "подача заявки",
    })
    return list(keywords)


def _rerank(query: str, messages: List[Dict], top_k: int = 25,
            preserve_provider_offers: bool = False) -> List[Dict]:
    """Select relevant messages while preserving strong direct service offers."""
    protected = []
    if preserve_provider_offers:
        seen_users = set()
        concrete = []
        general = []
        for message in messages:
            score = _provider_signal_score(message)
            text = message.get("text") or ""
            has_contact = bool(
                _phone_count(text)
                or re.search(r"(@\w{3,}|https?://|t\.me/|instagram|wa\.me)", text)
            )
            if score < 2 and not has_contact:
                continue
            # Protect concrete answers first: phone/link/contact or a strong
            # offer/recommendation. This prevents seeker questions with an
            # unrelated URL inside a dialogue chunk from occupying every slot.
            # An answer under a matching question is concrete by construction.
            is_concrete = has_contact or score >= 6 or bool(message.get("question"))
            (concrete if is_concrete else general).append(message)
        provider_ranked = sorted(
            concrete,
            key=lambda message: (
                bool(_phone_count(message.get("text") or "")),
                _provider_signal_score(message),
                message.get("date", ""),
            ),
            reverse=True,
        )
        # If no concrete answer exists, keep a small number of general
        # recommendations so the final model can still answer honestly.
        if not provider_ranked:
            provider_ranked = sorted(
                general,
                key=lambda message: (
                    _provider_signal_score(message),
                    message.get("date", ""),
                ),
                reverse=True,
            )[:3]
        for message in provider_ranked:
            user_key = (message.get("user") or f"message:{message.get('id')}").lower()
            if user_key in seen_users:
                continue
            seen_users.add(user_key)
            protected.append(message)
            if len(protected) >= max(1, top_k // 2):
                break

    def _merge_protected(selected: List[Dict]) -> List[Dict]:
        merged = protected + selected
        dedup = []
        seen_ids = set()
        for message in merged:
            if message.get("id") in seen_ids:
                continue
            seen_ids.add(message.get("id"))
            dedup.append(message)
        return dedup[:top_k]

    if len(messages) <= top_k:
        return _merge_protected(messages)

    # Limit input to avoid oversized prompts (>150 msgs × 200 chars ≈ ~10k tokens)
    candidates = messages[:150]
    numbered = "\n".join(
        f"{i}: [{m['date']}] @{m['user']}: {_question_prefix(m, 100)}{m['text'][:200]}"
        for i, m in enumerate(candidates)
    )
    prompt = (
        f"Запит користувача: \"{query}\"\n\n"
        f"Нижче {len(candidates)} повідомлень з чату Потсдама.\n"
        f"Вибери індекси {top_k} найрелевантніших для відповіді на запит.\n\n"
        f"ПРАВИЛА РАНЖУВАННЯ (важливо!):\n"
        f"1. ПОВИДОМЛЕННЯ ДЕ ХТОСЬ ПРОПОНУЄ ПОСЛУГУ — НАЙВИЩИЙ ПРІОРИТЕТ "
        f"(напр. 'роблю стрижки', 'можу постригти', 'приймаю запис', 'є вільний час', 'пишіть в ЛС')\n"
        f"2. ПОВИДОМЛЕННЯ З РЕКОМЕНДАЦІЄЮ — високий пріоритет "
        f"(напр. 'рекомендую @username', 'зверніться до @username', 'у @username чудово робить')\n"
        f"3. ПОВИДОМЛЕННЯ З КОНКРЕТНИМИ ФАКТАМИ/КОНТАКТАМИ — середній пріоритет\n"
        f"4. ЗАПИТИ/ПИТАННЯ ВІД ІНШИХ КОРИСТУВАЧІВ ('хто робить?', 'порадьте', 'шукаю') — НИЗЬКИЙ ПРІОРИТЕТ, "
        f"включай ТІЛЬКИ якщо є відповідь у ланцюжку повідомлень\n"
        f"5. Загальні розмови без конкретики — НАЙНИЖЧИЙ ПРІОРИТЕТ\n\n"
        f"Свіжіші повідомлення мають перевагу над старими.\n"
        f"Повернути ТІЛЬКИ JSON масив індексів, наприклад: [0, 3, 7, 12]\n\n"
        f"{numbered}"
    )
    try:
        # 31.10.2026: the strong model kept timing out here (30 s), so ranking
        # was silently skipped; a fast model does this job in a few seconds.
        raw = _call_ai(prompt, max_tokens=1500, timeout=40, model=FAST_AI_MODEL)
        if not raw or raw == "RATE_LIMIT":
            raise RuntimeError("rerank AI call returned empty")
        match = re.search(r'\[[\d,\s]+\]', raw)
        if match:
            indices = json.loads(match.group())
            selected = [candidates[i] for i in indices if 0 <= i < len(candidates)]
            if selected:
                logger.info(f"Re-ranked: {len(messages)} → {len(selected)} messages")
                return _merge_protected(selected)
    except Exception as e:
        logger.warning(f"Re-ranking failed: {e}")
    return _merge_protected(candidates[:top_k])


# ── Output ────────────────────────────────────────────────────────────────

def _build_slow_search_fallback_text(query: str, sources: Optional[List[Dict]] = None) -> str:
    """User-visible fallback while the full AI answer is still running."""
    lines = [
        "⏳ Пошук триває довше, ніж зазвичай.",
        f"Запит: {query}",
        "",
        "Щоб ви не чекали без відповіді, ось прямі посилання з чату, які вже знайшлися:",
    ]
    source_lines = []
    seen_links = set()
    for source in sources or []:
        link = source.get("link")
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        date = str(source.get("date") or "")[:10]
        label = f"{date} — {link}" if date else link
        source_lines.append(f"• {label}")
        if len(source_lines) >= 5:
            break
    if source_lines:
        lines.extend(source_lines)
    else:
        lines.append("• Поки що є тільки факт, що запит прийнято; джерела ще збираються.")
    lines.extend([
        "",
        "Повну відповідь бот надішле окремо, якщо обробка завершиться.",
    ])
    return "\n".join(lines)


class _SlowSearchFallbackNotifier:
    """Remembers a search handler that runs for too long (for the evening
    summary) and, if SLOW_FALLBACK_TO_CHAT, posts one interim message."""

    def __init__(self, message, query: str, delay_seconds: int = SLOW_SEARCH_FALLBACK_SECONDS):
        self.message = message
        self.query = query
        self.delay_seconds = delay_seconds
        self._sources: List[Dict] = []
        self._sent = False
        self._lock = threading.Lock()
        self._timer = None
        self._started = time.monotonic()
        self._record_id: Optional[int] = None

    def start(self) -> None:
        self._started = time.monotonic()
        if self.delay_seconds <= 0:
            return
        self._timer = threading.Timer(self.delay_seconds, self._send_fallback)
        self._timer.daemon = True
        self._timer.start()

    def update_sources(self, sources: List[Dict]) -> None:
        with self._lock:
            self._sources = list(sources or [])

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        with self._lock:
            record_id = self._record_id
        if record_id is not None:
            _finish_slow_search(record_id, int(time.monotonic() - self._started))

    def _send_fallback(self) -> None:
        with self._lock:
            if self._sent:
                return
            self._sent = True
            sources = list(self._sources)
        # 01.11.2026: no message to the admin per slow search any more - it is
        # recorded and counted in the evening summary (daily_slow_search_summary_job).
        record_id = _record_slow_search(self.query)
        with self._lock:
            self._record_id = record_id
        # 31.10.2026: the interim "still searching" post only cluttered the chat
        # (usually with no links yet); the wait indicator already tells the user.
        if SLOW_FALLBACK_TO_CHAT:
            text = _build_slow_search_fallback_text(self.query, sources)
            try:
                self.message.reply_text(text, parse_mode=None, disable_web_page_preview=True)
            except Exception:
                logger.exception("Failed to send slow search fallback to user")


def _record_slow_search(query: str) -> Optional[int]:
    session = DBSession()
    try:
        row = SlowSearch(query=query[:500], created_at=datetime.utcnow())
        session.add(row)
        session.commit()
        return row.id
    except Exception:
        session.rollback()
        logger.exception("Could not record a slow search")
        return None
    finally:
        session.close()


def _finish_slow_search(record_id: int, seconds: int) -> None:
    session = DBSession()
    try:
        session.query(SlowSearch).filter(SlowSearch.id == record_id).update({"seconds": seconds})
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not store how long slow search %s took", record_id)
    finally:
        session.close()


# Admin: one evening summary of slow searches instead of a message per search.
# pytz, not ZoneInfo: APScheduler 3 under PTB 13 only takes pytz zones.
SLOW_SUMMARY_TIME = dtime(21, 5, tzinfo=pytz.timezone("Europe/Berlin"))
SLOW_SUMMARY_SHOWN = 10


def _format_seconds(seconds: Optional[int]) -> str:
    if seconds is None:
        return "не закінчився"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} хв {rest} с" if minutes else f"{rest} с"


def slow_search_summary_text(since: datetime, until: datetime) -> Optional[str]:
    session = DBSession()
    try:
        rows = [
            (row.query, row.seconds)
            for row in session.query(SlowSearch)
            .filter(SlowSearch.created_at >= since, SlowSearch.created_at < until)
            .order_by(SlowSearch.created_at)
            .all()
        ]
    finally:
        session.close()
    if not rows:
        return None
    done = [seconds for _q, seconds in rows if seconds is not None]
    over_two_minutes = sum(1 for seconds in done if seconds >= 120)
    lines = [f"🐢 Потсдамбот: повільних пошуків за добу (довше {SLOW_SEARCH_FALLBACK_SECONDS} с): {len(rows)}"]
    if done:
        lines.append(f"Найдовший: {_format_seconds(max(done))}, довше 2 хв: {over_two_minutes}")
    unfinished = len(rows) - len(done)
    if unfinished:
        lines.append(f"Без відповіді (обірвались): {unfinished}")
    lines.append("")
    for query, seconds in rows[-SLOW_SUMMARY_SHOWN:]:
        short = query if len(query) <= 80 else query[:79] + "…"
        lines.append(f"• {_format_seconds(seconds)} — {short}")
    if len(rows) > SLOW_SUMMARY_SHOWN:
        lines.append(f"…і ще {len(rows) - SLOW_SUMMARY_SHOWN} раніше")
    return "\n".join(lines)


def daily_slow_search_summary_job(context: CallbackContext) -> None:
    if not ADMIN_ID:
        return
    until = datetime.utcnow()
    text = slow_search_summary_text(until - timedelta(days=1), until)
    if not text:
        return
    from user_jobs import admin_digest, digest_inbox, evening_quiet

    if evening_quiet.enabled():
        # 23.12.2026: отдельным сообщением только если медленных много или есть оборвавшиеся; иначе неделя
        if not evening_quiet.slow_is_broken(until - timedelta(days=1), until):
            return
        from html import escape as _esc

        first = _esc(text.splitlines()[0])
        if digest_inbox.configured() and digest_inbox.put([{"key": "slow_search", "kind": "broken", "text": first}]) \
                and not digest_inbox.old_style_wanted():
            return
    ok, reason = admin_digest.send_with_retry(context.bot, ADMIN_ID, text, html_mode=False)
    if ok:
        logger.info("Сводка медленных поисков ушла: %s знаков", len(text))
    else:
        logger.error("Сводка медленных поисков НЕ ушла: %s", reason)


def _send_answer(message, text: str) -> None:
    text = text.replace("**", "").replace("*", "\u2022")
    # Plain-text reply: markdown headers would show up as literal "###".
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    MAX = 3900
    if len(text) <= MAX:
        message.reply_text(text, parse_mode=None)
        return
    parts = text.split("\n\n")
    chunk = ""
    for part in parts:
        if len(chunk) + len(part) + 2 > MAX:
            if chunk:
                message.reply_text(chunk.strip(), parse_mode=None)
            chunk = part
        else:
            chunk = chunk + "\n\n" + part if chunk else part
    if chunk:
        message.reply_text(chunk.strip(), parse_mode=None)


def _create_wait_indicator(update: Update):
    """Acknowledge a long-running request with a removable status message."""
    try:
        return update.message.reply_text(
            "⏳ Запит отримано. Шукаю відповідь, будь ласка, зачекайте…",
            parse_mode=None,
        )
    except Exception as exc:
        logger.warning("Failed to create wait indicator: %s", exc)
        return None


def _delete_wait_indicator(indicator) -> None:
    if indicator is None:
        return
    try:
        indicator.delete()
    except Exception as exc:
        logger.warning("Failed to delete wait indicator: %s", exc)


# ── Main handler ──────────────────────────────────────────────────────────

def handle_ai_query(update: Update, context: CallbackContext) -> None:
    """Обёртка: отметка «вопрос принят/обработан» для внешнего сторожа (02.12.2026), сама работа ниже."""
    key = None
    try:
        if update.message and update.message.text and _extract_query(update.message.text) is not None:
            uid = update.effective_user.id if update.effective_user else 0
            key = f"{uid}:{update.message.message_id}"
            health_beat.question_in(key)
    except Exception:
        key = None
    try:
        return _handle_ai_query(update, context)
    finally:
        if key is not None:
            health_beat.question_done(key)


def _handle_ai_query(update: Update, context: CallbackContext) -> None:
    """Main handler: FAQ lookup first, then deep chat history search."""
    if not update.message or not update.message.text:
        return
    query = _extract_query(update.message.text)
    if query is None:
        return

    timings = search_speed.Timings()
    path = "?"
    # 05.12.2026: "typing..." at once and every 4 s until the answer is sent,
    # so the person sees the bot is working (Telegram drops it after ~5 s).
    chat_id = update.effective_chat.id
    typing = search_speed.TypingKeeper(
        lambda: context.bot.send_chat_action(chat_id=chat_id, action="typing")
    ).start()
    wait_indicator = _create_wait_indicator(update)
    slow_fallback = _SlowSearchFallbackNotifier(update.message, query)
    slow_fallback.start()

    # ── 0. Normalize long queries ─────────────────────────────────────────
    # Distill verbose/conversational messages into a concise search intent
    # before any further processing (FAQ lookup, keyword expansion, rerank).
    if len(query) > 120:
        query = _normalize_query(query)

    # ── 1. FAQ fast path ──────────────────────────────────────────────────
    # Only use FAQ for short, direct topic questions.
    # Skip it when:
    #   • query contains chat-history intent ("що писали в чаті", "знайди", "сводку", …)
    #   • query is temporal ("на выходные", "сегодня", "ближайшие") — needs live DB data
    #   • query is long/complex (> 120 chars — clearly not a simple lookup)
    faq = _load_faq()
    _use_faq = (
        not _is_chat_history_query(query)
        and not _is_temporal_query(query)
        and len(query) <= 120
    )
    faq_answer = _search_faq(query, faq) if _use_faq else None

    if faq_answer:
        logger.info(f"FAQ hit for query: {query!r}")
        faq_context = f"\n\n--- ДОВІДКОВА ІНФОРМАЦІЯ (FAQ) ---\n{faq_answer}\n--- КІНЕЦЬ FAQ ---\n"
    else:
        faq_context = ""

    # ── 2. Deep chat history search ───────────────────────────────────────
    session = DBSession()
    try:
        # Plan B, 31.10.2026: once the knowledge base has read the whole chat,
        # answer from it; the keyword pipeline below stays as the fallback.
        if kb_search.ready():
            try:
                kb_text, kb_sources = kb_search.answer(query, timings=timings)
            except Exception:
                logger.exception("Knowledge-base answer failed, using the old search")
                kb_text, kb_sources = "", []
            if kb_text:
                _send_answer(update.message, _normalize_source_line(kb_text, kb_sources))
                health_beat.ai_ok()
                logger.info("KB answer sent for query: %r", query)
                path = "kb"
                return
            path = "kb-empty>old"
        else:
            path = "old"

        chat_ids = [c.id for c in session.query(Chat).filter(Chat.enable == 1).all()]
        if not chat_ids:
            update.message.reply_text("Немає активних чатів для пошуку.")
            return

        is_temporal = _is_temporal_query(query)
        is_provider_query = _is_service_provider_query(query)
        is_job_application_advice = _is_job_application_advice_query(query)
        is_vacancy_query = _is_vacancy_query(query)
        anchor_words = _get_anchor_words(query)

        logger.info(
            f"Query: {query!r} | temporal: {is_temporal} | provider: "
            f"{is_provider_query} | job_advice: {is_job_application_advice} | "
            f"vacancy: {is_vacancy_query} | anchor: {anchor_words}"
        )

        # ── Step A: Vector search (primary) + search words ───────────────
        # 05.12.2026: the vector search (separate process) and the search words
        # (fast model or local rules) do not depend on each other: run both at once.
        vector_ready = _is_vector_ready()

        def _do_vector() -> List[Dict]:
            if not vector_ready:
                logger.warning("Vector backend not ready, falling back to keyword search")
                return []
            with timings.step("vector"):
                if is_vacancy_query:
                    return _vector_search(
                        query, n_results=60, since_days=VACANCY_RECENT_DAYS,
                    )
                if is_temporal:
                    # Temporal: first try last 14 days, fallback to 90 days
                    found = _vector_search(query, n_results=50, since_days=14)
                    if len(found) < 5:
                        logger.info("Too few temporal results in 14d, expanding to 90d")
                        found = _vector_search(query, n_results=50, since_days=90)
                    return found
                if is_job_application_advice:
                    # Guidance on CVs, applications, and interviews is durable chat
                    # knowledge. Search the complete vector history directly.
                    return _vector_search(query, n_results=80)
                # Non-temporal: every year at once (31.10.2026, was last year first).
                return _vector_search(query, n_results=60)

        def _do_terms() -> List[str]:
            with timings.step("terms"):
                return _llm_search_terms(query)

        step_a = search_speed.run_parallel({"vector": _do_vector, "terms": _do_terms})
        vec_msgs = step_a.get("vector") or []
        llm_terms = step_a.get("terms") or []

        # ── Step B: Keyword fallback / supplement ────────────────────────
        keyword_t0 = time.monotonic()
        if not vector_ready:
            # Vector backend not available — full keyword search
            keywords = _expand_keywords(query) + llm_terms
            if _is_hair_query(query):
                keywords += _HAIR_SERVICE_KEYWORDS
            if is_temporal:
                keywords += _get_upcoming_date_patterns(14)
            keyword_msgs = _search_keywords_with_fallback(
                session, chat_ids, keywords, anchor_words=anchor_words,
                provider_query=is_provider_query,
            )
        else:
            # Contact replies often embed poorly, so provider queries also keep
            # the deterministic local synonym channel.
            keyword_msgs = []
            if anchor_words or is_provider_query or is_job_application_advice or llm_terms:
                if is_provider_query:
                    supplement_keywords = _expand_keywords(query)
                elif is_job_application_advice:
                    supplement_keywords = _job_application_advice_keywords(query)
                else:
                    supplement_keywords = []
                # LLM terms first: they are what people actually write in the chat.
                supplement_keywords = llm_terms + [
                    k for k in supplement_keywords if k not in llm_terms
                ]
                keyword_msgs = _search_keywords_with_fallback(
                    session, chat_ids, supplement_keywords, anchor_words=anchor_words,
                    provider_query=is_provider_query,
                    full_history=is_job_application_advice,
                )

        timings.add("keywords", time.monotonic() - keyword_t0)

        # Provider names and @usernames live in the user table, not in the
        # message body. Always add their complete posting history as an
        # independent retrieval channel.
        author_msgs = []
        offer_msgs = []
        answer_msgs = []
        if is_provider_query:
            answer_msgs = _search_answers_to_questions(
                session, chat_ids, query,
                anchor_words + _expand_keywords(query),
                deadline=time.monotonic() + KEYWORD_SEARCH_BUDGET_SECONDS,
            )
            author_terms = _provider_author_terms(query)
            author_rows = _search_provider_authors(
                session, chat_ids, author_terms, limit=40,
            )
            author_msgs = _rows_to_dicts(author_rows)
            logger.info(
                f"Provider author search: {len(author_msgs)} messages for {author_terms}"
            )
            offer_msgs = _search_provider_offers(session, chat_ids, query)
            logger.info(f"Provider direct offers: {len(offer_msgs)} authors")

        # ── Step C: Recent posts for time-sensitive queries ──────────────
        if is_vacancy_query:
            recent_msgs = _search_recently_posted(
                session, chat_ids, days=VACANCY_RECENT_DAYS, limit=100,
            )
            logger.info(
                f"Recent vacancy window ({VACANCY_RECENT_DAYS}d): "
                f"{len(recent_msgs)} messages"
            )
        elif is_temporal:
            recent_msgs = _search_recently_posted(session, chat_ids, days=14, limit=60)
            logger.info(f"Recent 14d posts: {len(recent_msgs)}")
        elif is_provider_query or is_job_application_advice:
            # For provider/contact searches, random recent chatter pollutes the answer.
            recent_msgs = []
        else:
            recent_msgs = _search_recent(session, chat_ids, limit=10)

        # Answers go first so their question-annotated copy wins the dedup.
        ranked_sources = [
            items for items in (answer_msgs, offer_msgs, vec_msgs, keyword_msgs, author_msgs)
            if items
        ]
        if len(ranked_sources) > 1:
            fused = _rrf_merge(ranked_sources)
        else:
            fused = ranked_sources[0] if ranked_sources else []
        all_candidates = fused + recent_msgs
        if is_vacancy_query:
            all_candidates = _prioritize_vacancy_candidates(all_candidates)
            logger.info(
                f"Vacancy freshness filter: {len(all_candidates)} candidates "
                f"within {VACANCY_RECENT_DAYS}d"
            )
        elif is_provider_query:
            before_filter = len(all_candidates)
            all_candidates = _prioritize_provider_candidates(all_candidates, query)
            logger.info(f"Provider boost: {before_filter} candidates sorted by signal score")
        if not all_candidates:
            update.message.reply_text("В базі немає повідомлень для відповіді.")
            return

        logger.info(
            f"Candidates: {len(answer_msgs)} answers + "
            f"{len(offer_msgs)} offers + {len(vec_msgs)} vector + "
            f"{len(keyword_msgs)} keyword + {len(author_msgs)} author + "
            f"{len(recent_msgs)} recent = {len(all_candidates)}"
        )

        # ── Step D: Re-rank top-25 ───────────────────────────────────────
        with timings.step("rerank"):
            top_msgs = _rerank(
                query,
                all_candidates,
                top_k=25,
                preserve_provider_offers=is_provider_query,
            )

        # Step F: build context string
        slow_fallback.update_sources(top_msgs)
        ctx = _build_context(top_msgs)
        today = datetime.utcnow().strftime("%Y-%m-%d")

        prompt = (
            f"{SYSTEM_PROMPT_CHAT.format(today=today)}\n\n"
            f"--- КОНТЕКСТ З ЧАТУ ---\n{ctx}\n"
            f"--- КІНЕЦЬ КОНТЕКСТУ ---\n"
            f"{faq_context}"
            f"Питання: {query}"
        )

        # Step G: main answer
        with timings.step("answer"):
            answer = _call_ai(prompt, max_tokens=8192, timeout=120)

        if answer == "RATE_LIMIT":
            health_beat.ai_busy()
            update.message.reply_text(AI_BUSY_TEXT)
            return
        if not answer:
            health_beat.ai_busy()
            update.message.reply_text(AI_BUSY_TEXT)
            return
        answer = _normalize_source_line(answer, top_msgs)
        _send_answer(update.message, answer)
        health_beat.ai_ok()
        logger.info("AI answer sent for query: %r", query)
        path = "old-answer"

    except Exception as e:
        logger.error(f"AI handler error: {e}", exc_info=True)
        health_beat.handler_error()
        try:
            update.message.reply_text("Виникла помилка. Спробуйте пізніше.")
        except Exception:
            pass
    finally:
        typing.stop()
        slow_fallback.cancel()
        session.close()
        _delete_wait_indicator(wait_indicator)
        logger.info(timings.line(query, path))


# Handler registration
handler = MessageHandler(
    Filters.regex(
        r"(?i)(?<!\w)(?:" + "|".join(
            re.escape(alias) for alias in sorted(TRIGGER_ALIASES, key=len, reverse=True)
        ) + r")(?!\w)"
    ) & (~Filters.command),
    handle_ai_query,
)
