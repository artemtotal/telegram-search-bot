"""Kleinanzeigen відмовляє (403/429) — що бот робить сам (08.11.2026).

З 08.11 бот живе на VPS з адресою дата-центру, і того ж вечора Kleinanzeigen
один раз відповів 403 на Бранденбург. Раніше адміну одразу йшло «поверніть
рідший інтервал (KLEINANZEIGEN_CHECK_INTERVAL_SECONDS)» — порада, яку треба
виконувати руками. Тепер:

1. На 403/429 — одна пауза (RETRY_AFTER_SECONDS) і ще одна спроба напряму.
2. Знову відмова — цей запит і решта цього обходу йдуть через проксі ПК
   (KLEINANZEIGEN_PROXY, SOCKS через тунель — як DP_PROXY у dp-runner).
3. Обхід, де була відмова, подовжує інтервал: 20 → 40 → 60 хв (не більше).
   Після CALM_RUNS_TO_STEP_DOWN спокійних обходів поспіль — крок назад.
4. Адміну миттєво нічого (правило з 01.11: рутина — лише у вечірньому зведенні
   21:00): скільки було відмов, скільки пройшло через проксі, який інтервал.
   Миттєво — лише коли Kleinanzeigen не відповідає і через проксі довше
   ALERT_AFTER поспіль.

Пам'ять у процесі: після перезапуску бота інтервал знову 20 хв — так і треба.

23.12.2026 (Артём переслав рядок «відмов 403/429 — 1; інтервал зараз 20 хв» без слів = шум): рядок у
зведенні тільки коли НЕ полагодилось само (див. summary_lines). Події відмов тепер пишуться у файл
(KLEINANZEIGEN_EVENTS_PATH), щоб тиждень рахувався і після перезапуску; тихі дні йдуть у журнал тиші
(user_jobs/evening_quiet), звідки недільний рядок «почастішали», якщо днів з відмовами стало втричі більше.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
_BERLIN = ZoneInfo("Europe/Berlin")

BLOCK_CODES = (403, 429)
RETRY_AFTER_SECONDS = int(os.getenv("KLEINANZEIGEN_BLOCK_RETRY_SECONDS", "45") or 45)
PROXY = os.getenv("KLEINANZEIGEN_PROXY", "").strip()
MAX_LEVEL = 2                     # 0 → 20 хв, 1 → 40, 2 → 60
CALM_RUNS_TO_STEP_DOWN = 6
ALERT_AFTER = timedelta(hours=2)
# Планувальник будить обхід кожні 20 хв; хвилинний запас, щоб «через 40 хв»
# не перетворилось на 60 через різницю в секундах між запусками.
_SLACK = timedelta(minutes=1)

# 23.12.2026: коли рядок у зведенні все ж потрібен (на 21:00 не полагодилось само)
QUIET_MAX_BLOCKS = int(os.getenv("KLEINANZEIGEN_QUIET_MAX_BLOCKS", "5") or 5)   # (б) відмов за добу більше цього
EVENTS_KEEP = timedelta(days=8)   # тиждень для «почастішали» + запас

_lock = threading.Lock()
_state = {"level": 0, "calm": 0, "next_run_at": None, "failing_since": None, "run": {}}
_events: List[tuple] = []         # (час, "blocked" | "proxy_ok" | "proxy_failed" | "run_ok" | "run_fail")
_last_run_kind: Optional[str] = None   # що востаннє записано про обхід (run_ok пишемо лише після run_fail)
_loaded = False                   # події з файлу підтягуються один раз, при першому зверненні
_dirty = False                    # у файлі є старе чи биті рядки — при наступному записі переписати


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _events_path() -> str:
    return os.getenv("KLEINANZEIGEN_EVENTS_PATH") or os.path.join("config", "kleinanzeigen_events.jsonl")


def _load_locked() -> None:
    """Підтягнути події з файлу (під _lock). Битий рядок пропускаємо, нема файлу — нічого."""
    global _loaded, _dirty
    if _loaded:
        return
    _loaded = True
    cutoff = _now() - EVENTS_KEEP
    loaded = []
    try:
        with open(_events_path(), encoding="utf-8") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                    at = datetime.fromtimestamp(float(item["ts"]), timezone.utc)
                except Exception:
                    _dirty = True
                    continue
                if at >= cutoff:
                    loaded.append((at, str(item.get("kind", ""))))
                else:
                    _dirty = True
    except FileNotFoundError:
        return
    except Exception:
        logger.exception("Could not read the Kleinanzeigen events file")
        return
    _events[:0] = loaded


def _save_locked(append: Optional[tuple] = None) -> None:
    """Дописати одну подію або (append=None) переписати файл тим, що лишилось після чистки."""
    path = _events_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if append is not None:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": append[0].timestamp(), "kind": append[1]}) + "\n")
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for at, kind in _events:
                fh.write(json.dumps({"ts": at.timestamp(), "kind": kind}) + "\n")
        os.replace(tmp, path)
    except Exception:
        logger.exception("Could not write the Kleinanzeigen events file")


def reset(reload: bool = False) -> None:
    """Для тестів. reload=True — наступне звернення знову прочитає файл (як після перезапуску)."""
    global _loaded, _last_run_kind
    with _lock:
        _state.update(level=0, calm=0, next_run_at=None, failing_since=None, run={})
        _events.clear()
        _loaded = not reload
        _last_run_kind = None


def level() -> int:
    return _state["level"]


def interval_minutes(base_seconds: int) -> int:
    return base_seconds * (_state["level"] + 1) // 60


def _event(kind: str, at: Optional[datetime] = None) -> None:
    with _lock:
        _load_locked()
        item = (at or _now(), kind)
        _events.append(item)
        cutoff = _now() - EVENTS_KEEP
        trimmed = False
        while _events and _events[0][0] < cutoff:
            _events.pop(0)
            trimmed = True
        global _dirty
        _save_locked(None if trimmed or _dirty else item)
        _dirty = False


def begin_run(now: Optional[datetime] = None) -> bool:
    """False — інтервал зараз подовжений, цей запуск пропускаємо."""
    now = now or _now()
    with _lock:
        if _state["next_run_at"] and now < _state["next_run_at"]:
            return False
        _state["run"] = {"blocked": False, "via_proxy": False}
    return True


def is_block(exc: BaseException) -> bool:
    return getattr(getattr(exc, "response", None), "status_code", None) in BLOCK_CODES


def _status(response) -> int:
    return getattr(response, "status_code", 200) or 200


def _proxied(url: str, **kwargs):
    kwargs["proxies"] = {"http": PROXY, "https": PROXY}
    try:
        response = requests.get(url, **kwargs)
    except requests.RequestException:
        _event("proxy_failed")
        raise
    _event("proxy_failed" if _status(response) in BLOCK_CODES else "proxy_ok")
    return response


def get(url: str, **kwargs):
    """requests.get з реакцією на відмову. Викликач сам робить raise_for_status()."""
    run = _state["run"]
    if run.get("via_proxy") and PROXY:
        return _proxied(url, **kwargs)
    response = requests.get(url, **kwargs)
    if _status(response) not in BLOCK_CODES:
        return response
    run["blocked"] = True
    _event("blocked")
    time.sleep(RETRY_AFTER_SECONDS)
    response = requests.get(url, **kwargs)
    if _status(response) not in BLOCK_CODES or not PROXY:
        return response
    run["via_proxy"] = True
    return _proxied(url, **kwargs)


def end_run(ok: bool, base_seconds: int, now: Optional[datetime] = None) -> None:
    now = now or _now()
    with _lock:
        if _state["run"].get("blocked"):
            _state["level"] = min(_state["level"] + 1, MAX_LEVEL)
            _state["calm"] = 0
        else:
            _state["calm"] += 1
            if _state["level"] and _state["calm"] >= CALM_RUNS_TO_STEP_DOWN:
                _state["level"] -= 1
                _state["calm"] = 0
        step = timedelta(seconds=base_seconds * (_state["level"] + 1))
        _state["next_run_at"] = now + step - _SLACK if _state["level"] else None
        if ok:
            _state["failing_since"] = None
        elif _state["failing_since"] is None:
            _state["failing_since"] = now
    # 24.12.2026 (перевірка): failing_since жив лише в пам'яті — після перезапуску «вдалого обходу нема 2 год»
    # рахувалось заново і зведення мовчало. Тепер кожен невдалий обхід і перший вдалий після них — у файл.
    global _last_run_kind
    kind = "run_ok" if ok else "run_fail"
    if kind == "run_fail" or _last_run_kind != "run_ok":
        _event(kind, now)
    _last_run_kind = kind


def _failing_since_file() -> Optional[datetime]:
    """Початок поточної смуги невдалих обходів за файлом (переживає перезапуск). None — останній обхід вдалий."""
    with _lock:
        _load_locked()
        runs = sorted((at, kind) for at, kind in _events if kind in ("run_ok", "run_fail"))
    start = None
    for at, kind in runs:
        if kind == "run_ok":
            start = None
        elif start is None:
            start = at
    return start


def failing_since() -> Optional[datetime]:
    """Найраніше з пам'яті та файлу: після перезапуску смуга невдач не обнуляється."""
    if _state["failing_since"] is None and _last_run_kind == "run_ok":
        return None
    known = [x for x in (_state["failing_since"], _failing_since_file()) if x is not None]
    return min(known) if known else None


