"""Функции тарифа max (HOUSING_TIERS=1; каждая под своим выключателем HOUSING_MAX_*):

* подписка на двоих (HOUSING_MAX_GUEST): владелец приглашает второй аккаунт Telegram по ссылке
  t.me/<бот>?start=gs<код>; второй получает те же квартиры по своим поискам (user_jobs/housing_guest_store.py);
* перевод ответа арендодателя на язык человека и черновик ответа на немецком (HOUSING_MAX_REPLY);
* проверка объявления на признаки мошенничества (HOUSING_MAX_SCAM, user_jobs/housing_scam.py);
* папка заявителя PDF (HOUSING_MAX_MAPPE): это существующая «📁 Папка заявителя» (housing_mappe), здесь только
  вход из меню max.
Меню «💎 Max» открывается callback'ом housing:max:menu. Все строки uk/ru/de в translations/tiers.*.json.
"""

import html
import logging
import threading
from datetime import date
from typing import Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackContext

import i18n
from user_jobs import housing_guest_store, housing_letter_store, housing_scam, housing_text_wait, housing_tiers

logger = logging.getLogger(__name__)

REPLY_KEY = housing_text_wait.MAX_REPLY
SCAM_KEY = housing_text_wait.MAX_SCAM
MAX_INPUT = 3000
REPLY_DAILY_LIMIT = 20
_lock = threading.Lock()
_daily: Dict[tuple, int] = {}
LANG_NAME = {"uk": "Ukrainian", "ru": "Russian", "de": "German"}


def _lang(user_id: int) -> str:
    return i18n.get_lang(int(user_id))


def _t(key: str, lang: str, **kwargs) -> str:
    return i18n.t("tier." + key, lang, **kwargs)


def _back(lang: str) -> list:
    return [InlineKeyboardButton(_t("max.btn.menu", lang), callback_data="housing:max:menu")]


def _send(bot, user_id: int, text: str, keyboard=None) -> None:
    bot.send_message(chat_id=int(user_id), text=text, parse_mode="HTML", reply_markup=keyboard,
                     disable_web_page_preview=True)


def _locked(bot, user_id: int, feature: str) -> None:
    lang = _lang(user_id)
    rows = [[InlineKeyboardButton(_t("btn.choose_tier", lang), callback_data="housing:pay:start")]]
    _send(bot, user_id, i18n.t("tier.locked." + feature, lang), InlineKeyboardMarkup(rows))


# --- меню ------------------------------------------------------------------------

def has_any(user_id: int) -> bool:
    return any(housing_tiers.can(user_id, f) for f in
               (housing_tiers.INVITE, housing_tiers.REPLY, housing_tiers.SCAM))


