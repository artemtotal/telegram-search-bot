"""Напоминание о платных тарифах жилья (30.12.2026) и сообщение «бесплатная версия выключена» (01.01.2027).

    python tools/news_20261230_paid.py remind            # сухой прогон: число адресатов и тексты
    python tools/news_20261230_paid.py remind --send     # разослать
    python tools/news_20261230_paid.py remind --undo     # удалить у людей разосланное (Telegram: до 48 часов)
    python tools/news_20261230_paid.py off [--send|--undo]

Кому: те же, что 10.12 (пользовались мониторингом, новости не выключали), кроме
- платных сейчас, их вторых аккаунтов, тех, чей чек на проверке, и тех, чей срок кончился за последние 3 дня
  (о конце срока бот пишет им сам);
- недоступных: заблокировали бота или не дошла прошлая рассылка, и с тех пор ничего не доходило.

База открывается только на чтение, модуль `database` не импортируется (его импорт запускает миграции).
Каждый шаг пишется в <done>.log ДО отправки: повторный запуск никому не шлёт второй раз, прерванную рассылку
продолжает. Завершённая рассылка создаёт <done>, второй --send отказывает. Два запуска сразу не дают файл .lock.
"""

import argparse
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple

try:
    import pytz

    BERLIN = pytz.timezone("Europe/Berlin")
except ImportError:                                   # сухой прогон вне контейнера
    from zoneinfo import ZoneInfo

    BERLIN = ZoneInfo("Europe/Berlin")

LANGS = ("uk", "ru", "de")
CONFIG_DIR = os.getenv("NEWS_CONFIG_DIR", "config")
FIRST_LOG = "news_20261210_paid.done.log"             # журнал рассылки 10.12
FIRST_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_20261210_paid.py")
JUST_ENDED = timedelta(days=3)
SEND_PAUSE_SECONDS = 0.2
MAX_ERRORS_IN_ROW = 5
PRICES = {"BOT": "5", "PLUS": "10", "MAX": "15"}      # цены в тексте; в настройках другие - не отправляем
GONE_MARKERS = ("bot was blocked", "user_is_blocked", "user is deactivated", "chat not found",
                "bot was kicked", "peer_id_invalid", "bot can't initiate")

TIERS = {
    "uk": "5 € на місяць: квартири в боті одразу після появи.\n"
          "10 € на місяць: те саме плюс сайт із фотографіями, кілька пошуків і лист орендодавцю німецькою.\n"
          "15 € на місяць: те саме плюс підписка на двох, папка заявника в PDF, переклад відповідей орендодавця "
          "і перевірка оголошення на шахрайство.\n"
          "При оплаті на 3, 6 або 12 місяців знижка до 30 %.",
    "ru": "5 € в месяц: квартиры в боте сразу после появления.\n"
          "10 € в месяц: то же плюс сайт с фотографиями, несколько поисков и письмо арендодателю на немецком.\n"
          "15 € в месяц: то же плюс подписка на двоих, папка заявителя в PDF, перевод ответов арендодателя "
          "и проверка объявления на мошенничество.\n"
          "При оплате на 3, 6 или 12 месяцев скидка до 30 %.",
    "de": "5 € pro Monat: Wohnungen im Bot sofort nach dem Erscheinen.\n"
          "10 € pro Monat: dasselbe plus Website mit Fotos, mehrere Suchen und ein Brief an den Vermieter auf Deutsch.\n"
          "15 € pro Monat: dasselbe plus Abo für zwei Personen, Bewerbungsmappe als PDF, Übersetzung der "
          "Vermieter-Antworten und Betrugsprüfung der Anzeige.\n"
          "Bei Zahlung für 3, 6 oder 12 Monate gibt es bis zu 30 % Rabatt.",
}
HEAD = {
    "remind": {
        "uk": "Нагадуємо: з 1 січня моніторинг житла стає платним, безкоштовної версії більше не буде.",
        "ru": "Напоминаем: с 1 января мониторинг жилья становится платным, бесплатной версии больше не будет.",
        "de": "Zur Erinnerung: Ab dem 1. Januar ist die Wohnungssuche kostenpflichtig, eine kostenlose Version "
              "gibt es nicht mehr.",
    },
    "off": {
        "uk": "Безкоштовну версію моніторингу житла вимкнено. Відтепер квартири приходять лише за тарифом.",
        "ru": "Бесплатная версия мониторинга жилья выключена. Теперь квартиры приходят только по тарифу.",
        "de": "Die kostenlose Version der Wohnungssuche ist abgeschaltet. Wohnungen kommen jetzt nur noch mit einem Tarif.",
    },
}
TAIL = {
    "remind": {
        "uk": "До 31 грудня включно все працює як зараз. З 1 січня без тарифу квартири не приходитимуть, "
              "збережені фільтри не зникнуть.",
        "ru": "До 31 декабря включительно всё работает как сейчас. С 1 января без тарифа квартиры приходить не будут, "
              "сохранённые фильтры не пропадут.",
        "de": "Bis einschließlich 31. Dezember läuft alles wie bisher. Ab dem 1. Januar kommen ohne Tarif keine "
              "Wohnungen mehr, gespeicherte Filter bleiben erhalten.",
    },
    "off": {
        "uk": "Збережені фільтри не видалено: після оплати квартири знову почнуть приходити.",
        "ru": "Сохранённые фильтры не удалены: после оплаты квартиры снова начнут приходить.",
        "de": "Gespeicherte Filter wurden nicht gelöscht: Nach der Zahlung kommen wieder Wohnungen.",
    },
}
BUTTON = {"uk": "💳 Обрати тариф", "ru": "💳 Выбрать тариф", "de": "💳 Tarif wählen"}
CALLBACK = "housing:pay:start"