def failing_too_long(now: Optional[datetime] = None) -> bool:
    since = failing_since()
    return since is not None and (now or _now()) - since >= ALERT_AFTER


def broken_reasons(blocked: int, failed: int, now: Optional[datetime] = None) -> List[str]:
    """Чому рядок потрібен (на момент зведення не полагодилось само). Порожньо — мовчимо.

    (а) запасний шлях через проксі ПК хоч раз не пройшов; (б) відмов за добу більше QUIET_MAX_BLOCKS;
    (в) крок на максимумі (60 хв); (г) вдалого обходу не було довше ALERT_AFTER і обхід досі не пройшов.
    """
    reasons = []
    if failed:
        reasons.append(f"через прокси ПК не прошло {failed}")
    if blocked > QUIET_MAX_BLOCKS:
        reasons.append(f"отказов за сутки {blocked} (больше {QUIET_MAX_BLOCKS})")
    if _state["level"] >= MAX_LEVEL:
        reasons.append("шаг обхода на максимуме")
    since = failing_since()
    if failing_too_long(now):
        reasons.append(f"удачного обхода нет с {since.astimezone(_BERLIN).strftime('%d.%m %H:%M')}")
    elif since is not None and blocked and not PROXY:
        # (д) запасного шляху нема, а обхід досі не проходить — само не полагодиться
        reasons.append("обход сейчас не проходит, а прокси ПК не настроен (KLEINANZEIGEN_PROXY пуст)")
    return reasons


