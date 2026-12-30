"""Платным: в подписку добавлен WG-Gesucht, комнаты включаются кнопкой (30.12.2026).

    python tools/news_20261230_wg.py            # сухой прогон: число адресатов и тексты
    python tools/news_20261230_wg.py --send     # разослать
    python tools/news_20261230_wg.py --undo     # удалить у людей разосланное (Telegram: до 48 часов)

Кому: те же, что housing_tier.premium_user_ids() (действующая подписка, их вторые аккаунты, админ), кроме недоступных
(заблокировали бота или не дошла прошлая рассылка) и тех, кто выключил новости. Включить и последних: --with-muted.
У кого комнаты уже включены, получает вместо предложения «уже включены» и без кнопок.

Журнал, защита от повторов, откат и отправка устроены как в news_20261230_paid.py: каждый шаг пишется в <done>.log
ДО отправки. База открывается только на чтение, модуль `database` не импортируется (его импорт запускает миграции).
"""

import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

TOOLS = os.path.dirname(os.path.abspath(globals().get("__file__") or os.path.join("tools", "news")))
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)
import news_20261230_paid as base  # noqa: E402

LANGS = base.LANGS
NAME = "news_20261230_wg.done"
OLD_LOGS = (base.FIRST_LOG, "news_20261230_paid_remind.done.log")

TEXT = {
    "uk": ("Нове у вашій підписці: додали WG-Gesucht. Відповідні квартири в Потсдамі звідти приходитимуть самі.",
           "Там само багато кімнат у спільних квартирах (WG). Якщо вони вам цікаві, натисніть кнопку.",
           "Кімнати у вас уже увімкнено.",
           "Бот надішле фото (якщо воно є), ціну, район і коротко головне вашою мовою, а написати автору можна на "
           "самому сайті за кнопкою в оголошенні.",
           "У Берліні звідти приходять лише кімнати, і не всі нові."),
    "ru": ("Новое в вашей подписке: добавили WG-Gesucht. Подходящие квартиры в Потсдаме оттуда будут приходить сами.",
           "Там же много комнат в общих квартирах (WG). Если они вам интересны, нажмите кнопку.",
           "Комнаты у вас уже включены.",
           "Бот пришлёт фото (если оно есть), цену, район и коротко главное на вашем языке, а написать автору можно на "
           "самом сайте по кнопке в объявлении.",
           "В Берлине оттуда приходят только комнаты, и не все новые."),
    "de": ("Neu in Ihrem Abo: WG-Gesucht ist dabei. Passende Wohnungen in Potsdam kommen von dort automatisch.",
           "Dort gibt es auch viele Zimmer in Wohngemeinschaften (WG). Wenn Sie das interessiert, tippen Sie auf die Taste.",
           "WG-Zimmer sind bei Ihnen schon eingeschaltet.",
           "Der Bot schickt Foto (falls vorhanden), Preis, Stadtteil und das Wichtigste kurz in Ihrer Sprache. Anschreiben "
           "können Sie die Anbieter direkt auf der Website über die Taste in der Anzeige.",
           "In Berlin kommen von dort nur Zimmer und nicht alle neuen."),
}
BUTTONS = {
    "uk": ("🛏 Показувати й кімнати в WG", "Не потрібно"),
    "ru": ("🛏 Показывать и комнаты в WG", "Не нужно"),
    "de": ("🛏 Auch WG-Zimmer zeigen", "Nicht nötig"),
}
CALLBACKS = ("hcard:wra:n", "hcard:wrn")      # user_handlers/housing_wg_rooms.py


def compose(lang: str, has_rooms: bool) -> str:
    news, offer, already, how, berlin = TEXT[lang if lang in LANGS else "uk"]
    return "\n\n".join((news, already if has_rooms else offer, how, berlin))


def done_file() -> str:
    return base.path(NAME)


def write_log(uid: int, status: str, extra: str = "") -> None:
    with open(done_file() + ".log", "a", encoding="utf-8") as handle:
        handle.write(("%s %s %s %s" % (base.utc_now().isoformat(timespec="seconds"), uid, status, extra)).rstrip() + "\n")


# --- адресаты --------------------------------------------------------------------------

