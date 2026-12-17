"""Вхід адміна в кабінет ДП Документ (okk.pasport.org.ua) - етап 1 (17.12.2026).

З 16.12.2026 запис до Берліна лише через кабінет okk.pasport.org.ua (Дія.Підпис /
BankID НБУ / ID.GOV.UA). Відкритої електронної черги більше немає, тож, як і для
e-Consul, раннер на VPS (app/dp_document_runner.py у check-Wohnung) заходить під
акаунтом адміна: бот лише показує «Потрібен вхід» з кнопкою «Отримати посилання»,
раннер доходить до monobank і присилає посилання, адмін підтверджує в застосунку.

Підписникам цей модуль нічого не шле: етап 1 лише зберігає знімки кабінету, розбір
вільних місць буде на етапі 2. Окремий тип джерела `dp_cabinet`, щоб не торкатися
e-Consul і старих сповіщень ДП Документ. Стан (login_id, id повідомлення) - рядок
`econsul_state` з source=dp_cabinet.
"""

import html
import logging
import os
from typing import Dict

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackContext, CallbackQueryHandler

import i18n
from database import DBSession, EconsulState


logger = logging.getLogger(__name__)

SOURCE = "dp_cabinet"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
CHECK_WOHNUNG_BASE_URL = os.getenv("CHECK_WOHNUNG_BASE_URL", "http://host.docker.internal:18765").rstrip("/")
LOGIN_STATUSES = {"login_needed", "login_reminder", "login_link", "login_failed", "login_done"}
# Статуси без повідомлення: лише запис у стані (сесія жива / втрачена, знімок збережено).
QUIET_STATUSES = {"session_ok", "session_lost", "snapshot_saved"}


def _get_state(session) -> EconsulState:
    row = session.query(EconsulState).filter(EconsulState.source == SOURCE).first()
    if row is None:
        row = EconsulState(source=SOURCE, baseline_done=False)
        session.add(row)
    return row


def _button(login_id: str, key: str, lang: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(i18n.t(key, lang), callback_data=f"dpcab:login:{login_id}")


def _message(status: str, payload: Dict[str, object], login_id: str, lang: str):
    if status in ("login_needed", "login_reminder"):
        key = "dpcab.admin.login_reminder" if status == "login_reminder" else "dpcab.admin.login_needed"
        return i18n.t(key, lang), InlineKeyboardMarkup([[_button(login_id, "econsul.btn.get_link", lang)]])
    if status == "login_link":
        link = str(payload.get("link") or "")
        text = i18n.t("dpcab.admin.login_link", lang)
        rows = []
        if link.startswith(("https://", "http://")):
            rows.append([InlineKeyboardButton(i18n.t("econsul.btn.login", lang), url=link)])
        else:
            text += "\n\n<code>" + html.escape(link) + "</code>"
        rows.append([_button(login_id, "econsul.btn.new_link", lang)])
        return text, InlineKeyboardMarkup(rows)
    if status == "login_failed":
        return (
            i18n.t("dpcab.admin.login_failed", lang, reason=html.escape(str(payload.get("reason") or "-"))),
            InlineKeyboardMarkup([[_button(login_id, "econsul.btn.get_link", lang)]]),
        )
    return i18n.t("dpcab.admin.login_done", lang), None


def _drop_old(bot, message_id) -> None:
    if not message_id:
        return
    try:
        bot.delete_message(ADMIN_ID, message_id)
    except Exception:
        try:
            bot.edit_message_reply_markup(ADMIN_ID, message_id, reply_markup=None)
        except Exception:
            logger.info("Could not retire the old DP cabinet login message %s", message_id)


def _handle_login(bot, state: EconsulState, status: str, payload: Dict[str, object]) -> None:
    if not ADMIN_ID:
        return
    lang = i18n.get_lang(ADMIN_ID)
    login_id = str(payload.get("login_id") or "")
    text, keyboard = _message(status, payload, login_id, lang)
    same_login = bool(state.login_id == login_id and state.login_message_id)
    edited = False
    if status in ("login_reminder", "login_link"):
        # Нове повідомлення сповіщає телефон, а посилання живе лічені хвилини.
        _drop_old(bot, state.login_message_id)
        same_login = False
    if same_login:
        try:
            bot.edit_message_text(
                text, chat_id=ADMIN_ID, message_id=state.login_message_id,
                parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True,
            )
            edited = True
        except Exception as exc:
            if "Message is not modified" in str(exc):
                edited = True
            else:
                logger.exception("Could not update the DP cabinet login message")
    if not edited:
        try:
            message = bot.send_message(
                ADMIN_ID, text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("Could not send the DP cabinet login message")
            return
        state.login_id = login_id
        state.login_message_id = getattr(message, "message_id", None)
    if status == "login_done":
        state.login_id = None
        state.login_message_id = None


def handle_browser_result(bot, payload: Dict[str, object]) -> Dict[str, object]:
    if payload.get("source") != SOURCE:
        return {"ok": False, "error": "unsupported source"}
    status = str(payload.get("status") or "unknown")
    if status not in LOGIN_STATUSES and status not in QUIET_STATUSES:
        return {"ok": False, "error": f"unsupported status {status}"}
    session = DBSession()
    try:
        state = _get_state(session)
        state.last_status = status
        state.last_reason = str(payload.get("reason") or "")[:500]
        if status in LOGIN_STATUSES:
            _handle_login(bot, state, status, payload)
        session.commit()
    finally:
        session.close()
    return {"ok": True, "status": status}


def request_login_link(login_id: str) -> bool:
    """Передає раннеру (через приймач check-Wohnung) «йди по посилання»."""
    try:
        response = requests.post(
            f"{CHECK_WOHNUNG_BASE_URL}/api/dp-cabinet/login-request", json={"login_id": login_id}, timeout=10,
        )
        return response.ok
    except requests.RequestException:
        logger.exception("Could not ask the runner for a DP cabinet login link")
        return False


def handle_callback(update, context: CallbackContext) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    lang = i18n.get_lang(user.id)
    if user.id != ADMIN_ID:
        query.answer()
        return
    ok = request_login_link(query.data[len("dpcab:login:"):])
    query.answer(i18n.t("econsul.toast.link_coming" if ok else "econsul.toast.link_failed", lang), show_alert=not ok)
    if ok:
        try:
            query.edit_message_text(i18n.t("dpcab.admin.link_coming", lang), parse_mode="HTML")
        except Exception:
            logger.exception("Could not mark the DP cabinet login message as pending")


callback_handler = CallbackQueryHandler(handle_callback, pattern=r"^dpcab:login:")
