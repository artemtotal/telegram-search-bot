"""Розсилка 10.12.2026: з 1 січня моніторинг житла платний, безкоштовної версії не буде.

Отримувачі: хто користувався моніторингом (є пошук, відкривав меню житла, мав доступ або йому
вже надсилали квартири) і не вимкнув новини. Кожному - його мовою (uk/ru/de).

За замовчуванням - СУХИЙ ПРОГІН: друкує кількість отримувачів за мовами й тексти, нічого не шле.

    python news_20261210_paid.py                 # сухий прогін
    python news_20261210_paid.py --send          # справді розіслати (лише з цим ключем)

Безпека відправки (як у news_2026_11_25_features.py):
- файл `<done>.sent` - кому вже надіслано (перервану розсилку можна продовжити без дублів);
- файл `<done>` (.done) створюється по завершенні: другий `--send` відмовляє (`--force` - повторити);
- журнал - `<done>.log`. Шляхи - у config/ (NEWS_DONE_FILE).

Рядок про тариф 15 € - окрема константа TIER_MAX_LINE (одна правка на мову), скидка - DISCOUNT_LINE.
Повідомлення складається з рядків: HEAD, TIER_BOT_LINE, TIER_PLUS_LINE, TIER_MAX_LINE,
DISCOUNT_LINE, TAIL.
"""

import argparse
import os
import sys
import time
from datetime import datetime
from typing import Dict, List, Optional, Set

sys.path.insert(0, os.getenv("APP_DIR", "/app"))

import i18n  # noqa: E402
from database import DBSession, HousingAccessUser, HousingSearch, HousingSendLog, HousingUserJourney  # noqa: E402
from user_jobs import user_settings_store  # noqa: E402

DONE_FILE = os.getenv("NEWS_DONE_FILE", "config/news_20261210_paid.done")
EXCLUDE = {int(x) for x in os.getenv("NEWS_EXCLUDE", "312029534").split(",") if x.strip().isdigit()}
SEND_PAUSE_SECONDS = 0.1
TELEGRAM_LIMIT = 4096
LANGS = ("uk", "ru", "de")

HEAD = {
    "uk": "З 1 січня моніторинг житла стає платним, безкоштовної версії більше не буде.",
    "ru": "С 1 января мониторинг жилья становится платным, бесплатной версии больше не будет.",
    "de": "Ab dem 1. Januar ist die Wohnungssuche kostenpflichtig, eine kostenlose Version gibt es nicht mehr.",
}
TIER_BOT_LINE = {
    "uk": "5 € на місяць: квартири в боті одразу після появи.",
    "ru": "5 € в месяц: квартиры в боте сразу после появления.",
    "de": "5 € pro Monat: Wohnungen im Bot sofort nach dem Erscheinen.",
}
TIER_PLUS_LINE = {
    "uk": "10 € на місяць: те саме плюс сайт із фотографіями, кілька пошуків і лист орендодавцю німецькою.",
    "ru": "10 € в месяц: то же плюс сайт с фотографиями, несколько поисков и письмо арендодателю на немецком.",
    "de": "10 € pro Monat: dasselbe plus Website mit Fotos, mehrere Suchen und ein Brief an den Vermieter auf Deutsch.",
}
# Рядок про 15 €: змінюється однією правкою (по рядку на мову).
TIER_MAX_LINE = {
    "uk": "15 € на місяць: те саме плюс підписка на двох, папка заявника в PDF, переклад відповідей орендодавця і перевірка оголошення на шахрайство.",
    "ru": "15 € в месяц: то же плюс подписка на двоих, папка заявителя в PDF, перевод ответов арендодателя и проверка объявления на мошенничество.",
    "de": "15 € pro Monat: dasselbe plus Abo für zwei Personen, Bewerbungsmappe als PDF, Übersetzung der Vermieter-Antworten und Betrugsprüfung der Anzeige.",
}
DISCOUNT_LINE = {
    "uk": "При оплаті на 3, 6 або 12 місяців знижка до 30 %.",
    "ru": "При оплате на 3, 6 или 12 месяцев скидка до 30 %.",
    "de": "Bei Zahlung für 3, 6 oder 12 Monate gibt es bis zu 30 % Rabatt.",
}
TAIL = {
    "uk": "До 31 грудня все працює як зараз. Хто вже оплатив, користується до кінця свого терміну.",
    "ru": "До 31 декабря всё работает как сейчас. Кто уже оплатил, пользуется до конца своего срока.",
    "de": "Bis zum 31. Dezember läuft alles wie bisher. Wer schon bezahlt hat, nutzt den Dienst bis zum Ende seiner Laufzeit.",
}
LINES = (HEAD, TIER_BOT_LINE, TIER_PLUS_LINE, TIER_MAX_LINE, DISCOUNT_LINE, TAIL)
OPEN_BUTTON = {"uk": "🏠 Відкрити пошук житла", "ru": "🏠 Открыть поиск жилья", "de": "🏠 Wohnungssuche öffnen"}


