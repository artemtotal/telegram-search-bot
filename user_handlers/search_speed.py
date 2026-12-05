"""Speed helpers for answering a question (05.12.2026).

* ``Timings`` - one log line per question: where the seconds went.
* ``TypingKeeper`` - "typing..." in the chat while the answer is being built.
* ``local_terms`` - search words without a model for short, simple questions.
* ``run_parallel`` - run independent steps at the same time.

No heavy imports here (no fastembed, no database), so tests run anywhere.
Python 3.9 compatible (CI).
"""

import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def parallel_enabled() -> bool:
    """PB_PARALLEL=0 returns to the old step-by-step order."""
    return _env_flag("PB_PARALLEL", "1")


def local_terms_enabled() -> bool:
    """PB_LOCAL_TERMS=0 always asks the model for search words."""
    return _env_flag("PB_LOCAL_TERMS", "1")


def _local_terms_max_words() -> int:
    try:
        return max(0, int(os.getenv("PB_LOCAL_TERMS_MAX_WORDS", "3")))
    except ValueError:
        return 3


def _local_terms_need_synonym() -> bool:
    """By default local mode needs at least one known synonym (otherwise the model's
    synonyms, e.g. "грузчики" -> "umzug", would be lost). PB_LOCAL_TERMS_NEED_SYNONYM=0
    lets any 1-3 word question skip the model."""
    return _env_flag("PB_LOCAL_TERMS_NEED_SYNONYM", "1")


# ── Timings ───────────────────────────────────────────────────────────────

class Timings:
    """Thread-safe step timer. ``with t.step("vector"):`` or ``t.add("x", 0.3)``."""

    def __init__(self) -> None:
        self._start = time.monotonic()
        self._lock = threading.Lock()
        self._steps: Dict[str, float] = {}
        self._notes: Dict[str, str] = {}

    def add(self, name: str, seconds: float) -> None:
        with self._lock:
            self._steps[name] = self._steps.get(name, 0.0) + seconds

    def note(self, name: str, value: str) -> None:
        with self._lock:
            self._notes[name] = value

    def step(self, name: str):
        timings = self

        class _Step:
            def __enter__(self_inner):
                self_inner.t0 = time.monotonic()
                return self_inner

            def __exit__(self_inner, *exc):
                timings.add(name, time.monotonic() - self_inner.t0)
                return False

        return _Step()

    def total(self) -> float:
        return time.monotonic() - self._start

    def line(self, query: str = "", path: str = "") -> str:
        with self._lock:
            parts = [f"{k}={v:.2f}s" for k, v in self._steps.items()]
            parts += [f"{k}={v}" for k, v in self._notes.items()]
        head = "SPEED"
        if path:
            head += f" path={path}"
        return f"{head} total={self.total():.2f}s | " + " ".join(parts) + f" | q={query[:60]!r}"


def get_timings(timings: Optional[Timings]) -> Timings:
    return timings if timings is not None else Timings()


# ── "typing..." ───────────────────────────────────────────────────────────

