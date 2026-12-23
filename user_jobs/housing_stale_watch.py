"""Сторож застиглих джерел житла (23.12.2026).

Мониторинг жилья платный, а молчащий источник никто не замечал: ImmoScout24
по Бранденбургу не обходился с 16.12 (429 по замыслу без тревоги), Immowelt
держится на Chrome домашнего ПК. Теперь раз в день, перед вечерней сводкой
21:00, по каждому источнику (и региону ImmoScout24) проверяется:

* нет ни одного успешного обхода дольше `HOUSING_STALE_HOURS` (24 ч);
* новых объявлений за сутки меньше `HOUSING_STALE_DROP_SHARE` (20 %) от обычного:
  медиана тех же суток недели за 4 недели (у inberlinwohnen в выходные ноль —
  сравнение с прошлыми буднями давало бы ложную тревогу); источники, где
  обычно меньше `HOUSING_STALE_MIN_MEDIAN` (5) новых в сутки, по этому правилу
  не проверяются — там ноль за день это рынок, а не поломка.

Найденное — одна строка на источник в копилку `admin_digest` (раз в сутки,
мгновенно ничего). Время последнего успеха копится в небольшом файле
состояния: таблицы статусов помнят только последний обход, а между «ok» и
ошибкой он может смениться не один раз в час.
"""

import json
import logging
import os
import statistics
import threading
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Callable, Dict, List, Optional

import pytz

from user_jobs import admin_digest

logger = logging.getLogger(__name__)

BERLIN = pytz.timezone("Europe/Berlin")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


ENABLED = os.getenv("HOUSING_STALE_WATCH", "1") == "1"
STALE_HOURS = _env_float("HOUSING_STALE_HOURS", 24)
DROP_SHARE = _env_float("HOUSING_STALE_DROP_SHARE", 0.2)
MIN_MEDIAN = _env_float("HOUSING_STALE_MIN_MEDIAN", 5)
WEEKS = 4
SAMPLE_INTERVAL_SECONDS = 30 * 60
# За 10 минут до вечерней сводки (housing_monitor.FILTER_SUMMARY_TIME = 21:00).
CHECK_TIME = dtime(20, 50, tzinfo=BERLIN)

IMMOWELT_HINT = "проверь, включён ли ПК, открыт ли Chrome с расширением и работает ли приёмник 18765"

# ключ, подпись, таблица статуса, ключ строки статуса, таблица объявлений, условие на объявления
GENERIC = [
    ("propotsdam", "ProPotsdam", "propotsdam_status", "global", "propotsdam_listing", ""),
    ("kleinanzeigen", "Kleinanzeigen", "kleinanzeigen_status", "global", "kleinanzeigen_listing", ""),
    ("inberlin", "inberlinwohnen", "inberlin_status", "global", "inberlin_listing", ""),
    ("ohnemakler", "ohne-makler.net", "ohnemakler_status", "global", "ohnemakler_listing", ""),
    ("vonovia", "Vonovia", "vonovia_status", "global", "vonovia_listing", ""),
    ("locals", "locals®", "locals_status", "global", "locals_listing", ""),
    ("karlmarx", "Karl Marx", "karlmarx_status", "global", "karlmarx_listing", ""),
    ("regiomakler", "ImmoTeam/alpha", "regiomakler_status", "global", "regiomakler_listing", ""),
    ("schoba", "SCHOBA", "schoba_status", "global", "schoba_listing", ""),
    ("semmelhaack", "SEMMELHAACK", "semmelhaack_status", "global", "semmelhaack_listing", ""),
]
IMMOSCOUT_REGION_LABELS = {"potsdam": "Потсдам", "berlin": "Берлин", "brandenburg": "Бранденбург"}

_lock = threading.Lock()


def _state_path() -> str:
    return os.getenv("HOUSING_STALE_STATE") or os.path.join("config", "housing_stale_watch.json")