def compose(lang: str) -> str:
    lang = lang if lang in LANGS else "uk"
    return "\n".join(block[lang] for block in LINES)


def housing_users() -> Set[int]:
    """Хто користувався моніторингом: пошук, меню, доступ або вже надіслані квартири."""
    session = DBSession()
    try:
        ids: Set[int] = set()
        for column in (HousingSearch.user_id, HousingUserJourney.user_id, HousingAccessUser.user_id,
                       HousingSendLog.user_id):
            ids.update(int(row[0]) for row in session.query(column).distinct())
        return ids
    finally:
        session.close()


def recipients() -> List[int]:
    wanted = housing_users()
    subscribed = set(user_settings_store.list_subscribed_user_ids())
    return sorted(uid for uid in wanted & subscribed if uid not in EXCLUDE)


def _read_ids(path: str) -> Set[int]:
    try:
        with open(path, encoding="utf-8") as handle:
            return {int(line) for line in handle.read().split() if line.strip().lstrip("-").isdigit()}
    except OSError:
        return set()


def _log(line: str) -> None:
    with open(DONE_FILE + ".log", "a", encoding="utf-8") as handle:
        handle.write(f"{datetime.utcnow().isoformat(timespec='seconds')} {line}\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--send", action="store_true", help="справді розіслати (інакше сухий прогін)")
    parser.add_argument("--force", action="store_true", help="повторити, хоч .done уже є")
    args = parser.parse_args(argv)

    users = recipients()
    by_lang: Dict[str, int] = {}
    for uid in users:
        lang = i18n.get_lang(uid)
        lang = lang if lang in LANGS else "uk"
        by_lang[lang] = by_lang.get(lang, 0) + 1
    lengths = {lang: len(compose(lang)) for lang in LANGS}
    if any(size > TELEGRAM_LIMIT for size in lengths.values()):
        print("текст задовгий для Telegram:", lengths)
        return 1

    print({"recipients": len(users), "by_lang": by_lang, "lengths": lengths})
    if not args.send:
        for lang in LANGS:
            print(f"\n----- {lang} -----")
            print(compose(lang))
        print("\nсухий прогін: нічого не надіслано")
        return 0

    if os.path.exists(DONE_FILE) and not args.force:
        print(f"уже розсилали ({DONE_FILE}); --force, якщо справді треба ще раз")
        return 3
    from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup  # noqa: PLC0415
    from telegram.error import RetryAfter  # noqa: PLC0415

    bot = Bot(token=os.environ["BOT_TOKEN"])
    sent_path = DONE_FILE + ".sent"
    already = set() if args.force else _read_ids(sent_path)
    sent = failed = 0
    for uid in users:
        if uid in already:
            continue
        lang = i18n.get_lang(uid)
        lang = lang if lang in LANGS else "uk"
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(OPEN_BUTTON[lang], callback_data="housing:menu")]])
        text = compose(lang)
        for attempt in (1, 2):
            try:
                bot.send_message(chat_id=uid, text=text, disable_web_page_preview=True, reply_markup=markup)
                sent += 1
                _log(f"{uid} ok")
                with open(sent_path, "a", encoding="utf-8") as handle:
                    handle.write(f"{uid}\n")
                break
            except RetryAfter as exc:
                if attempt == 2:
                    failed += 1
                    _log(f"{uid} fail RetryAfter")
                    break
                time.sleep(float(getattr(exc, "retry_after", 5)) + 1)
            except Exception as exc:
                failed += 1
                _log(f"{uid} fail {type(exc).__name__}: {str(exc)[:80]}")
                print(f"failed {uid}: {type(exc).__name__}: {str(exc)[:80]}")
                break
        time.sleep(SEND_PAUSE_SECONDS)
    with open(DONE_FILE, "w", encoding="utf-8") as handle:
        handle.write(f"{datetime.utcnow().isoformat(timespec='seconds')} sent={sent} failed={failed}\n")
    print({"recipients": len(users), "sent": sent, "failed": failed})
    return 0


if __name__ == "__main__":
    sys.exit(main())