class TypingKeeper:
    """Sends the typing action at once and then every ``interval`` seconds until stopped.

    ``send`` is a zero-argument callable (errors inside are swallowed)."""

    def __init__(self, send: Callable[[], None], interval: float = 4.0,
                 max_seconds: float = 180.0) -> None:
        self._send = send
        self._interval = interval
        self._max_seconds = max_seconds  # safety: never type forever if stop() is missed
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _loop(self) -> None:
        deadline = time.monotonic() + self._max_seconds
        while time.monotonic() < deadline:
            try:
                self._send()
            except Exception as exc:  # network hiccup must never break the answer
                logger.debug("typing action failed: %s", exc)
            if self._stop.wait(self._interval):
                return

    def start(self) -> "TypingKeeper":
        self._thread = threading.Thread(target=self._loop, name="typing-keeper", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


# ── Parallel steps ────────────────────────────────────────────────────────

def run_parallel(tasks: Dict[str, Callable[[], object]], parallel: Optional[bool] = None) -> Dict[str, object]:
    """Run named zero-argument callables at once; a failed one gives ``None`` (logged).

    With ``parallel`` false (or one task) they run one after another."""
    if parallel is None:
        parallel = parallel_enabled()
    results: Dict[str, object] = {}

    def safe(name: str, fn: Callable[[], object]):
        try:
            return fn()
        except Exception:
            logger.exception("parallel step %r failed", name)
            return None

    if not parallel or len(tasks) < 2:
        for name, fn in tasks.items():
            results[name] = safe(name, fn)
        return results
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {name: pool.submit(safe, name, fn) for name, fn in tasks.items()}
        for name, fut in futures.items():
            results[name] = fut.result()
    return results


# ── Local search terms ────────────────────────────────────────────────────

# Static synonym expansion tables (moved from msg_ai._expand_keywords, 05.12.2026:
# one table for the keyword search and for the local search terms)
SYNONYMS = {
    # Dentists / medical
    "стоматолог": ["стоматолог", "зубной", "зубна", "дантист", "zahnarzt", "dentist",
                   "стоматология", "стоматологическая", "лечение зубов"],
    "зубной": ["зубной", "зубна", "стоматолог", "дантист", "zahnarzt", "dentist"],
    "стоматология": ["стоматолог", "стоматология", "zahnarzt", "зубной"],
    "zahnarzt": ["zahnarzt", "zahnärzte", "zahnbehandlung", "dentist", "стоматолог"],
    "врач": ["врач", "врачи", "доктор", "лікар", "arzt", "ärzte", "доктор", "медик"],
    "доктор": ["доктор", "врач", "врачи", "лікар", "arzt", "arztpraxis"],
    # Hair / beauty
    "парикмахер": ["парикмахер", "парикмахерская", "перукар", "friseur", "friseurin",
                   "барбер", "barber", "стрижка", "стрижки", "стригу", "стригут"],
    "стрижка": ["стрижка", "стрижки", "стригу", "прическа", "укладка", "зачіска", "friseur"],
    # Services / repairs
    "ремонт": ["ремонт", "ремонту", "отремонтировать", "ремонтирование", "reparieren", "reparatur",
               "муж на час", "чоловік на годину", "бытовой мастер", "побутовий майстер"],
    "муж": ["муж на час", "чоловік на годину", "мастер", "майстер", "ремонт", "сборка мебели",
            "збірка меблів", "установка кухни", "встановлення кухні", "подключение техники"],
    "мебел": ["мебель", "мебели", "меблів", "сборка мебели", "збірка меблів", "кухня", "кухні"],
    "кухн": ["кухня", "кухни", "кухні", "установка кухни", "встановлення кухні", "мебель", "меблів"],
    "подключ": ["подключение", "подключить", "підключення", "підключити", "электроприбор", "електроприлад"],
    "перевозк": ["перевозк", "перевезен", "транспорт", "transport", "umzug"],
    "перевозчик": ["перевозчик", "перевізник", "перевезення", "перевозка", "посилки", "посылки"],
    "перевізник": ["перевізник", "перевозчик", "перевезення", "перевозка", "посилки", "посылки"],
    "перевозит": ["перевозит", "перевозчик", "перевізник", "перевезення", "посилки", "посылки"],
    "посылк": ["посылки", "посилки", "перевезення", "перевозка", "нова пошта", "новая почта"],
    "посилк": ["посилки", "посылки", "перевезення", "перевозка", "нова пошта", "новая почта"],
    # Medical specialties
    "стоматолог": ["стоматолог", "зубной", "зубна", "zahnarzt", "dentist", "лечение зубов"],
    "мануал": ["мануальщик", "мануальная терапия", "костоправ", "остеопат", "физиотерапевт", "массаж"],
    "костоправ": ["костоправ", "мануальщик", "остеопат", "физиотерапевт", "массаж"],
    "лікар": ["лікар", "врач", "доктор", "arzt", "praxis"],
    "педіатр": ["педіатр", "педиатр", "kinderarzt", "детский врач", "дитячий лікар"],
    "гастро": ["гастроентеролог", "gastroenterolog", "гастроскоп", "колоноскоп",
               "фгс", "-gastro."],
    "gastro": ["гастроентеролог", "gastroenterolog", "гастроскоп", "колоноскоп", "-gastro."],
    "колоноскоп": ["колоноскоп", "koloskopie", "гастроентеролог", "gastroenterolog"],
    # Food / florist
    "торт": ["торт", "торты", "тортики", "кондитер", "выпечка", "випічка", "бенто", "капкейк"],
    "тортики": ["торт", "торты", "тортики", "кондитер", "выпечка", "випічка", "бенто", "капкейк"],
    "кондитер": ["кондитер", "торт", "торты", "выпечка", "випічка", "десерт"],
    "флорист": ["флорист", "флористка", "букет", "цветочный магазин", "квітковий магазин"],
    "букет": ["букет", "флорист", "флористка", "цветочный магазин", "квітковий магазин"],
    "уборк": ["уборк", "убираю", "клининг", "reinigung", "putzen"],
    # Education / language
    "мов": ["мов", "язык", "sprache", "language", "німецьк", "deutsch", "english"],
    "курс": ["курс", "курси", "навчання", "обучение", "unterricht", "тренинг"],
    # Documents / legal
    "документ": ["документ", "документи", "документы", "unterlagen", "dokument"],
    "виза": ["виза", "віза", "visum", "aufenthalt"],
}



STOP = {
    "чаті", "чате", "чату", "буде", "немає", "нема", "треба", "можна", "знаєш", "знаете",
    "знаешь", "знает", "есть", "нету", "нет", "хочу", "хочете", "потсдам", "potsdam",
    "бота", "боте", "скажи", "скажіть", "розкажи", "розкажіть", "покажи", "покажіть",
    "добрий", "ранок", "робить", "роблю", "хтось", "хто", "кто", "что", "що", "как", "як",
    "где", "де", "подскажите", "підкажіть", "підкажи", "порадьте", "порада", "поради",
    "посоветуйте", "кто-нибудь", "хто-небудь", "ласка", "привіт", "привет", "дякую",
    "прошу", "який", "яка", "яке", "які", "какой", "какая", "какие", "мені", "мне",
    "нужен", "нужна", "нужно", "потрібен", "потрібна", "потрібно", "шукаю", "ищу",
    "hallo", "danke", "bitte", "guten", "morgen", "wer", "gibt", "kennt", "jemand",
    "для", "про", "або", "или", "and", "und", "the",
}

# Longest first. Applied only to words of 6+ letters, always leaving 4+ letters.
_ENDINGS = sorted([
    "ами", "ями", "ові", "еві", "ого", "ему", "ому", "ыми", "ими", "ах", "ях", "ою", "ею",
    "ов", "ев", "ий", "ой", "ая", "яя", "ую", "юю", "ые", "ие", "ам", "ям", "ом", "ем",
    "ів", "ки", "ка", "ку", "ке", "ки", "ть", "ти", "ет", "ут", "ют", "ат", "ят", "ую",
    "а", "я", "у", "ю", "е", "и", "ы", "і", "ї", "о",
    "en", "er", "es", "e", "n", "s",
], key=len, reverse=True)

_WORD_RE = re.compile(r"[\w'-]+", re.UNICODE)


def significant_words(query: str) -> List[str]:
    words = []
    for raw in _WORD_RE.findall((query or "").lower().replace("ё", "е")):
        word = raw.strip("-'")
        if len(word) < 3 or word in STOP:
            continue
        if word not in words:
            words.append(word)
    return words


def stem_word(word: str) -> str:
    """Cut one ending of a 6+ letter word, keeping at least 4 letters."""
    if len(word) < 6:
        return word
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            return word[: -len(ending)]
    return word


def _synonyms_for(word: str, stem: str) -> List[str]:
    found: List[str] = []
    for key, syns in SYNONYMS.items():
        hit = (
            key == word
            or (len(key) >= 3 and (word.startswith(key) or stem.startswith(key)))
            or (len(word) >= 4 and key.startswith(word))
        )
        if hit:
            for s in syns:
                if s not in found:
                    found.append(s)
    return found


def local_terms(query: str, limit: int = 20) -> Optional[List[str]]:
    """Search words for a short question without calling a model, or None.

    None means "not simple enough, ask the model": too many or no significant
    words, or (default) no known synonym for any word."""
    if not local_terms_enabled():
        return None
    words = significant_words(query)
    if not words or len(words) > _local_terms_max_words():
        return None
    terms: List[str] = []
    found_synonym = False
    for word in words:
        stem = stem_word(word)
        syns = _synonyms_for(word, stem)
        if syns:
            found_synonym = True
        for candidate in [stem, word] + syns:
            candidate = candidate.strip().lower()
            if 3 <= len(candidate) <= 30 and candidate not in terms:
                terms.append(candidate)
    if _local_terms_need_synonym() and not found_synonym:
        return None
    return terms[:limit]