def _quiet_on() -> bool:
    try:
        from user_jobs import evening_quiet  # noqa: PLC0415

        return evening_quiet.enabled()
    except Exception:
        return True


def summary_lines(since: datetime, until: datetime, base_seconds: int, now: Optional[datetime] = None) -> List[str]:
    """Рядки для вечірнього зведення.

    З 23.12.2026 (QUIET_RULES=1, за замовчуванням): порожньо, якщо бот упорався сам — крок звичайний або
    підріс, проксі не підводив, відмов не більше порогу, обходи проходять. Тоді лише журнал і журнал тиші.
    QUIET_RULES=0 — як було: рядок за будь-якої відмови чи подовженого кроку.
    """
    def aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    since, until = aware(since), aware(until)
    with _lock:
        _load_locked()
        kinds = [kind for at, kind in _events if since <= at < until]
    blocked, ok, failed = kinds.count("blocked"), kinds.count("proxy_ok"), kinds.count("proxy_failed")
    if not (blocked or ok or failed) and not _state["level"] and not failing_too_long(now):
        return []
    step = interval_minutes(base_seconds)
    if not _quiet_on():
        line = f"🚫 Kleinanzeigen: відмов 403/429 — <b>{blocked}</b>"
        if ok or failed:
            line += f", через проксі ПК пройшло {ok}" + (f", не пройшло {failed}" if failed else "")
        line += f"; інтервал зараз {step} хв"
        return [line]
    reasons = broken_reasons(blocked, failed, now)
    if not reasons:
        logger.info("Kleinanzeigen за сутки: отказов %s, через прокси прошло %s, шаг %s мин — прошло само, в сводку не пишем",
                    blocked, ok, step)
        if blocked:
            try:
                from user_jobs import evening_quiet  # noqa: PLC0415

                evening_quiet.note_healed_day("kleinanzeigen", "Kleinanzeigen: отказы 403/429", until, blocked)
            except Exception:
                logger.exception("Could not note the quiet Kleinanzeigen day")
        return []
    line = (f"🚫 Kleinanzeigen: {'; '.join(reasons)}. За сутки отказов 403/429: {blocked}, через прокси прошло {ok}; "
            f"шаг сейчас {step} мин. Бот сам: пауза и повтор, потом прокси ПК, реже обход")
    return [line]
