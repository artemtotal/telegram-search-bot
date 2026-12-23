"""Одна вечерняя сводка владельцу (идея А1, 23.12.2026): что Потсдамбот кладёт в общий ящик.

Собирает и шлёт Inspector Gadget (репо Termin-bot, bot/digest_one.py). Здесь только запись своих строк:
папка DIGEST_OUT_DIR (на VPS /opt/bots/_digest/inbox/potsdambot), файл items.jsonl, строка JSON на дело:
{"ts", "source": "potsdambot", "key", "kind": "need"|"broken"|"week", "text" (HTML), "since", "url"}.
Источник только дописывает и сам чистит строки старше KEEP_DAYS; что доставлено, помнит Inspector.

Режим DIGEST_CTL_DIR/mode (одно слово, читается в момент сводки; нет файла — old):
- old  — как раньше: своя сводка 21:00 уходит; ящик пишется, Inspector собирает, но не шлёт;
- both — своя сводка уходит и рядом новая общая с пометкой «сверка»;
- one  — своя сводка не уходит, только общая. Страховка: если отметка Inspector
  (DIGEST_CTL_DIR/heartbeat.json) старше DIGEST_STALE_HOURS, своя сводка уходит как в old.
DIGEST_OUT_DIR пустой (по умолчанию) — ящика нет, всегда как old.
"""

import json
import logging
import os
import threading
import time
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

SOURCE = "potsdambot"
MODES = ("old", "both", "one")
KEEP_DAYS = 14
_lock = threading.Lock()


def _out_dir() -> str:
    return (os.getenv("DIGEST_OUT_DIR") or "").strip()


def _ctl_dir() -> str:
    return (os.getenv("DIGEST_CTL_DIR") or "/digest/ctl").strip()


def _stale_hours() -> float:
    try:
        return float(os.getenv("DIGEST_STALE_HOURS", "26") or 26)
    except ValueError:
        return 26.0


def configured() -> bool:
    return bool(_out_dir())


def mode() -> str:
    try:
        with open(os.path.join(_ctl_dir(), "mode"), encoding="utf-8") as fh:
            value = fh.read().strip().lower()
    except Exception:
        return "old"
    return value if value in MODES else "old"


def heartbeat_age_hours(now: Optional[float] = None) -> Optional[float]:
    """Сколько часов назад Inspector последний раз собирал сводку; None — отметки нет или она битая."""
    try:
        with open(os.path.join(_ctl_dir(), "heartbeat.json"), encoding="utf-8") as fh:
            ts = float(json.load(fh)["ts"])
    except Exception:
        return None
    return max(0.0, ((now or time.time()) - ts) / 3600)


def collected_after(ts: float) -> bool:
    """Inspector собрал сводку после ts (отметка heartbeat.json свежее)? Нет отметки — False."""
    try:
        with open(os.path.join(_ctl_dir(), "heartbeat.json"), encoding="utf-8") as fh:
            return float(json.load(fh)["ts"]) >= ts
    except Exception:
        return False


def old_style_wanted(now: Optional[float] = None) -> bool:
    """Слать ли свою (старую) сводку: да в old и both; в one — только если сборщик молчит дольше порога."""
    if not configured() or mode() != "one":
        return True
    age = heartbeat_age_hours(now)
    if age is None or age > _stale_hours():
        logger.warning("Общая сводка: отметка Inspector %s, шлём свою сводку как раньше",
                       "нет" if age is None else f"{age:.1f} ч назад")
        return True
    return False


def put(items: Iterable[dict], now: Optional[float] = None) -> bool:
    """Дописать строки в ящик. True — записано (или писать нечего). Нет ящика — False."""
    if not configured():
        return False
    now = now or time.time()
    rows = []
    for item in items:
        rows.append({
            "ts": now, "source": SOURCE, "key": str(item["key"]), "kind": str(item.get("kind", "broken")),
            "text": str(item.get("text", ""))[:1500], "since": item.get("since"), "url": item.get("url"),
        })
    path = os.path.join(_out_dir(), "items.jsonl")
    try:
        with _lock:
            os.makedirs(_out_dir(), exist_ok=True)
            keep = []
            cutoff = now - KEEP_DAYS * 86400
            try:
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            old = json.loads(line)
                            if float(old["ts"]) >= cutoff:
                                keep.append(line.rstrip("\n"))
                        except Exception:
                            continue
            except FileNotFoundError:
                pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                for line in keep:
                    fh.write(line + "\n")
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
        return True
    except Exception:
        logger.exception("Could not write the digest inbox")
        return False