def _rooms_on(raw: str) -> bool:
    """То же правило, что wggesucht_matching.rooms_on."""
    try:
        criteria = json.loads(raw or "{}")
    except ValueError:
        return False
    flag = criteria.get("wg_rooms")
    return "room" in (criteria.get("property_types") or []) if flag is None else bool(flag)


def recipients(with_muted: bool = False) -> Tuple[Dict[int, Tuple[str, bool]], Dict[str, int]]:
    """({id: (язык, комнаты уже включены)}, {причина: сколько})."""
    db = sqlite3.connect("file:%s?mode=ro" % base.path("bot.db").replace("\\", "/"), uri=True, timeout=10)
    try:
        def ids(sql: str) -> Set[int]:
            return {int(row[0]) for row in db.execute(sql) if row[0] is not None}

        paid = ids("SELECT user_id FROM housing_access_user WHERE active = 1")
        # Вторые аккаунты: те же условия, что housing_tier._guest_ids.
        if os.getenv("HOUSING_TIERS", "").strip() == "1" and (os.getenv("HOUSING_MAX_GUEST", "").strip() or "1") != "0":
            paid |= ids("SELECT guest_id FROM housing_guest WHERE status = 'active'")
        admin = os.getenv("ADMIN_ID", "").strip()
        if admin.isdigit() and int(admin):
            paid.add(int(admin))
        settings = {int(u): (lang, news) for u, lang, news in
                    db.execute("SELECT user_id, language, news_subscribed FROM user_settings")}
        rooms = {int(u) for u, raw in db.execute("SELECT user_id, criteria FROM housing_search") if _rooms_on(raw)}
        last_flat = {int(u): base.stamp(at) for u, at in
                     db.execute("SELECT user_id, MAX(sent_at) FROM housing_send_log GROUP BY user_id")}
        marks: Dict[int, Tuple[str, str]] = {}
        for uid, what, at in db.execute(
                "SELECT user_id, kind, created_at FROM housing_leave_event "
                "WHERE kind IN ('blocked', 'blocked_send', 'unblocked') ORDER BY created_at, id"):
            marks[int(uid)] = (what, base.stamp(at))
    finally:
        db.close()

    gone = {uid for uid, (what, at) in marks.items() if what != "unblocked" and last_flat.get(uid, "") <= at}
    for name in OLD_LOGS:
        for uid, (at, status, _extra) in base.read_log(base.path(name)).items():
            back = marks.get(uid, ("", ""))
            if status in ("fail", "gone") and last_flat.get(uid, "") <= base.stamp(at) \
                    and not (back[0] == "unblocked" and back[1] > base.stamp(at)):
                gone.add(uid)
    muted = {uid for uid, (_lang, news) in settings.items() if news is not None and not news}

    left = {uid for uid in paid if uid > 0}
    counts = {"платных": len(left), "недоступные": len(left & gone)}
    left -= gone
    counts["выключили новости"] = len(left & muted)
    if not with_muted:
        left -= muted
    result = {}
    for uid in sorted(left):
        lang = settings.get(uid, ("uk", 1))[0]
        result[uid] = (lang if lang in LANGS else "uk", uid in rooms)
    return result, counts


# --- можно ли отправлять ------------------------------------------------------------------

def _source_covers(users) -> bool:
    """Источник включён каждому адресату: иначе «будут приходить сами» неправда."""
    raw = os.getenv("HOUSING_WG_SOURCE", "").strip()
    if not raw:
        try:
            with open(base.path("bot_switches.json"), encoding="utf-8") as handle:
                raw = json.load(handle).get("housing_wg_source")
        except (OSError, ValueError, AttributeError):
            return False
    if isinstance(raw, (list, tuple)):
        return {int(x) for x in users} <= {int(x) for x in raw if str(x).isdigit()}
    return raw is True or str(raw or "").strip().lower() in ("1", "true", "on", "yes", "paid")


