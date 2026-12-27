"""Правила тишины вечерней сводки 21:00 (23.12.2026).

Повод: 23.12 Артём молча переслал строку «Kleinanzeigen: відмов 403/429 — 1; інтервал зараз 20 хв»:
бот сам растянул шаг и вернул, делать нечего. Его правило: в сводке только то, что требует его
(«Требует тебя») или сломалось и НЕ починилось само («Сломано»). Опись и правила:
C:\\opt\\scheduled\\lichnoe-2312\\6-digest.md.

Что здесь:
- daily_job — сводка 21:00 вместо daily_filter_summary_job, когда QUIET_RULES=1 (по умолчанию).
  QUIET_RULES=0 — всё как было (старый код не тронут);
- журнал тишины config/quiet_log.jsonl: всё, что замолчало («прошло само», «для сведения»), пишется
  туда и в журнал контейнера. Если «прошло само» у источника за 7 дней случилось в QUIET_SURGE_FACTOR раз
  чаще обычного (среднее за 4 недели до этого) и не меньше QUIET_SURGE_MIN — одна строка «участились»;
- раз в неделю (QUIET_WEEKLY_DAY, воскресенье) блок «За неделю»: короткие счётчики для сведения;
- строки «Требует тебя» и «Сломано» уходят ещё и в общий ящик (user_jobs/digest_inbox), если он включён;
- строка автоответов (kb_auto.digest_item, 24.12.2026): первые 14 дней режима auto — каждый вечер
  в блоке «Для сведения», убрали ответ бота или автопауза — «Требует тебя», дальше — раз в неделю;
- строка «Оплаты» (pay_autocheck.digest_item, 24.12.2026) по тому же образцу: режим off — нет строки;
  чеки ждут владельца — «Требует тебя»; первые 7 вечеров shadow/auto — «Для сведения»; дальше — раз в неделю.

Ничего не шлёт само, кроме сводки в daily_job. Сигнатура admin_digest.queue не меняется.
"""

import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
BERLIN = ZoneInfo("Europe/Berlin")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return float(default)


