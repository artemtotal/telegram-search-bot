"""Копилка ошибок и предупреждений для админа: раз в сутки одним блоком.

02.12.2026, жалоба Артёма: «бот постоянно шлёт какие-то ошибки... пусть приходят
раз в день». Монитор или служба, у которой раньше было
`bot.send_message(chat_id=ADMIN_ID, ...)` о поломке, теперь вызывает
`queue(источник, текст)`. Событие дописывается в файл (переживает перезапуск
контейнера), а в 21:00 по Берлину вечерняя сводка (`daily_filter_summary_job`)
добавляет к себе блок `build()`: одинаковые события свёрнуты в «×N, первая и
последняя», сверху те, что ещё не прошли. Нет событий - блока нет.

Мгновенно админу по-прежнему идёт только то, где нужен его ответ или деньги
(запросы доступа, чеки, обратная связь, вход в e-Consul), а не сбои.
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

import pytz

logger = logging.getLogger(__name__)

BERLIN = pytz.timezone("Europe/Berlin")
KEEP_DAYS = 3            # неотправленное старше этого выбрасываем, чтобы файл не рос вечно
MAX_EVENTS = 2000
MAX_BLOCK_CHARS = 3000   # весь блок; сводка 21:00 вместе с ним должна влезть в 4096
MAX_BODY_CHARS = 1200

_lock = threading.Lock()

# Источник -> таблица статуса, где last_status='error' значит «ещё сломано».
_STATUS_TABLES = {
    "immoscout": "immoscout_status",
    "inberlin": "inberlin_status",
    "karlmarx": "karlmarx_status",
    "kleinanzeigen": "kleinanzeigen_status",
    "locals": "locals_status",
    "ohnemakler": "ohnemakler_status",
    "propotsdam": "propotsdam_status",
    "regiomakler": "regiomakler_status",
    "schoba": "schoba_status",
    "semmelhaack": "semmelhaack_status",
    "vonovia": "vonovia_status",
}


def _path() -> str:
    return os.getenv("ADMIN_DIGEST_PATH") or os.path.join("config", "admin_alerts.jsonl")


def _now() -> float:
    return time.time()


_TAG = re.compile(r"<[^>]+>")


def _plain(text: str) -> str:
    return html.unescape(_TAG.sub("", text or "")).strip()


def _title_and_detail(text: str) -> Tuple[str, str]:
    lines = [ln.strip() for ln in _plain(text).splitlines() if ln.strip()]
    title = lines[0] if lines else "?"
    title = re.sub(r"^[^\w«\"(]+", "", title).strip() or title   # без ведущих эмодзи
    detail = ""
    for ln in lines[1:]:
        if ln.lower().startswith(("причина", "причина:")):
            detail = ln
            break
    if not detail and len(lines) > 1:
        detail = lines[1]
    return title[:120], detail[:200]


def queue(source: str, text: str, kind: str = "error", keep_body: bool = False) -> bool:
    """Записать событие в копилку. `source` - стабильный ключ («immoscout:fetch»), по нему сворачиваем."""
    title, detail = _title_and_detail(text)
    event = {"ts": _now(), "source": source, "kind": kind, "title": title, "detail": detail}
    if keep_body:
        event["body"] = (text or "")[:4000]
    try:
        with _lock:
            path = _path()
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return True
    except Exception:
        logger.exception("Could not queue the admin alert %s", source)
        return False


def pending() -> List[dict]:
    """Все неотправленные события по времени, мусор в файле пропускаем."""
    path = _path()
    out: List[dict] = []
    try:
        with _lock, open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                    float(item["ts"])
                    item["source"]
                except Exception:
                    continue
                out.append(item)
    except FileNotFoundError:
        return []
    except Exception:
        logger.exception("Could not read the admin alert queue")
        return []
    return sorted(out, key=lambda e: float(e["ts"]))


def ack(upto_ts: float) -> None:
    """Выбросить отправленные события (ts <= upto_ts), остальное и свежее оставить."""
    keep = [e for e in pending() if float(e["ts"]) > upto_ts]
    cutoff = _now() - KEEP_DAYS * 86400
    keep = [e for e in keep if float(e["ts"]) >= cutoff][-MAX_EVENTS:]
    path = _path()
    try:
        with _lock:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for e in keep:
                    fh.write(json.dumps(e, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
    except Exception:
        logger.exception("Could not trim the admin alert queue")


def _still_failing(source: str) -> Optional[bool]:
    """True - ещё сломано, False - уже прошло, None - по этому источнику статуса нет."""
    prefix = source.split(":", 1)[0]
    try:
        from sqlalchemy import text as sql
        from database import DBSession

        table = _STATUS_TABLES.get(prefix)
        if table and source.endswith(":fetch"):
            session = DBSession()
            try:
                n = session.execute(sql(f"SELECT COUNT(*) FROM {table} WHERE last_status = 'error'")).scalar()
                return bool(n)
            finally:
                session.close()
        if source == "equeue:error":
            session = DBSession()
            try:
                row = session.execute(sql("SELECT last_status FROM equeue_status LIMIT 1")).first()
                return bool(row and row[0] in ("error", "blocked"))
            finally:
                session.close()
        if source == "propotsdam:empty":
            from user_jobs import propotsdam_monitor as pm, propotsdam_store as ps

            seen = ps.latest_listing_seen_at()
            return bool(seen is not None and ps.utc_now() - seen >= pm.EMPTY_ALERT_AFTER)
        if source == "equeue:stale":
            from user_handlers import equeue_monitor as em

            found = em.recent_sightings(limit=1)
            return not found or em.utc_now() - found[0] >= em.STALE_AFTER
    except Exception:
        logger.exception("Could not check whether %s is still failing", source)
    return None


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(BERLIN).strftime("%H:%M")


def _group(events: List[dict]) -> List[dict]:
    groups: Dict[str, dict] = {}
    for e in events:
        g = groups.setdefault(e["source"], {
            "source": e["source"], "title": e.get("title", ""), "detail": "", "n": 0,
            "first": float(e["ts"]), "last": float(e["ts"]), "body": "", "kind": e.get("kind", "error"),
        })
        g["n"] += 1
        g["last"] = float(e["ts"])
        g["title"] = e.get("title") or g["title"]
        g["detail"] = e.get("detail") or g["detail"]
        if e.get("body"):
            g["body"] = e["body"]
    return list(groups.values())


def _line(g: dict) -> str:
    mark = "🟡" if g["kind"] == "warn" else "⚠️"
    head = f"{mark} {html.escape(g['title'])}"
    if g["n"] > 1:
        head += f" ×{g['n']}"
    when = _hm(g["first"]) if g["n"] == 1 else f"первая {_hm(g['first'])}, последняя {_hm(g['last'])}"
    lines = [head, when]
    if g["detail"]:
        lines.append(html.escape(g["detail"]))
    if g["body"]:
        body = g["body"]
        if len(body) > MAX_BODY_CHARS:
            body = body[:MAX_BODY_CHARS - 1] + "…"
        lines = [lines[0], when, "", body]   # тело уже размечено HTML вызвавшей службой
    return "\n".join(lines)


def build() -> Tuple[str, float]:
    """Текст блока и метка времени, до которой его потом можно стирать (`ack`). Нет событий - ("", 0)."""
    events = pending()
    if not events:
        return "", 0.0
    upto = float(events[-1]["ts"])
    groups = _group(events)
    sections: List[Tuple[str, List[dict]]] = []
    state = {g["source"]: _still_failing(g["source"]) for g in groups}
    active = sorted((g for g in groups if state[g["source"]] is True), key=lambda g: -g["last"])
    unknown = sorted((g for g in groups if state[g["source"]] is None), key=lambda g: -g["last"])
    gone = sorted((g for g in groups if state[g["source"]] is False), key=lambda g: -g["last"])
    for title, items in (("Ещё не прошли", active), ("Статус не проверяется", unknown), ("Уже прошли", gone)):
        if items:
            sections.append((title, items))
    out = [f"🚨 <b>Ошибки за сутки</b> (событий: {len(events)}, видов: {len(groups)})"]
    for title, items in sections:
        out += ["", f"<b>{title}</b>", ""]
        out.append("\n\n".join(_line(g) for g in items))
    text = "\n".join(out)
    if len(text) > MAX_BLOCK_CHARS:
        text = text[:MAX_BLOCK_CHARS].rsplit("\n", 1)[0] + "\n…остальное обрезано"
    return text, upto
