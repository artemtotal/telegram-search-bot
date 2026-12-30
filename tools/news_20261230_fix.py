"""Поправка платным, которых бот 29-30.12.2026 предупредил неверно: «дальше квартиры будут с задержкой».

    python tools/news_20261230_fix.py            # сухой прогон: число адресатов и тексты
    python tools/news_20261230_fix.py --send     # разослать
    python tools/news_20261230_fix.py --undo     # удалить у людей разосланное (Telegram: до 48 часов)

Кому: предупреждение ушло 29 или 30.12, срок кончается после конца бесплатной версии, подписка ещё идёт и с тех
пор не продлена. Продлил или срок уже кончился (бот написал сам) - не пишем.
Отправка, журнал, защита от повторов и откат - из news_20261230_paid.py (он должен лежать рядом).
"""

import argparse
import os
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import news_20261230_paid as base  # noqa: E402

KIND = "fix"
WARNED = ("2026-12-29", "2026-12-31")           # с и до (не включая)
FREE_END = "2026-12-31 23:00:00"                # 01.01.2027 00:00 по Берлину, в базе UTC
WARNING_DAYS = 3                                # предупреждение уходит не раньше чем за 3 дня до конца срока

TEXT = {
    "uk": "Поправка до повідомлення про вашу підписку на моніторинг житла: після {date} квартири перестануть приходити, "
          "а не приходитимуть із затримкою, як ми написали, бо з 1 січня безкоштовної версії немає.",
    "ru": "Поправка к сообщению о вашей подписке на мониторинг жилья: после {date} квартиры перестанут приходить, "
          "а не будут приходить с задержкой, как мы написали, потому что с 1 января бесплатной версии нет.",
    "de": "Korrektur zur Nachricht über Ihr Abo für das Wohnungs-Monitoring: Nach dem {date} kommen keine Wohnungen "
          "mehr, auch nicht mit Verzögerung, wie wir geschrieben hatten, denn ab dem 1. Januar gibt es keine "
          "kostenlose Version.",
}


def recipients(now: Optional[datetime] = None) -> Dict[int, Tuple[str, str]]:
    """{id: (язык, дата конца срока)}."""
    now = now or base.utc_now()
    db = sqlite3.connect("file:%s?mode=ro" % base.path("bot.db").replace("\\", "/"), uri=True, timeout=10)
    try:
        rows = db.execute(
            "SELECT a.user_id, a.expires_at, MAX(e.created_at), s.language FROM housing_access_user a "
            "JOIN housing_leave_event e ON e.user_id = a.user_id AND e.kind = 'access_expiring' "
            "AND e.created_at >= ? AND e.created_at < ? "
            "LEFT JOIN user_settings s ON s.user_id = a.user_id "
            "WHERE a.active = 1 AND a.expires_at >= ? AND a.expires_at > ? GROUP BY a.user_id",
            (*WARNED, FREE_END, str(now))).fetchall()
    finally:
        db.close()
    result = {}
    for uid, expires, warned, lang in rows:
        end = datetime.fromisoformat(base.stamp(expires))
        extended = end > datetime.fromisoformat(base.stamp(warned)) + timedelta(days=WARNING_DAYS, hours=1)
        if not extended:
            result[int(uid)] = (lang if lang in base.LANGS else "uk", end.strftime("%d.%m.%Y"))
    return result


def send() -> int:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    seen = {uid for uid, (_at, status, _x) in base.read_log(base.done_file(KIND) + ".log").items()
            if status not in ("retry", "undone")}
    bot, result = base.make_bot(), Counter()
    for uid, (lang, date) in recipients().items():
        if uid in seen:
            result["уже было"] += 1
            continue
        base.write_log(KIND, uid, "try")
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(base.BUTTON[lang], callback_data=base.CALLBACK)]])
        status, extra = base.deliver(bot, uid, TEXT[lang].format(date=date), markup)
        base.write_log(KIND, uid, status, extra)
        result[status] += 1
        time.sleep(base.SEND_PAUSE_SECONDS)
    if not result["retry"]:                     # не дошедшие точно остаются на повторный --send
        with open(base.done_file(KIND), "w", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (base.utc_now().isoformat(timespec="seconds"), dict(result)))
    print("разослано:", dict(result))
    return 4 if result["retry"] else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--send", action="store_true")
    action.add_argument("--undo", action="store_true")
    args = parser.parse_args(argv)

    if args.undo:
        return base.undo(KIND)
    problems = base.why_not(KIND)
    if args.send:
        if problems:
            print("не отправляю:", "; ".join(problems))
            return 3
        return send()
    users = recipients()
    print("адресатов:", len(users), "| языки:", dict(Counter(lang for lang, _d in users.values())),
          "| конец срока:", dict(Counter(date for _l, date in users.values())))
    for lang in base.LANGS:
        print("\n----- %s -----\n%s\n[%s]" % (lang, TEXT[lang], base.BUTTON[lang]))
    print("\nпрепятствия для --send здесь и сейчас:", problems or "нет")
    print("сухой прогон: ничего не отправлено")
    return 0


if __name__ == "__main__":
    sys.exit(main())