def enabled() -> bool:
    return (os.getenv("QUIET_RULES", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


SURGE_FACTOR = _env_num("QUIET_SURGE_FACTOR", 3)          # «участились»: во столько раз чаще обычного
SURGE_MIN = int(_env_num("QUIET_SURGE_MIN", 5))           # и не меньше стольких за 7 дней
SURGE_COOLDOWN = 7 * 86400                                # одна строка «участились» на источник раз в 7 дней
# ИИ не ответил (27.12.2026): был удачный ответ после последнего сбоя — прошло само, не «Сломано»;
# не было — «Сломано», если сбоев от AI_MIN за сутки или последний удачный ответ старше AI_STALE_HOURS
AI_MIN = int(_env_num("QUIET_AI_MIN", 10))                # прошло само, но сбоев столько — строка «Для сведения»
AI_STALE_HOURS = _env_num("QUIET_AI_STALE_HOURS", 2)
SLOW_MIN = int(_env_num("QUIET_SLOW_MIN", 5))             # медленных поисков за сутки для отдельного сообщения 21:05
LEAVE_FACTOR = _env_num("QUIET_LEAVE_FACTOR", 3)          # блокировок за сутки больше среднего за 4 недели во столько раз
LEAVE_MIN = int(_env_num("QUIET_LEAVE_MIN", 5))           # …и не меньше
WEEKLY_DAY = int(_env_num("QUIET_WEEKLY_DAY", 6))         # 0 = понедельник … 6 = воскресенье (по Берлину)
FAQ_STALE_WEEKS = int(_env_num("QUIET_FAQ_STALE_WEEKS", 3))
AD_SHADOW_WEEK_MIN = int(_env_num("QUIET_AD_SHADOW_WEEK_MIN", 3))
LOG_KEEP_DAYS = 35
MAX_CHARS = 3900
SHOWN_NAMES = 5

_lock = threading.Lock()


# --------------------------------------------------------------------------- журнал тишины

def _log_path() -> str:
    return os.getenv("QUIET_LOG_PATH") or os.path.join("config", "quiet_log.jsonl")


def _state_path() -> str:
    return _log_path() + ".state.json"


def _now() -> float:
    return time.time()


def _read_log() -> List[dict]:
    out = []
    try:
        with open(_log_path(), encoding="utf-8") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                    float(item["ts"])
                    str(item["source"])
                except Exception:
                    continue
                out.append(item)
    except FileNotFoundError:
        return []
    except Exception:
        logger.exception("Could not read the quiet log")
    return out


def _write_log(items: List[dict]) -> None:
    path = _log_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def note(source: str, kind: str, title: str, n: int = 1, day: Optional[str] = None, **extra) -> None:
    """Записать замолчавшее событие. kind: healed (прошло само) или info (для сведения)."""
    item = {"ts": _now(), "source": source, "kind": kind, "title": (title or "")[:160], "n": int(n)}
    if day:
        item["day"] = day
    item.update({k: v for k, v in extra.items() if isinstance(v, (str, int, float, bool))})
    logger.info("Тишина: %s %s ×%s — %s (в сводку не пишем)", kind, source, n, title)
    try:
        with _lock:
            items = _read_log()
            if day and any(i.get("source") == source and i.get("day") == day for i in items):
                return
            cutoff = item["ts"] - LOG_KEEP_DAYS * 86400
            items = [i for i in items if float(i["ts"]) >= cutoff] + [item]
            _write_log(items)
    except Exception:
        logger.exception("Could not write the quiet log")


def note_healed(source: str, title: str, n: int = 1) -> None:
    note(source, "healed", title, n)


def note_healed_day(source: str, title: str, until: datetime, n: int = 1) -> None:
    """Один «тихий день» источника (повторный вызов за тот же день по Берлину ничего не добавит)."""
    at = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    note(source, "healed", title, 1, day=at.astimezone(BERLIN).strftime("%Y-%m-%d"), events=int(n))


def info_instead_of_message(source: str, title: str, **extra) -> bool:
    """Для мгновенных «для сведения» (запись через бота, опрос): True — не слать, записано в журнал тишины."""
    if not enabled():
        return False
    note(source, "info", title, 1, **extra)
    return True


def _state() -> dict:
    try:
        with open(_state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(data: dict) -> None:
    try:
        tmp = _state_path() + ".tmp"
        os.makedirs(os.path.dirname(tmp) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, _state_path())
    except Exception:
        logger.exception("Could not save the quiet log state")


def surge_lines(now: Optional[float] = None) -> List[dict]:
    """«Участились»: прошло-само за 7 дней ≥ SURGE_MIN и ≥ SURGE_FACTOR × среднее за неделю из 4 предыдущих."""
    now = now or _now()
    week, month = now - 7 * 86400, now - LOG_KEEP_DAYS * 86400
    recent: Dict[str, int] = {}
    before: Dict[str, int] = {}
    titles: Dict[str, str] = {}
    for item in _read_log():
        if item.get("kind") != "healed":
            continue
        ts, source, n = float(item["ts"]), item["source"], int(item.get("n", 1) or 1)
        if ts > now:
            continue
        if ts >= week:
            recent[source] = recent.get(source, 0) + n
            titles[source] = item.get("title") or source
        elif ts >= month:
            before[source] = before.get(source, 0) + n
    reported = _state().get("surge", {})
    out = []
    for source, count in sorted(recent.items()):
        usual = before.get(source, 0) / 4.0
        if count < SURGE_MIN or count < SURGE_FACTOR * usual:
            continue
        if now - float(reported.get(source, 0) or 0) < SURGE_COOLDOWN:
            continue
        usual_txt = f"обычно около {usual:.0f} в неделю" if usual >= 1 else "раньше почти не было"
        out.append({
            "key": f"surge:{source}", "kind": "broken", "source_key": source,
            "text": f"📈 Участились сбои, хотя каждый прошёл сам: {html.escape(titles[source])} — {count} за 7 дней ({usual_txt})",
        })
    return out


def mark_surge_reported(lines: List[dict], now: Optional[float] = None) -> None:
    if not lines:
        return
    data = _state()
    surge = data.get("surge", {}) if isinstance(data.get("surge"), dict) else {}
    for line in lines:
        surge[line["source_key"]] = now or _now()
    data["surge"] = surge
    _save_state(data)


# --------------------------------------------------------------------------- ошибки служб (копилка admin_digest)

def _dm(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(BERLIN).strftime("%d.%m %H:%M")


def _broken_line(g: dict) -> str:
    mark = "🟡" if g.get("kind") == "warn" else "⚠️"
    head = f"{mark} {html.escape(g['title'])}"
    if g["n"] > 1:
        head += f" ×{g['n']}"
    head += f" · с {_dm(g['first'])}"
    if g.get("detail"):
        head += "\n   " + html.escape(g["detail"])
    return head


_AUDIT_COUNT = re.compile(r"(\d+)</b>")
_HREF = re.compile(r'<a href="(https://[^"]+)"')


def _audit_line(g: dict) -> str:
    body = g.get("body") or ""
    m = _AUDIT_COUNT.search(body)
    count = m.group(1) if m else "?"
    link = _HREF.search(body)
    line = f"🩺 Самопроверка рассылки: подозрительных объявлений {count} (ошибка разбора площадки)"
    if link:
        line += f' · <a href="{link.group(1)}">пример</a>'
    return line


def _ai_last_ok() -> float:
    """Последний удачный ответ модели из любого пути (ai_mark, файл); 0 — ни одного не отмечено.

    24.12.2026 (проверка): раньше при 0 бралось время запуска бота — после вечернего перезапуска модель,
    молчавшая весь день, выглядела «свежей», и редкие ошибки ИИ молчали. Время запуска — не ответ модели.
    27.12.2026: отметка health_beat знает только ответы людям в этом процессе; ai_mark — ещё справочник
    (kb_builder), слова поиска, письма, автообучение FAQ и время до перезапуска."""
    known = [0.0]
    try:
        from user_jobs import health_beat  # noqa: PLC0415

        known.append(float(health_beat.snapshot().get("ai", {}).get("last_ok") or 0))
    except Exception:
        logger.exception("Could not read the health beat")
    try:
        from user_jobs import ai_mark  # noqa: PLC0415

        known.append(ai_mark.last_ok())
    except Exception:
        logger.exception("Could not read the AI answer mark")
    return max(known)


def _ai_part(groups: List[dict], now: float) -> Tuple[Optional[dict], Optional[tuple]]:
    """(строка сводки или None, запись «прошло само» или None) по сбоям ИИ-модели за сутки."""
    total = sum(g["n"] for g in groups)
    first, last_err = min(g["first"] for g in groups), max(g["last"] for g in groups)
    last_ok = _ai_last_ok()
    passed = ("ai", "ИИ-модель не ответила (шлюз)", total)
    if last_ok > last_err:
        if total < AI_MIN:
            return None, passed
        when = _dm(first) if total == 1 else f"с {_dm(first)} до {_dm(last_err)}"
        return {"key": "ai", "kind": "info", "since": first,
                "text": f"🟡 ИИ-модель не ответила ×{total} ({when}), прошло само: "
                        f"после этого отвечала, последний раз {_dm(last_ok)}"}, passed
    if total < AI_MIN and last_ok and now - last_ok <= AI_STALE_HOURS * 3600:
        return None, passed   # единичный сбой только что, незадолго до него модель отвечала
    text = f"🟡 ИИ-модель не ответила ×{total} за сутки · с {_dm(first)}"
    text += f"\n   после последнего сбоя ({_dm(last_err)}) удачных ответов не было"
    if last_ok:
        text += f", последний удачный ответ модели {_dm(last_ok)}"
    return {"key": "ai", "kind": "broken", "text": text, "since": first}, None


def errors_part(now: Optional[float] = None) -> Tuple[List[dict], float, List[tuple]]:
    """Строки из копилки, метка «до какого события» и список замолчавших (записать после доставки).

    Строки — «Сломано»; kind "info" (много сбоев ИИ, но прошло само) collect кладёт в «Для сведения»."""
    from user_jobs import admin_digest  # noqa: PLC0415

    now = now or _now()
    events = admin_digest.pending()
    if not events:
        return [], 0.0, []
    upto = float(events[-1]["ts"])
    broken: List[dict] = []
    quiet: List[tuple] = []
    ai_groups = []
    for g in admin_digest._group(events):
        if g["source"].startswith("ai:"):
            ai_groups.append(g)
            continue
        state = admin_digest._still_failing(g["source"])
        if state is False:
            quiet.append((g["source"], g["title"] or g["source"], g["n"]))
            continue
        if g["source"] == "send_audit":
            broken.append({"key": "send_audit", "kind": "broken", "text": _audit_line(g), "since": g["first"]})
            continue
        broken.append({"key": g["source"], "kind": "broken", "text": _broken_line(g), "since": g["first"]})
    if ai_groups:
        line, passed = _ai_part(ai_groups, now)
        if line:
            broken.append(line)
        if passed:
            quiet.append(passed)
    return broken, upto, quiet


# --------------------------------------------------------------------------- уходы и доступ

def _paid_active(user_id: int, now_utc: datetime) -> bool:
    from database import DBSession, HousingAccessUser  # noqa: PLC0415

    session = DBSession()
    try:
        row = session.query(HousingAccessUser).filter(HousingAccessUser.user_id == int(user_id)).first()
        if not row or not row.active or row.is_trial:
            return False
        return row.expires_at is None or row.expires_at > now_utc
    except Exception:
        logger.exception("Could not check the paid access of %s", user_id)
        return False
    finally:
        session.close()


def _names(bot, items: List[dict], display_name) -> str:
    out = []
    for e in items[:SHOWN_NAMES]:
        try:
            name = display_name(bot.get_chat(e["user_id"]))
        except Exception:
            name = str(e["user_id"])
        out.append(f"{html.escape(name)} · <code>{e['user_id']}</code>")
    if len(items) > SHOWN_NAMES:
        out.append(f"…и ещё {len(items) - SHOWN_NAMES}")
    return ", ".join(out)


def _blocked_now(evs: List[dict]) -> List[dict]:
    last: Dict[int, dict] = {}
    for ev in evs:
        if ev["kind"] in ("blocked", "unblocked"):
            last[ev["user_id"]] = ev
    return [e for e in last.values() if e["kind"] == "blocked"]


def leave_part(bot, since: datetime, until: datetime, display_name) -> Tuple[List[dict], List[dict]]:
    """(need, broken): платный подписчик заблокировал бота; всплеск блокировок; раздел «Доступ» (просил сам)."""
    from user_handlers import housing_leave  # noqa: PLC0415

    need: List[dict] = []
    broken: List[dict] = []
    evs = housing_leave.events(since, until)
    blocked = _blocked_now(evs)
    paid = [e for e in blocked if _paid_active(e["user_id"], until)]
    if paid:
        need.append({"key": "leave:paid", "kind": "need",
                     "text": f"💸 Заблокировал бота платный подписчик: {_names(bot, paid, display_name)}"})
    if blocked:
        prior = housing_leave.events(since - timedelta(days=28), since)
        usual = sum(1 for e in prior if e["kind"] == "blocked") / 28.0
        if len(blocked) >= LEAVE_MIN and len(blocked) >= LEAVE_FACTOR * usual:
            broken.append({"key": "leave:spike", "kind": "broken",
                           "text": f"🚫 Заблокировали бота за сутки: {len(blocked)} (обычно около {usual:.1f} в день)"})
        else:
            note("leave", "info", "Заблокировали бота", len(blocked))
    access = housing_leave.access_lines(bot, evs, display_name)
    if access:
        need.append({"key": "access", "kind": "need", "text": "\n".join(access).strip()})
    return need, broken


def _failed_part(what: str) -> dict:
    """24.12.2026 (проверка): часть сводки упала — не молчим, а пишем, что её не собрали (подробности в журнале)."""
    logger.exception("Quiet digest: %s", what)
    return {"key": f"digest_failed:{what}", "kind": "broken",
            "text": f"⚠️ Сводка: не собрался раздел «{what}» (ошибка в журнале бота), проверь вручную"}


# --------------------------------------------------------------------------- неделя

def weekly_due(until: datetime) -> bool:
    at = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    return at.astimezone(BERLIN).weekday() == WEEKLY_DAY


def _count_info(source: str, since_ts: float, until_ts: float, **match) -> int:
    total = 0
    for item in _read_log():
        if item.get("kind") != "info" or item.get("source") != source:
            continue
        if not since_ts <= float(item["ts"]) < until_ts:
            continue
        if any(item.get(k) != v for k, v in match.items()):
            continue
        total += int(item.get("n", 1) or 1)
    return total


def faq_stale(now: Optional[float] = None) -> bool:
    """Последние FAQ_STALE_WEEKS еженедельных прогонов автообучения не добавили ничего.

    27.12.2026: прогон, где модель не ответила и ничего не добавлено, — не «нечего добавить», его не считаем;
    добранное ночью (faq:catchup) считается пополнением."""
    log = sorted((i for i in _read_log() if i.get("kind") == "info"), key=lambda i: float(i["ts"]))
    runs = [i for i in log if i.get("source") == "faq:learn" and (i.get("added") or not i.get("failed"))]
    tail = runs[-FAQ_STALE_WEEKS:]
    if len(tail) < FAQ_STALE_WEEKS or any(int(i.get("added", 0) or 0) for i in tail):
        return False
    return not any(i.get("source") == "faq:catchup" and int(i.get("added", 0) or 0)
                   and float(i["ts"]) >= float(tail[0]["ts"]) for i in log)


SURVEY_LABELS = {
    "found": "нашли жильё", "fine": "всё хорошо", "few": "мало квартир", "mismatch": "не те квартиры",
    "price": "дорого", "hard": "неудобно или непонятно",
}


def _survey_line(since_ts: float, until_ts: float) -> str:
    """27.12.2026: словами самих ответов. Раньше «мало квартир» и «неудобно» шли как «дорого / не подходит»."""
    counts: Dict[str, int] = {}
    for item in _read_log():
        if item.get("kind") == "info" and item.get("source") == "survey" and since_ts <= float(item["ts"]) < until_ts:
            code = str(item.get("code") or "?").split(":", 1)[0]
            counts[code] = counts.get(code, 0) + int(item.get("n", 1) or 1)
    if not counts:
        return ""
    parts = [f"{html.escape(SURVEY_LABELS.get(code, code))} {n}"
             for code, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return f"📝 Опрос: ответов {sum(counts.values())}: {', '.join(parts)}"


def weekly_part(until: datetime) -> List[dict]:
    """Блок «За неделю» (для сведения): только непустые строки."""
    since = until - timedelta(days=7)
    lines: List[str] = []
    try:
        from sqlalchemy import func  # noqa: PLC0415
        from database import DBSession, HousingFilterEvent, SlowSearch  # noqa: PLC0415

        session = DBSession()
        try:
            rows = (session.query(HousingFilterEvent.edited, func.count(HousingFilterEvent.id))
                    .filter(HousingFilterEvent.created_at >= since, HousingFilterEvent.created_at < until)
                    .group_by(HousingFilterEvent.edited).all())
            slow = (session.query(func.count(SlowSearch.id))
                    .filter(SlowSearch.created_at >= since, SlowSearch.created_at < until).scalar()) or 0
        finally:
            session.close()
        new = sum(n for edited, n in rows if not edited)
        changed = sum(n for edited, n in rows if edited)
        if new or changed:
            lines.append(f"📊 Фильтры жилья: +{new} новых, {changed} изменено")
        if slow:
            lines.append(f"🐢 Медленных поисков в чате: {slow}")
    except Exception:
        logger.exception("Weekly block: filters / slow searches")
    try:
        from user_handlers import housing_leave  # noqa: PLC0415

        evs = housing_leave.events(since, until)
        blocked = _blocked_now(evs)   # 27.12.2026: люди, а не события; кто за неделю вернулся, не считается
        stopped = {e["user_id"] for e in evs if e["kind"] == "stopped"}
        found = {e["user_id"] for e in evs if e["kind"] == "found"}
        parts = []
        if blocked:
            parts.append(f"заблокировали бота {len(blocked)}, из них с фильтрами {sum(1 for e in blocked if e['had_filters'])}")
        if stopped:
            parts.append(f"выключили мониторинг {len(stopped)}")
        if found:
            parts.append(f"нашли жильё {len(found)}")
        if parts:
            lines.append("👋 " + "; ".join(parts).capitalize())
    except Exception:
        logger.exception("Weekly block: leave events")
    try:
        from user_handlers import ad_shadow  # noqa: PLC0415

        if ad_shadow.enabled():
            con = ad_shadow._db()
            try:
                n = con.execute("SELECT COUNT(*) FROM shadow_ad WHERE ts >= ? AND ts < ?",
                                (since.strftime(ad_shadow.TS_FORMAT), until.strftime(ad_shadow.TS_FORMAT))).fetchone()[0]
            finally:
                con.close()
            if n >= AD_SHADOW_WEEK_MIN:
                lines.append(f"📢 Похожих на рекламу мимо оплаты: {n}")
    except Exception:
        logger.exception("Weekly block: ad shadow")
    s, u = since.replace(tzinfo=timezone.utc).timestamp(), until.replace(tzinfo=timezone.utc).timestamp()
    booked = _count_info("booking", s, u)
    if booked:
        lines.append(f"✅ Записались через бота: {booked}")
    survey = _survey_line(s, u)
    if survey:
        lines.append(survey)
    if faq_stale(u):
        lines.append(f"🤖 FAQ не пополнялся {FAQ_STALE_WEEKS} недели подряд")
    return [{"key": f"week:{i}", "kind": "week", "text": line} for i, line in enumerate(lines)]


# --------------------------------------------------------------------------- 21:05 медленные поиски

def slow_is_broken(since: datetime, until: datetime) -> bool:
    """Отдельное сообщение о медленных поисках — только если их много или есть оборвавшиеся без ответа."""
    from database import DBSession, SlowSearch  # noqa: PLC0415

    session = DBSession()
    try:
        rows = [r.seconds for r in session.query(SlowSearch)
                .filter(SlowSearch.created_at >= since, SlowSearch.created_at < until).all()]
    finally:
        session.close()
    if not rows:
        return False
    if len(rows) >= SLOW_MIN or any(s is None for s in rows):
        return True
    note("slow_search", "info", "Медленные поиски в чате", len(rows))
    return False


# --------------------------------------------------------------------------- сборка и отправка 21:00

def render(need: List[dict], broken: List[dict], week: List[dict], until: datetime, days: int = 1) -> str:
    at = until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    head = f"🌙 <b>Потсдамбот · {at.astimezone(BERLIN).strftime('%d.%m')}</b>"
    if days > 1:
        head += f" (за {days} дн.: предыдущая сводка не дошла)"
    out = [head]
    info = [i for i in week if i.get("kind") == "info"]
    week = [i for i in week if i.get("kind") != "info"]
    for title, items in (("Требует тебя", need), ("Сломано", broken), ("Для сведения", info), ("За неделю", week)):
        if items:
            out += ["", f"<b>{title}: {len(items)}</b>" if title in ("Требует тебя", "Сломано") else f"<b>{title}</b>"]
            out += [i["text"] for i in items]
    text = "\n".join(out)
    if len(text) > MAX_CHARS:
        from user_jobs import admin_digest  # noqa: PLC0415

        text = admin_digest.safe_html_cut(text, MAX_CHARS - 30) + "\n…остальное в журнале"
    return text


def _window(until: datetime) -> Tuple[datetime, int]:
    from user_jobs import admin_digest  # noqa: PLC0415

    since, days = until - timedelta(days=1), 1
    last_ok = admin_digest.last_ok_until()
    if last_ok:
        gap = until - datetime.utcfromtimestamp(last_ok)
        if gap > timedelta(days=1, hours=12):
            since = max(until - timedelta(days=3), datetime.utcfromtimestamp(last_ok))
            days = max(2, round((until - since).total_seconds() / 86400))
    return since, days


def collect(bot, since: datetime, until: datetime, now: Optional[float] = None):
    """Всё для сводки: (need, broken, week, errors_upto, quiet, surge)."""
    from user_handlers import housing_monitor as hm  # noqa: PLC0415
    from user_jobs import kleinanzeigen_block  # noqa: PLC0415

    now = now or _now()
    need: List[dict] = []
    broken: List[dict] = []
    try:
        n, b = leave_part(bot, since, until, hm._display_name)
        need += n
        broken += b
    except Exception:
        # раньше — только журнал: «💎 Доступ» (просил сам) молча пропадал вместе с уходами
        need.append(_failed_part("Доступ и уходы"))
    try:
        for line in kleinanzeigen_block.summary_lines(since, until, hm.KLEINANZEIGEN_BASE_INTERVAL):
            broken.append({"key": "kleinanzeigen", "kind": "broken", "text": line})
    except Exception:
        broken.append(_failed_part("Kleinanzeigen"))
    try:
        errors, upto, quiet = errors_part(now)
    except Exception:
        # копилку не трогаем (upto=0): события останутся до следующей сводки или до QUIET_RULES=0
        errors, upto, quiet = [_failed_part("Ошибки служб")], 0.0, []
    passed_info = [e for e in errors if e.get("kind") == "info"]
    broken += [e for e in errors if e.get("kind") != "info"]
    try:
        surge = surge_lines(now)
    except Exception:
        surge = []
        broken.append(_failed_part("Участились"))
    broken += surge
    weekly = weekly_due(until)
    week = passed_info + (weekly_part(until) if weekly else [])
    try:
        # 24.12.2026: строка автоответов (kb_auto.digest_item): первые 14 дней auto — каждый вечер «для сведения»,
        # убрали ответ или автопауза — «Требует тебя», дальше — раз в неделю; в draft/off строки нет
        from user_handlers import kb_auto  # noqa: PLC0415

        answers = kb_auto.digest_item(since, until, weekly=weekly)
    except Exception:
        answers = None
        broken.append(_failed_part("Автоответы"))
    if answers:
        if answers["kind"] == "need":
            need.append(answers)
            if answers.get("paused"):
                # та же автопауза пришла и событием answers:rollback в копилку — вторая строка в «Сломано» не нужна
                broken = [b for b in broken if b.get("key") != "answers:rollback"]
        else:
            week.append(answers)   # "week" — в блок «За неделю», "info" — отдельным блоком «Для сведения»
    try:
        # 24.12.2026: строка автопроверки чеков (pay_autocheck.digest_item): off — нет; чеки ждут владельца —
        # «Требует тебя»; первые 7 вечеров shadow/auto — «Для сведения» («принял бы X из Y»); дальше — раз в неделю
        from user_handlers import pay_autocheck  # noqa: PLC0415

        pay = pay_autocheck.digest_item(since, until, weekly=weekly)
    except Exception:
        pay = None
        broken.append(_failed_part("Оплаты"))
    if pay:
        (need if pay["kind"] == "need" else week).append(pay)
    return need, broken, week, upto, quiet, surge


ONE_CHECK_SECONDS = int(_env_num("DIGEST_ONE_CHECK_MINUTES", 45) * 60)


def _schedule_one_check(context, text: str, put_at: float) -> None:
    """24.12.2026 (проверка): режим one — свою сводку не шлём, строки в ящике. Если Inspector упал после вчерашней
    отметки, страховка «отметка старше 26 ч» сработала бы только завтра, и сегодняшний вечер пропал бы молча.
    Поэтому через ONE_CHECK_SECONDS проверяем: Inspector собрал после нас? Нет — шлём своё, как в old."""
    job_queue = getattr(context, "job_queue", None)
    if job_queue is None:
        logger.warning("Вечерняя сводка: нет job_queue, проверку сборщика не поставить — шлём своё сразу")
        _one_check_send(context.bot, text)
        return
    job_queue.run_once(_one_check, ONE_CHECK_SECONDS, context={"text": text, "put_at": put_at},
                       name="digest_one_check")


def _one_check_send(bot, text: str) -> None:
    from user_handlers import housing_monitor as hm  # noqa: PLC0415
    from user_jobs import admin_digest  # noqa: PLC0415

    ok, reason = admin_digest.send_with_retry(bot, hm.ADMIN_ID, text)
    if not ok:
        logger.error("Вечерняя сводка (страховка режима one) НЕ ушла: %s", reason)


def _one_check(context) -> None:
    from user_jobs import digest_inbox  # noqa: PLC0415

    data = context.job.context or {}
    if digest_inbox.collected_after(float(data.get("put_at") or 0)):
        logger.info("Вечерняя сводка: Inspector собрал общий ящик, своё не шлём")
        return
    logger.warning("Вечерняя сводка: Inspector не собрал ящик за %s мин, шлём свою", ONE_CHECK_SECONDS // 60)
    _one_check_send(context.bot, data.get("text") or "")


def daily_job(context) -> None:
    """Сводка 21:00 по правилам тишины. Тихий день — сообщения нет."""
    from user_handlers import housing_monitor as hm  # noqa: PLC0415
    from user_jobs import admin_digest, digest_inbox  # noqa: PLC0415

    if not hm.ADMIN_ID:
        return
    until = datetime.utcnow()
    since, days = _window(until)
    now = _now()
    need, broken, week, upto, quiet, surge = collect(context.bot, since, until, now)
    items = need + broken + week
    # общий ящик знает только need/broken/week: строку «для сведения» (автоответы, первые дни) кладём как week
    boxed = [dict(i, kind="week") if i.get("kind") == "info" else i for i in items]
    inbox_ok = digest_inbox.put(boxed, now) if digest_inbox.configured() else False
    send_old = digest_inbox.old_style_wanted(now) or not inbox_ok
    if items and send_old:
        text = render(need, broken, week, until, days)
        ok, reason = admin_digest.send_with_retry(context.bot, hm.ADMIN_ID, text)
        if not ok:
            logger.error("Вечерняя сводка НЕ ушла: %s (%s знаков)", reason, len(text))
            return
        logger.info("Вечерняя сводка ушла: требует %s, сломано %s, неделя %s, %s знаков",
                    len(need), len(broken), len(week), len(text))
    elif items:
        logger.info("Вечерняя сводка: режим one, строки в общем ящике (требует %s, сломано %s)", len(need), len(broken))
        _schedule_one_check(context, render(need, broken, week, until, days), now)
    else:
        logger.info("Вечерняя сводка: тихий день, сообщения нет")
    for source, title, n in quiet:
        if source == "ai":
            # 27.12.2026: одна ночь с 9 отказами подряд — один случай, иначе завтра «участились» в «Сломано»
            note_healed_day(source, title, until, n)
        else:
            note_healed(source, title, n)
    mark_surge_reported(surge, now)
    if upto:
        admin_digest.mark_delivered(upto)
        admin_digest.ack(upto)
    admin_digest.set_last_ok(until.replace(tzinfo=timezone.utc).timestamp())