def compose(kind: str, lang: str) -> str:
    lang = lang if lang in LANGS else "uk"
    return "\n\n".join((HEAD[kind][lang], TIERS[lang], TAIL[kind][lang]))


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def path(name: str) -> str:
    return os.path.join(CONFIG_DIR, name)


def done_file(kind: str) -> str:
    return path("news_20261230_paid_%s.done" % kind)


# --- журнал --------------------------------------------------------------------------

def read_log(file_name: str) -> Dict[int, Tuple[str, str, str]]:
    """{id: (время, последний статус, message_id)}; строка: «время id статус [message_id | ошибка]»."""
    result: Dict[int, Tuple[str, str, str]] = {}
    try:
        with open(file_name, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 3 and parts[1].isdigit():
                    result[int(parts[1])] = (parts[0], parts[2], parts[3] if len(parts) > 3 else "")
    except FileNotFoundError:
        pass
    return result


def write_log(kind: str, uid: int, status: str, extra: str = "") -> None:
    with open(done_file(kind) + ".log", "a", encoding="utf-8") as handle:
        handle.write(("%s %s %s %s" % (utc_now().isoformat(timespec="seconds"), uid, status, extra)).rstrip() + "\n")


# --- адресаты --------------------------------------------------------------------------

def excluded_ids() -> Set[int]:
    """Админ и те, кого исключала рассылка 10.12 (список берём из неё, чтобы не повторять номера в коде)."""
    raw = [os.getenv("ADMIN_ID", ""), os.getenv("NEWS_EXCLUDE", "")]
    try:
        with open(FIRST_SCRIPT, encoding="utf-8") as handle:
            raw += re.findall(r'"NEWS_EXCLUDE",\s*"([\d,\s]+)"', handle.read())
    except FileNotFoundError:
        pass
    return {int(x) for chunk in raw for x in chunk.split(",") if x.strip().isdigit()}


def stamp(value) -> str:
    """Время из базы («2026-12-10 08:07:28.1») и из журнала («2026-12-10T08:07:28») в одном виде."""
    return str(value or "").replace("T", " ")[:19]


def recipients(kind: str, now: Optional[datetime] = None) -> Tuple[Dict[int, str], Dict[str, int]]:
    """({id: язык}, {причина: сколько исключено})."""
    now = now or utc_now()
    db = sqlite3.connect("file:%s?mode=ro" % path("bot.db").replace("\\", "/"), uri=True, timeout=10)
    try:
        def ids(sql: str, *args) -> Set[int]:
            return {int(row[0]) for row in db.execute(sql, args) if row[0] is not None}

        used: Set[int] = set()
        for table in ("housing_search", "housing_user_journey", "housing_access_user", "housing_send_log"):
            used |= ids("SELECT DISTINCT user_id FROM %s" % table)
        langs = {int(u): lang for u, lang in
                 db.execute("SELECT user_id, language FROM user_settings WHERE news_subscribed = 1")}
        paid = ids("SELECT user_id FROM housing_access_user WHERE active = 1")
        paid |= ids("SELECT guest_id FROM housing_guest WHERE status = 'active'")
        paid |= ids("SELECT user_id FROM housing_payment WHERE status = 'sent'")
        paid |= ids("SELECT user_id FROM housing_access_user WHERE expires_at > ?", str(now - JUST_ENDED))
        last_flat = {int(u): stamp(at) for u, at in
                     db.execute("SELECT user_id, MAX(sent_at) FROM housing_send_log GROUP BY user_id")}
        marks: Dict[int, Tuple[str, str]] = {}
        for uid, what, at in db.execute(
                "SELECT user_id, kind, created_at FROM housing_leave_event "
                "WHERE kind IN ('blocked', 'blocked_send', 'unblocked') ORDER BY created_at, id"):
            marks[int(uid)] = (what, stamp(at))
    finally:
        db.close()

    gone = {uid for uid, (what, at) in marks.items() if what != "unblocked" and last_flat.get(uid, "") <= at}
    logs = [FIRST_LOG] + ([os.path.basename(done_file("remind")) + ".log"] if kind == "off" else [])
    for name in logs:
        for uid, (at, status, _extra) in read_log(path(name)).items():
            if status not in ("fail", "gone"):
                continue
            back = marks.get(uid, ("", ""))
            if last_flat.get(uid, "") <= stamp(at) and not (back[0] == "unblocked" and back[1] > stamp(at)):
                gone.add(uid)

    left = {uid for uid in used & set(langs) if uid > 0}
    skipped = {"всего": len(left)}
    for reason, group in (("исключены вручную", excluded_ids()), ("платные", paid), ("недоступные", gone)):
        skipped[reason] = len(left & group)
        left -= group
    return {uid: (langs[uid] if langs[uid] in LANGS else "uk") for uid in sorted(left)}, skipped


# --- можно ли отправлять ------------------------------------------------------------------

def why_not(kind: str, now: Optional[datetime] = None) -> List[str]:
    """Причины не отправлять; пусто - можно."""
    now = now or utc_now()
    local = now.replace(tzinfo=timezone.utc).astimezone(BERLIN)
    end = os.getenv("HOUSING_FREE_END", "").strip() or "2027-01-01"
    today = local.strftime("%Y-%m-%d")
    problems = []
    if os.getenv("HOUSING_TIERS", "").strip() != "1":
        problems.append("тарифы в этом окружении не включены")
    if end != "2027-01-01":
        problems.append("бесплатная версия кончается не 2027-01-01, а %s" % end)
    if kind == "remind" and today >= end:
        problems.append("напоминание опоздало: бесплатная версия уже кончилась")
    if kind == "off" and today < end:
        problems.append("бесплатная версия ещё работает, сообщать рано")
    if not 8 <= local.hour < 20:
        problems.append("сейчас %s по Берлину, отправка с 08:00 до 20:00" % local.strftime("%H:%M"))
    for tier, price in PRICES.items():
        if (os.getenv("HOUSING_TIER_PRICE_" + tier, "").strip() or price) != price:
            problems.append("цена тарифа %s в настройках другая, чем в тексте" % tier.lower())
    discounts = os.getenv("HOUSING_TIER_DISCOUNTS", "").strip()
    if discounts and discounts != "1:0,3:20,6:25,12:30":
        problems.append("скидки в настройках другие, чем в тексте")
    if not excluded_ids():
        problems.append("не найден список исключений рассылки 10.12")
    if not os.path.exists(path(FIRST_LOG)):
        problems.append("нет журнала рассылки 10.12: недоступных не отсеять")
    if os.path.exists(done_file(kind)):
        problems.append("уже разослано (%s)" % done_file(kind))
    return problems


# --- отправка и откат ------------------------------------------------------------------------

def make_bot():
    from telegram import Bot

    return Bot(token=os.environ["BOT_TOKEN"])


def error_label(exc: Exception) -> str:
    """Для журнала: у сетевых ошибок только имя, в их тексте бывает адрес запроса с ключом бота."""
    from telegram.error import BadRequest, Unauthorized

    text = str(exc)[:80] if isinstance(exc, (BadRequest, Unauthorized)) else ""
    return (type(exc).__name__ + ":" + text.replace(" ", "_")).rstrip(":")


def deliver(bot, uid: int, text: str, markup) -> Tuple[str, str]:
    """(статус, пояснение): ok / gone / unknown (мог дойти, не повторяем) / retry (точно не дошло)."""
    from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter, Unauthorized

    for attempt in range(3):
        try:
            message = bot.send_message(chat_id=uid, text=text, disable_web_page_preview=True, reply_markup=markup)
            return "ok", str(message.message_id)
        except RetryAfter as exc:
            if attempt < 2:
                time.sleep(float(exc.retry_after) + 1)
        except (BadRequest, Unauthorized, InvalidToken) as exc:      # BadRequest - подкласс NetworkError, ловим раньше
            gone = any(marker in str(exc).lower() for marker in GONE_MARKERS)
            return ("gone" if gone else "retry"), error_label(exc)
        except NetworkError as exc:                                  # в том числе TimedOut
            return "unknown", error_label(exc)
    return "retry", "RetryAfter"


def send(kind: str) -> int:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    users, _skipped = recipients(kind)
    seen = {uid for uid, (_at, status, _x) in read_log(done_file(kind) + ".log").items()
            if status not in ("retry", "undone")}
    bot, result, errors = make_bot(), Counter(), 0
    for uid, lang in users.items():
        if uid in seen:
            result["уже было"] += 1
            continue
        write_log(kind, uid, "try")
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(BUTTON[lang], callback_data=CALLBACK)]])
        status, extra = deliver(bot, uid, compose(kind, lang), markup)
        write_log(kind, uid, status, extra)
        result[status] += 1
        errors = errors + 1 if status in ("retry", "unknown") else 0
        if errors >= MAX_ERRORS_IN_ROW:
            print("остановлено: %d ошибок подряд, последняя %s; повторный --send продолжит" % (errors, extra), dict(result))
            return 4
        time.sleep(SEND_PAUSE_SECONDS)
    with open(done_file(kind), "w", encoding="utf-8") as handle:
        handle.write("%s %s\n" % (utc_now().isoformat(timespec="seconds"), dict(result)))
    print("разослано:", dict(result))
    return 0