def why_not(users, now: Optional[datetime] = None) -> List[str]:
    """Причины не отправлять; пусто - можно."""
    local = (now or base.utc_now()).replace(tzinfo=timezone.utc).astimezone(base.BERLIN)
    problems = []
    if not 8 <= local.hour < 20:
        problems.append("сейчас %s по Берлину, отправка с 08:00 до 20:00" % local.strftime("%H:%M"))
    if not os.getenv("ADMIN_ID", "").strip():
        problems.append("нет ADMIN_ID: запуск не в окружении бота")
    if not _source_covers(users):
        problems.append("источник WG-Gesucht включён не всем адресатам (нужно housing_wg_source = paid)")
    if not os.path.exists(os.path.join(os.path.dirname(TOOLS), "user_handlers", "housing_wg_rooms.py")):
        problems.append("обработчик кнопок ещё не выложен")
    if os.path.exists(done_file()):
        problems.append("уже разослано (%s)" % done_file())
    return problems


# --- отправка и откат ------------------------------------------------------------------------

def markup_for(lang: str, has_rooms: bool):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if has_rooms:
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=data)] for label, data in zip(BUTTONS[lang], CALLBACKS)])


def send(users: Dict[int, Tuple[str, bool]]) -> int:
    seen = {uid for uid, (_at, status, _x) in base.read_log(done_file() + ".log").items() if status not in ("retry", "undone")}
    bot, result, errors = base.make_bot(), Counter(), 0
    for uid, (lang, has_rooms) in users.items():
        if uid in seen:
            result["уже было"] += 1
            continue
        write_log(uid, "try")
        status, extra = base.deliver(bot, uid, compose(lang, has_rooms), markup_for(lang, has_rooms))
        write_log(uid, status, extra)
        result[status] += 1
        errors = errors + 1 if status in ("retry", "unknown") else 0
        if errors >= base.MAX_ERRORS_IN_ROW:
            print("остановлено: %d ошибок подряд, последняя %s; повторный --send продолжит" % (errors, extra), dict(result))
            return 4
        time.sleep(base.SEND_PAUSE_SECONDS)
    with open(done_file(), "w", encoding="utf-8") as handle:
        handle.write("%s %s\n" % (base.utc_now().isoformat(timespec="seconds"), dict(result)))
    print("разослано:", dict(result))
    return 0


def undo() -> int:
    bot, result = base.make_bot(), Counter()
    for uid, (_at, status, message_id) in base.read_log(done_file() + ".log").items():
        if status != "ok" or not message_id.isdigit():
            continue
        try:
            bot.delete_message(chat_id=uid, message_id=int(message_id))
            write_log(uid, "undone")
            result["удалено"] += 1
        except Exception as exc:  # noqa: BLE001 - один неудалённый не должен остановить откат
            print("не удалилось:", base.error_label(exc))
            result["не удалилось"] += 1
        time.sleep(base.SEND_PAUSE_SECONDS)
    if os.path.exists(done_file()) and not result["не удалилось"]:
        os.remove(done_file())
    print("откат:", dict(result))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--send", action="store_true")
    action.add_argument("--undo", action="store_true")
    parser.add_argument("--with-muted", action="store_true", help="и тем, кто выключил новости")
    args = parser.parse_args(argv)

    users: Dict[int, Tuple[str, bool]] = {}
    if not args.undo:
        users, counts = recipients(args.with_muted)
        print("адресатов:", len(users), "| языки:", dict(Counter(lang for lang, _r in users.values())),
              "| комнаты уже включены:", sum(has for _l, has in users.values()), "|", counts)
        problems = why_not(users)
        if not args.send:
            for lang in LANGS:
                print("\n----- %s -----\n%s\n[%s] [%s]" % ((lang, compose(lang, False)) + BUTTONS[lang]))
                print("\n(если комнаты уже включены, второй абзац: «%s», без кнопок)" % TEXT[lang][2])
            print("\nпрепятствия для --send здесь и сейчас:", problems or "нет")
            print("сухой прогон: ничего не отправлено")
            return 0
        if problems:
            print("не отправляю:", "; ".join(problems))
            return 3
    lock = done_file() + ".lock"
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        print("уже идёт другой запуск (если точно нет, удалить %s)" % lock)
        return 5
    try:
        return send(users) if args.send else undo()
    finally:
        os.remove(lock)


if __name__ == "__main__":
    sys.exit(main())