def _load() -> dict:
    try:
        with open(_state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    try:
        path = _state_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        logger.exception("Could not save the stale-source state")


def _dt(value) -> Optional[datetime]:
    """Наивное UTC из datetime, строки SQLite или ISO с «Z»."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone(pytz.utc).replace(tzinfo=None)
    text = str(value).strip().replace("Z", "")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(pytz.utc).replace(tzinfo=None)
    return parsed


def _berlin(value: datetime) -> datetime:
    return pytz.utc.localize(value).astimezone(BERLIN)


def _age_text(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 48:
        return f"{int(hours)} ч"
    return f"{int(hours // 24)} дн."


# --- чтение базы ------------------------------------------------------------------

def _session():
    from database import DBSession

    return DBSession()


def _status_row(table: str, key: str) -> Optional[dict]:
    from sqlalchemy import text as sql

    session = _session()
    try:
        row = session.execute(
            sql(f"SELECT last_checked_at, last_status, last_error FROM {table} WHERE key = :key"), {"key": key},
        ).first()
    except Exception:
        logger.exception("Could not read %s/%s", table, key)
        return None
    finally:
        session.close()
    if row is None:
        return None
    return {"at": _dt(row[0]), "status": row[1] or "", "error": row[2] or ""}


def _first_seen_since(table: str, where: str, since: datetime) -> List[datetime]:
    from sqlalchemy import text as sql

    clause = f" AND ({where})" if where else ""
    session = _session()
    try:
        rows = session.execute(
            sql(f"SELECT first_seen_at FROM {table} WHERE first_seen_at >= :since{clause}"),
            {"since": since.strftime("%Y-%m-%d %H:%M:%S")},
        ).fetchall()
    except Exception:
        logger.exception("Could not count new listings in %s", table)
        return []
    finally:
        session.close()
    return [d for d in (_dt(r[0]) for r in rows) if d is not None]


def _immoscout_sources() -> List[dict]:
    from user_jobs import immoscout_monitor as im

    if not im.CHECK_ENABLED:
        return []
    out = [{
        "key": "immoscout:potsdam", "label": "ImmoScout24 · Потсдам", "ok_rows": [("immoscout_status", "ok:potsdam")],
        "status": ("immoscout_status", "global"), "table": "immoscout_listing",
        "where": "region = 'potsdam' OR region IS NULL", "pause_kind": "potsdam",
    }]
    for region in im.REGIONS:
        out.append({
            "key": f"immoscout:{region}", "label": f"ImmoScout24 · {IMMOSCOUT_REGION_LABELS.get(region, region)}",
            "ok_rows": [("immoscout_status", f"ok:{region}")], "status": ("immoscout_status", f"region:{region}"),
            "table": "immoscout_listing", "where": f"region = '{region}'", "pause_kind": region,
        })
    return out


def sources() -> List[dict]:
    out = [{
        "key": key, "label": label, "ok_rows": [], "status": (table, row_key), "table": listing, "where": where,
    } for key, label, table, row_key, listing, where in GENERIC]
    try:
        out += _immoscout_sources()
    except Exception:
        logger.exception("Could not list ImmoScout24 regions")
    out.append({
        "key": "immowelt", "label": "Immowelt", "ok_rows": [], "status": None,
        "table": "immowelt_listing", "where": "", "hint": IMMOWELT_HINT,
    })
    return out


def _immowelt_status() -> Optional[dict]:
    """`/api/status` приёмника check-Wohnung на ПК (через туннель). None — не ответил."""
    try:
        from user_handlers import housing_monitor

        status = housing_monitor._request("GET", "/api/status", timeout=10)
        return status if isinstance(status, dict) else None
    except Exception as exc:
        logger.info("Stale watch: Immowelt receiver did not answer: %s", str(exc)[:120])
        return None


# --- решение ----------------------------------------------------------------------

def _observe(src: dict, state: dict, now: datetime, immowelt: Callable[[], Optional[dict]]) -> dict:
    """Последний успех источника (с учётом прошлых наблюдений) и последняя причина."""
    key = src["key"]
    last_ok = _dt(state.setdefault("last_ok", {}).get(key))
    reason = ""
    disabled = False
    if key == "immowelt":
        status = immowelt()
        state.setdefault("reachable", {})[key] = status is not None
        if status is None:
            reason = "приёмник на ПК не ответил"
        else:
            if str(status.get("immowelt_last_status") or "") == "ok" or status.get("immowelt_last_check_at"):
                seen = _dt(status.get("immowelt_last_check_at"))
                if seen and (last_ok is None or seen > last_ok):
                    last_ok = seen
            reason = str(status.get("immowelt_last_error") or status.get("immowelt_last_skip_reason") or "")
    else:
        for table, row_key in src.get("ok_rows") or []:
            row = _status_row(table, row_key)
            if row and row["at"] and (last_ok is None or row["at"] > last_ok):
                last_ok = row["at"]
        if src.get("status"):
            row = _status_row(*src["status"])
            if row:
                if row["status"] == "disabled":
                    disabled = True
                elif row["status"] == "ok" and row["at"] and (last_ok is None or row["at"] > last_ok):
                    last_ok = row["at"]
                elif row["status"] != "ok":
                    reason = row["error"] or row["status"]
        if src.get("pause_kind"):
            try:
                from user_jobs import immoscout_monitor as im

                until = im.paused_until(src["pause_kind"])
                if until is not None:
                    reason = (reason + "; " if reason else "") + f"пауза после 429 до {_berlin(until):%d.%m %H:%M}"
            except Exception:
                logger.exception("Could not read the ImmoScout24 pause")
    first = state.setdefault("first_watch", {})
    if key not in first:
        first[key] = now.isoformat()
    if last_ok is not None:
        state["last_ok"][key] = last_ok.isoformat()
    return {"last_ok": last_ok, "reason": reason, "disabled": disabled, "watch_since": _dt(first[key])}


def _drop(src: dict, now: datetime) -> Optional[dict]:
    """Новых за сутки против медианы тех же суток недели за WEEKS недель."""
    if not src.get("table"):
        return None
    seen = _first_seen_since(src["table"], src.get("where", ""), now - timedelta(days=7 * WEEKS + 1))
    if not seen:
        return {"today": 0, "usual": 0.0}

    def window(start: datetime) -> int:
        return sum(1 for d in seen if start <= d < start + timedelta(days=1))

    today = window(now - timedelta(days=1))
    usual = statistics.median(window(now - timedelta(days=1 + 7 * k)) for k in range(1, WEEKS + 1))
    return {"today": today, "usual": float(usual)}


def check(now: Optional[datetime] = None, decide: bool = True,
          immowelt: Callable[[], Optional[dict]] = None) -> List[dict]:
    """Обновить наблюдения; с `decide` — найти застывшие и положить строки в сводку.

    Возвращает найденное: [{"key", "kind": "stale"|"drop", "text"}]."""
    if not ENABLED:
        return []
    now = now or datetime.utcnow()
    immowelt = immowelt or _immowelt_status
    found: List[dict] = []
    with _lock:
        state = _load()
        current = []
        today = _berlin(now).strftime("%Y-%m-%d")
        alerted = state.setdefault("alerted", {})
        for src in sources():
            try:
                obs = _observe(src, state, now, immowelt)
                if obs["disabled"] or not decide:
                    continue
                hint = src.get("hint")
                text = ""
                since = obs["last_ok"] or obs["watch_since"]
                if since is not None and now - since > timedelta(hours=STALE_HOURS):
                    when = f"последний {_berlin(obs['last_ok']):%d.%m %H:%M}" if obs["last_ok"] else "с начала наблюдения ни одного"
                    text = f"🟡 {src['label']}: нет успешного обхода {_age_text(now - since)} ({when})"
                    reason = obs["reason"]
                    if hint:
                        reason = f"{reason}; {hint}" if reason else hint
                    if reason:
                        text += f"\nПричина: {reason[:200]}"
                    kind = "stale"
                else:
                    drop = _drop(src, now)
                    if drop and drop["usual"] >= MIN_MEDIAN and drop["today"] < DROP_SHARE * drop["usual"]:
                        text = (f"🟡 {src['label']}: за сутки новых {drop['today']}, обычно около "
                                f"{int(round(drop['usual']))} (тот же день недели, медиана за {WEEKS} нед.)")
                        if hint:
                            text += f"\nПричина: возможно, обход не идёт; {hint}"
                        kind = "drop"
                if not text:
                    continue
                current.append(src["key"])
                found.append({"key": src["key"], "kind": kind, "text": text})
                if alerted.get(src["key"]) == today:
                    continue
                if admin_digest.queue(f"stale:{src['key']}", text, kind="warn"):
                    alerted[src["key"]] = today
            except Exception:
                logger.exception("Stale watch failed for %s", src.get("key"))
        if decide:
            state["current"] = current
        _save(state)
    if decide:
        logger.info("Stale watch: %s", ", ".join(f"{f['key']}={f['kind']}" for f in found) or "all fresh")
    return found


def still_stale(source: str) -> Optional[bool]:
    """Для admin_digest: «stale:<ключ>» ещё застывший на последней проверке?"""
    key = source.split(":", 1)[1] if source.startswith("stale:") else source
    state = _load()
    if "current" not in state:
        return None
    return key in (state.get("current") or [])


def sample_job(context) -> None:
    """Раз в 30 минут: запомнить последний успех каждого источника (без решений)."""
    try:
        check(decide=False)
    except Exception:
        logger.exception("Stale watch sample failed")


def daily_job(context) -> None:
    """Перед вечерней сводкой: застывшие источники — строкой в копилку."""
    try:
        check(decide=True)
    except Exception:
        logger.exception("Stale watch failed")