def undo(kind: str) -> int:
    bot, result = make_bot(), Counter()
    for uid, (_at, status, message_id) in read_log(done_file(kind) + ".log").items():
        if status != "ok" or not message_id.isdigit():
            continue
        try:
            bot.delete_message(chat_id=uid, message_id=int(message_id))
            write_log(kind, uid, "undone")
            result["удалено"] += 1
        except Exception as exc:  # noqa: BLE001 - один неудалённый не должен остановить откат
            print("не удалилось:", error_label(exc))
            result["не удалилось"] += 1
        time.sleep(SEND_PAUSE_SECONDS)
    if os.path.exists(done_file(kind)) and not result["не удалилось"]:
        os.remove(done_file(kind))
    print("откат:", dict(result))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("kind", choices=("remind", "off"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--send", action="store_true")
    action.add_argument("--undo", action="store_true")
    args = parser.parse_args(argv)

    if not (args.send or args.undo):
        users, skipped = recipients(args.kind)
        print("адресатов:", len(users), "| языки:", dict(Counter(users.values())), "|", skipped)
        for lang in LANGS:
            print("\n----- %s -----\n%s\n[%s]" % (lang, compose(args.kind, lang), BUTTON[lang]))
        print("\nпрепятствия для --send здесь и сейчас:", why_not(args.kind) or "нет")
        print("сухой прогон: ничего не отправлено")
        return 0

    if args.send:
        problems = why_not(args.kind)
        if problems:
            print("не отправляю:", "; ".join(problems))
            return 3
    lock = done_file(args.kind) + ".lock"
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        print("уже идёт другой запуск (если точно нет, удалить %s)" % lock)
        return 5
    try:
        return send(args.kind) if args.send else undo(args.kind)
    finally:
        os.remove(lock)


if __name__ == "__main__":
    sys.exit(main())