def menu_keyboard(user_id: int, lang: str) -> InlineKeyboardMarkup:
    rows = []
    if housing_tiers.can(user_id, housing_tiers.INVITE):
        rows.append([InlineKeyboardButton(_t("max.btn.guest", lang), callback_data="housing:max:guest")])
    if housing_tiers.can(user_id, housing_tiers.MAPPE) and housing_tiers.tier_of(user_id) == housing_tiers.MAX:
        rows.append([InlineKeyboardButton(_t("max.btn.mappe", lang), callback_data="housing:mappe:menu")])
    if housing_tiers.can(user_id, housing_tiers.REPLY):
        rows.append([InlineKeyboardButton(_t("max.btn.reply", lang), callback_data="housing:max:reply")])
    if housing_tiers.can(user_id, housing_tiers.SCAM):
        rows.append([InlineKeyboardButton(_t("max.btn.scam", lang), callback_data="housing:max:scam")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")])
    return InlineKeyboardMarkup(rows)


def show_menu(bot, user_id: int) -> None:
    lang = _lang(user_id)
    if not housing_tiers.tiers_on() or not (has_any(user_id) or housing_tiers.can(user_id, housing_tiers.MAPPE)):
        _locked(bot, user_id, "max")
        return
    _send(bot, user_id, _t("max.menu", lang), menu_keyboard(user_id, lang))


# --- подписка на двоих -------------------------------------------------------------

def _invite_link(code: str) -> str:
    username = getattr(housing_letter_store, "_bot_username", None)
    return "https://t.me/%s?start=%s%s" % (username, housing_guest_store.CODE_PREFIX, code) if username else ""


def show_guest(bot, user_id: int) -> None:
    lang = _lang(user_id)
    if not housing_tiers.can(user_id, housing_tiers.INVITE):
        owner = housing_guest_store.owner_of(user_id)
        if owner is not None and housing_tiers.feature_enabled(housing_tiers.INVITE):
            _send(bot, user_id, _t("guest.you_are_guest", lang),
                  InlineKeyboardMarkup([[InlineKeyboardButton(_t("guest.btn.leave", lang), callback_data="housing:max:gleave")],
                                        _back(lang)]))
            return
        _locked(bot, user_id, "guest")
        return
    row = housing_guest_store.current_for_owner(user_id)
    if row is not None and row.status == housing_guest_store.ACTIVE:
        text = _t("guest.active", lang)
        rows = [[InlineKeyboardButton(_t("guest.btn.revoke", lang), callback_data="housing:max:grevoke")], _back(lang)]
    else:
        row = row or housing_guest_store.create_invite(user_id)
        link = _invite_link(row.code) if row is not None else ""
        text = _t("guest.invite", lang, link=html.escape(link) if link else "-")
        rows = [[InlineKeyboardButton(_t("guest.btn.revoke_invite", lang), callback_data="housing:max:grevoke")], _back(lang)]
    _send(bot, user_id, text, InlineKeyboardMarkup(rows))


def handle_start(update: Update, context: CallbackContext, payload: str) -> None:
    """t.me/<бот>?start=gs<код>: второй аккаунт принимает приглашение."""
    user_id = int(update.effective_user.id)
    lang = _lang(user_id)
    code = payload[len(housing_guest_store.CODE_PREFIX):]
    if not housing_tiers.tiers_on() or not housing_tiers.feature_enabled(housing_tiers.INVITE):
        context.bot.send_message(chat_id=user_id, text=_t("guest.unknown", lang))
        return
    from user_jobs import housing_resume_guard
    housing_resume_guard.after_free_gap(user_id)        # накопленное за время без тарифа разом не шлём
    result = housing_guest_store.accept(code, user_id)
    key = {"ok": "guest.accepted", "unknown": "guest.unknown", "own": "guest.own", "paid": "guest.paid",
           "taken": "guest.taken", "owner_ended": "guest.owner_ended"}.get(result, "guest.unknown")
    rows = [[InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")]]
    context.bot.send_message(chat_id=user_id, text=_t(key, lang), reply_markup=InlineKeyboardMarkup(rows))
    if result == "ok":
        owner = housing_guest_store.owner_of(user_id)
        if owner:
            try:
                context.bot.send_message(chat_id=owner, text=_t("guest.joined_owner", _lang(owner)))
            except Exception:
                logger.warning("Could not tell the owner %s that the guest joined", owner, exc_info=True)


# --- перевод ответа арендодателя -----------------------------------------------------

def _over_limit(user_id: int) -> bool:
    key = (int(user_id), date.today().isoformat())
    with _lock:
        _daily[key] = _daily.get(key, 0) + 1
        return _daily[key] > REPLY_DAILY_LIMIT


def _call_ai(prompt: str) -> str:
    from user_handlers import housing_letter

    return housing_letter._call_ai(prompt)


def reply_prompt(message: str, lang: str, profile: Dict[str, str]) -> str:
    person = [
        "Name: %s" % (profile.get("full_name") or "-"),
        "Haushalt: %s" % (profile.get("household") or "-"),
        "Beruf/Einkommen: %s" % (profile.get("income") or "-"),
        "Einzug ab: %s" % (profile.get("move_in") or "-"),
    ]
    return (
        "Ein Wohnungsinteressent hat die folgende Nachricht von einem Vermieter bekommen.\n"
        "Aufgabe in zwei Teilen, Ausgabe EXAKT in diesem Format:\n"
        "###UEBERSETZUNG\n<die Nachricht vollständig und sinngetreu übersetzt ins %s>\n"
        "###ANTWORT\n<kurze, höfliche Antwort auf Deutsch (Sie-Form) im Namen des Interessenten>\n\n"
        "REGELN für die Antwort:\n"
        "- Beantworte nur, was die Nachricht fragt oder anbietet; bestätige keine Termine, Beträge, Zahlungen oder Unterlagen, "
        "die der Interessent nicht genannt hat. Wo eine Angabe fehlt (z. B. Terminwunsch), setze einen Platzhalter in "
        "eckigen Klammern wie [Terminwunsch].\n"
        "- Erfinde NICHTS über den Interessenten. Verwende nur diese Angaben, wenn sie passen:\n%s\n"
        "- Verlangt die Nachricht Vorauszahlung, Kaution vor der Besichtigung oder Ausweiskopien vorab, "
        "sage höflich, dass du erst nach Besichtigung und Mietvertrag zahlst.\n"
        "- Kein Markdown, keine Erklärungen außerhalb der beiden Teile.\n\n"
        "NACHRICHT DES VERMIETERS:\n%s\n" % (LANG_NAME.get(lang, "Ukrainian"), "\n".join(person), message)
    )


def parse_reply(answer: str) -> Optional[Dict[str, str]]:
    text = answer or ""
    if "###UEBERSETZUNG" not in text or "###ANTWORT" not in text:
        return None
    head, _, reply = text.partition("###ANTWORT")
    translation = head.replace("###UEBERSETZUNG", "", 1).strip()
    reply = reply.strip()
    if not translation or not reply:
        return None
    return {"translation": translation, "reply": reply}


def ask_reply(bot, context: CallbackContext, user_id: int) -> None:
    lang = _lang(user_id)
    if not housing_tiers.can(user_id, housing_tiers.REPLY):
        _locked(bot, user_id, "reply")
        return
    housing_text_wait.claim(context.user_data, REPLY_KEY)
    context.user_data[REPLY_KEY] = True
    _send(bot, user_id, _t("reply.ask", lang, limit=MAX_INPUT), InlineKeyboardMarkup([_back(lang)]))


def do_reply(bot, user_id: int, message: str) -> None:
    lang = _lang(user_id)
    if _over_limit(user_id):
        _send(bot, user_id, _t("reply.limit", lang, n=REPLY_DAILY_LIMIT), InlineKeyboardMarkup([_back(lang)]))
        return
    profile = housing_letter_store.get_profile(user_id) or {}
    try:
        parsed = parse_reply(_call_ai(reply_prompt(message[:MAX_INPUT], lang, profile)))
    except Exception:
        logger.exception("Reply translation failed for %s", user_id)
        parsed = None
    if parsed is None:
        _send(bot, user_id, _t("reply.failed", lang), InlineKeyboardMarkup([_back(lang)]))
        return
    _send(bot, user_id, _t("reply.translation", lang) + "\n" + html.escape(parsed["translation"]))
    _send(bot, user_id, _t("reply.draft", lang) + "\n<code>" + html.escape(parsed["reply"]) + "</code>",
          InlineKeyboardMarkup([[InlineKeyboardButton(_t("reply.btn.another", lang), callback_data="housing:max:reply")],
                                _back(lang)]))


# --- проверка на мошенничество ---------------------------------------------------------

def ask_scam(bot, context: CallbackContext, user_id: int) -> None:
    lang = _lang(user_id)
    if not housing_tiers.can(user_id, housing_tiers.SCAM):
        _locked(bot, user_id, "scam")
        return
    housing_text_wait.claim(context.user_data, SCAM_KEY)
    context.user_data[SCAM_KEY] = True
    _send(bot, user_id, _t("scam.ask", lang, limit=MAX_INPUT), InlineKeyboardMarkup([_back(lang)]))


def scam_report(text: str, lang: str) -> str:
    flags = housing_scam.check(text)
    if not flags:
        return _t("scam.none", lang)
    lines = [_t("scam.found", lang, n=len(flags))]
    lines += ["▪️ " + i18n.t("tier.scam.flag." + code, lang) for code in flags]
    lines.append(_t("scam.advice", lang))
    lines.append(_t("scam.disclaimer", lang))
    return "\n".join(lines)


def do_scam(bot, user_id: int, text: str) -> None:
    lang = _lang(user_id)
    report = scam_report(text[:MAX_INPUT], lang)
    flags_none = report == _t("scam.none", lang)
    body = report if not flags_none else report + "\n\n" + _t("scam.disclaimer", lang)
    _send(bot, user_id, body, InlineKeyboardMarkup([
        [InlineKeyboardButton(_t("scam.btn.another", lang), callback_data="housing:max:scam")], _back(lang)]))


# --- вход из бота ----------------------------------------------------------------------

def handle_text(update: Update, context: CallbackContext) -> bool:
    """Текст, которого ждёт перевод ответа или проверка объявления; False, если ничего не ждём."""
    data = context.user_data
    if data is None or not update.message or not update.message.text or not update.effective_user:
        return False
    user_id = int(update.effective_user.id)
    text = update.message.text.strip()
    if data.get(REPLY_KEY):
        data.pop(REPLY_KEY, None)
        if housing_tiers.can(user_id, housing_tiers.REPLY):
            do_reply(context.bot, user_id, text)
        else:
            _locked(context.bot, user_id, "reply")
        return True
    if data.get(SCAM_KEY):
        data.pop(SCAM_KEY, None)
        if housing_tiers.can(user_id, housing_tiers.SCAM):
            do_scam(context.bot, user_id, text)
        else:
            _locked(context.bot, user_id, "scam")
        return True
    return False


def handle_callback(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    user_id = int(update.effective_user.id)
    parts = str(query.data or "").split(":")
    action = parts[2] if len(parts) > 2 else ""
    query.answer()
    bot = context.bot
    if action == "menu":
        housing_text_wait.clear_all(context.user_data)
        show_menu(bot, user_id)
    elif action == "guest":
        show_guest(bot, user_id)
    elif action == "grevoke":
        housing_guest_store.revoke(user_id)
        _send(bot, user_id, _t("guest.revoked", _lang(user_id)), InlineKeyboardMarkup([_back(_lang(user_id))]))
    elif action == "gleave":
        housing_guest_store.guest_leave(user_id)
        _send(bot, user_id, _t("guest.left", _lang(user_id)))
    elif action == "reply":
        ask_reply(bot, context, user_id)
    elif action == "scam":
        ask_scam(bot, context, user_id)
