"""Private subscriptions for Berlin DP Document e-queue availability."""

import hashlib
import json
import html
import logging
import os
import re
import uuid
from collections import Counter
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Dict, Iterable, Optional, Tuple
from zoneinfo import ZoneInfo

import pytz
import requests
from telegram.error import BadRequest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackContext, CallbackQueryHandler, CommandHandler, Filters

import i18n
from user_handlers import support
from user_jobs import admin_digest
from database import DBSession, EqueueAvailableSighting, EqueueCheckLog, EqueueStatus, EqueueSubscription


logger = logging.getLogger(__name__)

SERVICE_KEY = "dp_document_berlin"
# 17.12.2026: ДП «Документ» у боті вимкнено (запис через кабінет okk.pasport.org.ua). Повернути: DP_DOCUMENT_ENABLED=1.
ENABLED = os.getenv("DP_DOCUMENT_ENABLED", "1") != "0"
SERVICE_TITLE = "ДП Документ у Берліні"
SERVICE_URL = os.getenv(
    "PASSPORT_EQUEUE_URL",
    "https://berlin.pasport.org.ua/solutions/e-queue",
).strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
CHECK_TIMEOUT = int(os.getenv("PASSPORT_EQUEUE_TIMEOUT", "45") or 45)
ADMIN_ERROR_COOLDOWN = timedelta(hours=3)
# Скільки останніх знахідок вільних термінів показувати в меню.
SIGHTINGS_SHOWN = 3
# До 11.10.2026 розширення не вибирало послугу, а без цього сайт не пише
# «всі місця зайняті» - тож кожна відкрита сторінка записувалась як знахідка.
# Ці записи лишаються в базі, але людям показуємо лише знахідки після виправлення
# (перша справжня - 11.10.2026 08:48 за Берліном).
SIGHTINGS_RELIABLE_SINCE = datetime(2026, 10, 11, 6, 40)
# Якщо вільних термінів не бачили довше за цей строк, попереджаємо адміна:
# сама перевірка при цьому може бути цілком справною (сайт чесно каже "місць
# немає"), тож це підказка "варто глянути", а не доказ поломки.
STALE_AFTER = timedelta(hours=int(os.getenv("PASSPORT_EQUEUE_STALE_HOURS", "24") or 24))
STALE_ALERT_COOLDOWN = timedelta(hours=12)
BROWSER_ONLY = os.getenv("PASSPORT_EQUEUE_BROWSER_ONLY", "1") == "1"
BERLIN_TZ = ZoneInfo("Europe/Berlin")
# Звіт тестових тижнів: розширення перевіряє сайт раз на 30 хвилин (до 10.10.2026 - раз на 15), звідси
# очікувана кількість перевірок; сам звіт приходить адміну на 7-й і 14-й день.
CHECK_INTERVAL = timedelta(minutes=10)
REPORT_TIME = dtime(21, 0, tzinfo=pytz.timezone("Europe/Berlin"))
REPORT_DAYS = (7, 14)
REPORT_APPEARANCES_SHOWN = 15
# Відписка так скоро після сповіщення - найімовірніше людина записалась
# (або сповіщення виявилось хибним); точніше бот знати не може.
UNSUBSCRIBE_AFTER_NOTIFY = timedelta(hours=1)
# Кнопка «Я пройшов перевірку»: бот кладе запит у приймач check-Wohnung, а
# розширення забирає його на найближчому щохвилинному будильнику і робить
# позачергову перевірку з тим самим request_id - так бот знає, кому показати
# результат. Сама перевірка з очікуванням Cloudflare триває до ~2,5 хв.
CHECK_WOHNUNG_BASE_URL = os.getenv("CHECK_WOHNUNG_BASE_URL", "http://host.docker.internal:18765").rstrip("/")
MANUAL_CHECK_TIMEOUT = timedelta(minutes=8)
MANUAL_CHECK_MIN_EXTENSION = "1.7.4"
MANUAL_CHECK_TEXT_SHOWN = 700
# request_id -> chat_id запитів, на які ще не прийшов результат. Живе в памʼяті:
# після перезапуску бота відповідь просто пройде як звичайна перевірка.
_pending_manual_checks: Dict[str, int] = {}
_last_autoclick_notice_at: Optional[datetime] = None


def utc_now() -> datetime:
    return datetime.utcnow()


def _format_berlin_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BERLIN_TZ).strftime("%d.%m.%Y %H:%M")


def _allowed_user_ids() -> set:
    raw = os.getenv("PASSPORT_EQUEUE_ALLOWED_USER_IDS", "").strip()
    ids = {ADMIN_ID} if ADMIN_ID else set()
    for part in re.split(r"[,;\s]+", raw):
        if part and part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def is_allowed(user_id: Optional[int]) -> bool:
    return ENABLED and bool(user_id)


def not_allowed_key() -> str:
    return "equeue.not_allowed" if ENABLED else "equeue.disabled"


def reply_disabled(update: Update, context: CallbackContext) -> None:
    """Стара кнопка/команда після вимкнення: коротка відповідь мовою людини (з посиланням на кабінет)."""
    user = update.effective_user
    lang = i18n.get_lang(user.id) if user else "uk"
    text = i18n.t("equeue.disabled", lang)
    query = update.callback_query
    if query is not None:
        try:
            query.answer()
        except Exception:
            logger.exception("Could not answer the old callback")
        chat_id = query.message.chat_id if query.message else (user.id if user else None)
        if chat_id is not None:
            context.bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True)
    elif update.effective_message is not None:
        update.effective_message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True)


def private_home_rows(user_id: Optional[int]) -> Iterable[list]:
    if not is_allowed(user_id):
        return []
    return [[InlineKeyboardButton(i18n.t("equeue.btn.home", i18n.get_lang(user_id)), callback_data="equeue:menu")]]


def _menu_keyboard(active: bool, lang: str = "uk") -> InlineKeyboardMarkup:
    rows = []
    if active:
        rows.append([InlineKeyboardButton(i18n.t("equeue.btn.unsubscribe", lang), callback_data="equeue:unsubscribe")])
    else:
        rows.append([InlineKeyboardButton(i18n.t("equeue.btn.subscribe", lang), callback_data="equeue:subscribe")])
    rows.append([InlineKeyboardButton(i18n.t("equeue.btn.check_now", lang), callback_data="equeue:check")])
    rows.append([InlineKeyboardButton(i18n.t("equeue.btn.open_site", lang), url=SERVICE_URL)])
    rows.append([InlineKeyboardButton(i18n.t("anon.btn.back_home", lang), callback_data="anon:home")])
    from user_handlers import masters_hint as _mh      # 28.11.2026 (H5a): сверху «Зручніше на сайті»
    return _mh.with_site_row(InlineKeyboardMarkup(rows), lang, "terms_dp")


def _get_subscription(session, user_id: int) -> Optional[EqueueSubscription]:
    return (
        session.query(EqueueSubscription)
        .filter(
            EqueueSubscription.user_id == user_id,
            EqueueSubscription.service == SERVICE_KEY,
        )
        .first()
    )


def _is_active(user_id: int) -> bool:
    session = DBSession()
    try:
        row = _get_subscription(session, user_id)
        return bool(row and row.active)
    finally:
        session.close()


def _latest_status_text(user_id: int, lang: str = "uk") -> str:
    """Return the latest browser-submitted status for the service.

    Browser-only checks are global: Chrome checks the site once and posts the
    result to the bot receiver. The menu must therefore show the newest browser
    result for the service, not a possibly stale per-user subscription row.
    """
    session = DBSession()
    try:
        row = session.query(EqueueStatus).filter(EqueueStatus.service == SERVICE_KEY).first()
        if row is None or row.last_checked_at is None:
            # Рядки підписок лишаються запасним джерелом для баз, які ще не
            # бачили жодного результату після появи equeue_status.
            row = (
                session.query(EqueueSubscription)
                .filter(
                    EqueueSubscription.service == SERVICE_KEY,
                    EqueueSubscription.last_checked_at.isnot(None),
                )
                .order_by(EqueueSubscription.last_checked_at.desc())
                .first()
            )
        if not row or row.last_checked_at is None:
            return i18n.t("equeue.status.never_checked", lang)
        checked = _format_berlin_time(row.last_checked_at)
        status = row.last_status or "unknown"
        if status == "available":
            return i18n.t("equeue.status.available", lang, checked=checked)
        if status == "none":
            return i18n.t("equeue.status.none", lang, checked=checked)
        if status == "blocked":
            return i18n.t("equeue.status.blocked", lang, checked=checked)
        return i18n.t("equeue.status.other", lang, checked=checked, status=html.escape(status))
    finally:
        session.close()


def _record_available_sighting(reason: str = "") -> None:
    session = DBSession()
    try:
        session.add(EqueueAvailableSighting(
            service=SERVICE_KEY, found_at=utc_now(), reason=str(reason or "")[:500],
        ))
        session.commit()
    finally:
        session.close()


def recent_sightings(limit: int = SIGHTINGS_SHOWN) -> list:
    session = DBSession()
    try:
        rows = (
            session.query(EqueueAvailableSighting)
            .filter(
                EqueueAvailableSighting.service == SERVICE_KEY,
                EqueueAvailableSighting.found_at >= SIGHTINGS_RELIABLE_SINCE,
            )
            .order_by(EqueueAvailableSighting.found_at.desc())
            .limit(int(limit))
            .all()
        )
        return [row.found_at for row in rows]
    finally:
        session.close()


def _sightings_text(lang: str = "uk") -> str:
    """Кілька останніх моментів, коли терміни справді бачили.

    Сам по собі рядок "вільні терміни не підтверджені" не відрізняє "місць
    зараз немає" від "перевірка мовчки зламалась тиждень тому" - за списком
    останніх знахідок це видно одразу.
    """
    found = recent_sightings()
    if not found:
        return i18n.t("equeue.sightings.none", lang)
    lines = [i18n.t("equeue.sightings.title", lang)]
    lines.extend(f"• {_format_berlin_time(value)}" for value in found)
    ago_hours = int((utc_now() - found[0]).total_seconds() // 3600)
    lines.append(i18n.t("equeue.sightings.ago", lang, hours=ago_hours))
    return "\n".join(lines)


def _upsert_subscription(user) -> None:
    session = DBSession()
    try:
        now = utc_now()
        row = _get_subscription(session, user.id)
        if row is None:
            row = EqueueSubscription(
                user_id=user.id,
                username=user.username or "",
                display_name=user.full_name or "",
                service=SERVICE_KEY,
                active=True,
                last_status="new",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            row.username = user.username or ""
            row.display_name = user.full_name or ""
            row.active = True
            row.updated_at = now
        session.commit()
    finally:
        session.close()


def _deactivate_subscription(user_id: int) -> None:
    session = DBSession()
    try:
        row = _get_subscription(session, user_id)
        if row:
            row.active = False
            row.updated_at = utc_now()
            session.commit()
    finally:
        session.close()


def _render_menu(active: bool, user_id: Optional[int] = None, prefix: str = "", lang: str = "uk") -> str:
    status = i18n.t("equeue.subscription.on", lang) if active else i18n.t("equeue.subscription.off", lang)
    latest = _latest_status_text(user_id, lang) if user_id else ""
    body = i18n.t("equeue.menu.text", lang, title=html.escape(SERVICE_TITLE), status=status)
    if latest:
        body += f"\n\n{latest}"
    if user_id:
        body += f"\n\n{_sightings_text(lang)}"
    return (prefix + "\n\n" + body) if prefix else body


def show_menu(update: Update, context: CallbackContext, edit: bool = False, prefix: str = "") -> None:
    user = update.effective_user
    if not ENABLED:
        reply_disabled(update, context)
        return
    if not user or not is_allowed(user.id):
        text = i18n.t("equeue.not_allowed", i18n.get_lang(user.id) if user else "uk")
        if edit and update.callback_query:
            update.callback_query.edit_message_text(text)
        else:
            update.effective_message.reply_text(text)
        return
    lang = i18n.get_lang(user.id)
    active = _is_active(user.id)
    text = _render_menu(active, user_id=user.id, prefix=prefix, lang=lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=_menu_keyboard(active, lang))
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=_menu_keyboard(active, lang))


def _looks_like_cloudflare_challenge(text: str, status_code: int) -> bool:
    sample = text[:5000].lower()
    return (
        status_code in (403, 429, 503)
        and (
            "cf-chl" in sample
            or "cf_chl" in sample
            or "just a moment" in sample
            or "enable javascript and cookies" in sample
            or "challenges.cloudflare.com" in sample
        )
    )


def parse_availability(text: str) -> Tuple[bool, str]:
    """Return (available, reason) from visible page text.

    The site is dynamic, so this parser is intentionally conservative: it only
    returns True on explicit free-slot wording and otherwise treats the result
    as no confirmed appointments.
    """
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    negative_patterns = [
        "вільних місць немає",
        "немає вільних",
        "відсутні вільні",
        "нет свободных",
        "свободных мест нет",
        "no available",
        "no slots",
    ]
    positive_patterns = [
        "є вільні",
        "вільні місця",
        "вільні терміни",
        "доступні терміни",
        "доступний час",
        "available slots",
        "available appointments",
    ]
    if any(pattern in normalized for pattern in negative_patterns):
        return False, "на сторінці явно написано, що вільних термінів немає"
    if any(pattern in normalized for pattern in positive_patterns):
        return True, "на сторінці знайдено ознаки вільних термінів"
    return False, "вільні терміни не підтверджені"


def check_equeue_availability() -> Dict[str, object]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8,en;q=0.7",
    }
    try:
        response = requests.get(SERVICE_URL, headers=headers, timeout=CHECK_TIMEOUT)
    except requests.RequestException as exc:
        return {"ok": False, "available": False, "status": "error", "reason": str(exc)}

    text = response.text or ""
    if _looks_like_cloudflare_challenge(text, response.status_code):
        return {
            "ok": False,
            "available": False,
            "status": "blocked",
            "status_code": response.status_code,
            "reason": "сайт повернув Cloudflare-перевірку; потрібен браузерний профиль із cookies",
        }
    if response.status_code >= 400:
        return {
            "ok": False,
            "available": False,
            "status": "http_error",
            "status_code": response.status_code,
            "reason": f"HTTP {response.status_code}",
        }
    available, reason = parse_availability(text)
    return {
        "ok": True,
        "available": available,
        "status": "available" if available else "none",
        "status_code": response.status_code,
        "reason": reason,
    }


def _active_subscribers():
    session = DBSession()
    try:
        rows = (
            session.query(EqueueSubscription)
            .filter(EqueueSubscription.service == SERVICE_KEY, EqueueSubscription.active == 1)
            .all()
        )
        return [(row.user_id, row.last_status, row.last_notified_at) for row in rows]
    finally:
        session.close()


def _record_service_status(status: str, reason: str = "") -> None:
    """Зберігає останній браузерний результат незалежно від підписок.

    Раніше час писався лише в активні підписки, тож із вимкненою підпискою
    жоден рядок не оновлювався: меню показувало відмітку того моменту, коли
    підписку востаннє вмикали, і мовчазний простій виглядав як свіжа перевірка.
    """
    session = DBSession()
    try:
        row = session.query(EqueueStatus).filter(EqueueStatus.service == SERVICE_KEY).first()
        if row is None:
            row = EqueueStatus(service=SERVICE_KEY)
            session.add(row)
        row.last_checked_at = utc_now()
        row.last_status = str(status or "unknown")
        row.last_reason = str(reason or "")[:500]
        session.commit()
    finally:
        session.close()


def _update_status_for_active(status: str, notified: bool = False) -> None:
    session = DBSession()
    try:
        now = utc_now()
        rows = (
            session.query(EqueueSubscription)
            .filter(EqueueSubscription.service == SERVICE_KEY, EqueueSubscription.active == 1)
            .all()
        )
        for row in rows:
            row.last_status = status
            row.last_checked_at = now
            row.updated_at = now
            if notified:
                row.last_notified_at = now
        session.commit()
    finally:
        session.close()


CF_ALERT_EVERY = timedelta(hours=12)


def _cf_alert_path() -> str:
    return os.getenv("EQUEUE_CF_ALERT_PATH") or os.path.join("config", "equeue_cf_alert.json")


def _cf_alert_due(now) -> bool:
    """02.12.2026: мгновенное сообщение про Cloudflare с кнопкой - не чаще раза в 12 часов (метка в файле, переживает перезапуск)."""
    try:
        with open(_cf_alert_path(), encoding="utf-8") as fh:
            last = datetime.fromisoformat(json.load(fh)["sent_at"])
    except Exception:
        return True
    return now - last >= CF_ALERT_EVERY


def _cf_alert_mark(now) -> None:
    try:
        path = _cf_alert_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"sent_at": now.isoformat()}, fh)
    except Exception:
        logger.exception("Could not store the Cloudflare alert time")


def _notify_admin_error(bot, result: Dict[str, object]) -> None:
    """Попереджає адміна, коли браузерна перевірка не змогла визначити статус.

    Кулдаун звіряється з `EqueueStatus.last_admin_alert_at` - міткою САМЕ
    факту надсилання - а не з `EqueueSubscription.last_checked_at`, який
    оновлюється щоразу незалежно від статусу (див. `_update_status_for_active`).
    Раніше кулдаун звірявся якраз із цим полем, і поки статус лишався тим самим
    (наприклад, блокування Cloudflare тривало днями), "недавній" запис
    знаходився щоразу заново - адмін отримував рівно одне повідомлення при
    першому переході в проблемний стан і жодного нагадування після, аж доки
    статус хоч раз не зміниться.
    """
    if not ADMIN_ID:
        return
    now = utc_now()
    session = DBSession()
    try:
        row = session.query(EqueueStatus).filter(EqueueStatus.service == SERVICE_KEY).first()
        if row is None:
            row = EqueueStatus(service=SERVICE_KEY)
            session.add(row)
        if row.last_admin_alert_at is not None and row.last_admin_alert_at > now - ADMIN_ERROR_COOLDOWN:
            return
        status = str(result.get("status") or "")
        reason = html.escape(str(result.get("reason") or "невідома"))
        markup = None
        if status == "blocked":
            lang = i18n.get_lang(ADMIN_ID)
            text = i18n.t("equeue.admin.blocked", lang, reason=reason, url=SERVICE_URL)
            autoclick = _autoclick_line(result.get("autoclick"), lang)
            if autoclick:
                text += "\n\n" + autoclick
            markup = _cloudflare_done_keyboard(lang)
        else:
            text = (
                "⚠️ <b>Перевірка ДП Документ не виконана</b>\n\n"
                f"Причина: {reason}\n"
                f"Сайт: {SERVICE_URL}"
            )
        # 02.12.2026: сбои ДП Документ - в дневную сводку (user_jobs/admin_digest). Исключение: Cloudflare с кнопкой
        # «Я пройшов перевірку» нужен Артёму сразу (без него проверка стоит весь день) - но не чаще раза в 12 часов.
        if status == "blocked" and _cf_alert_due(now):
            try:
                bot.send_message(ADMIN_ID, text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup)
            except Exception:
                logger.exception("Could not notify admin about e-queue checker error")
                return
            _cf_alert_mark(now)
        elif not admin_digest.queue("equeue:error", text):
            return
        row.last_admin_alert_at = now
        session.commit()
    finally:
        session.close()


def _autoclick_line(info, lang: str) -> str:
    """Рядок про те, чи допомогло розширенню саме натиснути галочку Cloudflare
    (з версії 1.7.6). Порожній, якщо Cloudflare цього разу не було."""
    if not isinstance(info, dict) or not info.get("seen"):
        return ""
    clicks = int(info.get("clicks") or 0)
    if info.get("cleared") and clicks:
        return i18n.t("equeue.admin.autoclick_ok", lang, clicks=clicks)
    if clicks:
        return i18n.t("equeue.admin.autoclick_failed", lang, clicks=clicks)
    if info.get("error"):
        return i18n.t("equeue.admin.autoclick_error", lang, error=html.escape(str(info["error"])[:200]))
    return i18n.t("equeue.admin.autoclick_not_found", lang)


def _notify_admin_autoclick_passed(bot, info) -> None:
    """Пробний режим автонатискання: адмін бачить, що галочку пройдено без
    нього. Не частіше разу на ADMIN_ERROR_COOLDOWN, щоб не спамити щогодини."""
    global _last_autoclick_notice_at
    if not ADMIN_ID or not isinstance(info, dict) or not (info.get("cleared") and info.get("clicks")):
        return
    now = utc_now()
    if _last_autoclick_notice_at is not None and _last_autoclick_notice_at > now - ADMIN_ERROR_COOLDOWN:
        return
    lang = i18n.get_lang(ADMIN_ID)
    try:
        admin_digest.queue("equeue:autoclick", _autoclick_line(info, lang), kind="warn")
    except Exception:
        logger.exception("Could not notify admin about the Cloudflare auto-click")
        return
    _last_autoclick_notice_at = now


def _cloudflare_done_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(i18n.t("equeue.admin.btn.cf_done", lang), callback_data="equeue:cf_done"),
    ]])


def _request_manual_check(query, context: CallbackContext, lang: str) -> None:
    """Адмін пройшов Cloudflare вручну: просимо розширення перевірити зараз."""
    request_id = uuid.uuid4().hex[:12]
    try:
        response = requests.post(
            f"{CHECK_WOHNUNG_BASE_URL}/api/dp-document/check-request",
            json={"request_id": request_id},
            timeout=10,
        )
        ok = response.ok
    except requests.RequestException:
        logger.exception("Could not ask the extension for a DP Document check")
        ok = False
    if not ok:
        query.answer(i18n.t("equeue.admin.recheck_failed", lang), show_alert=True)
        return
    chat_id = query.message.chat_id
    _pending_manual_checks[request_id] = chat_id
    query.answer(i18n.t("equeue.admin.recheck_toast", lang))
    context.bot.send_message(chat_id, i18n.t("equeue.admin.recheck_started", lang))
    context.job_queue.run_once(
        _manual_check_timeout, MANUAL_CHECK_TIMEOUT.total_seconds(), context=request_id,
    )


def _manual_check_timeout(context: CallbackContext) -> None:
    chat_id = _pending_manual_checks.pop(context.job.context, None)
    if chat_id is None:
        return
    lang = i18n.get_lang(chat_id)
    context.bot.send_message(
        chat_id, i18n.t("equeue.admin.recheck_timeout", lang, version=MANUAL_CHECK_MIN_EXTENSION),
    )


def _send_manual_check_report(bot, chat_id: int, payload: Dict[str, object]) -> None:
    """Показує адміну, що саме побачило розширення: Cloudflare це чи
    сторінка, яку бот прочитав неправильно."""
    lang = i18n.get_lang(chat_id)
    status = str(payload.get("status") or "unknown")
    if status in ("none", "available", "blocked"):
        label = i18n.t(f"equeue.admin.result.{status}", lang)
    else:
        label = i18n.t("equeue.admin.result.other", lang, status=html.escape(status))
    text = i18n.t(
        "equeue.admin.recheck_result", lang,
        status=label,
        reason=html.escape(str(payload.get("reason") or "—")),
    )
    autoclick = _autoclick_line(payload.get("cloudflare_click"), lang)
    if autoclick:
        text += "\n\n" + autoclick
    # Текст сторінки потрібен лише тоді, коли результат незрозумілий - щоб
    # відрізнити Cloudflare від сторінки, яку розширення не змогло прочитати.
    if status not in ("none", "available"):
        text += "\n\n" + i18n.t(
            "equeue.admin.recheck_page", lang,
            title=html.escape(str(payload.get("title") or "—")),
            text=html.escape(str(payload.get("text_sample") or "").strip()[:MANUAL_CHECK_TEXT_SHOWN] or "—"),
        )
    markup = None
    if status == "blocked":
        text += "\n\n" + i18n.t("equeue.admin.recheck_still_blocked", lang)
        markup = _cloudflare_done_keyboard(lang)
    try:
        bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup)
    except Exception:
        logger.exception("Could not send the DP Document manual check report")


# 29.11.2026: по просьбе Артёма «давно не було вільних термінів» не шлём в сб, вс и пн
# (по Берлину). Первый возможный показ - вторник. Аварийные сообщения не затронуты.
STALE_ALERT_QUIET_WEEKDAYS = (5, 6, 0)


def _stale_alert_quiet_day() -> bool:
    return _to_berlin(utc_now()).weekday() in STALE_ALERT_QUIET_WEEKDAYS


def _notify_admin_stale(bot) -> None:
    """Попереджає, коли вільних термінів не бачили довше за STALE_AFTER.

    Викликається лише після успішної перевірки (сайт відповів), тож це саме
    "перевірка працює, але тиша підозріло довга", а не дубль до
    `_notify_admin_error`. Тиша може бути й правдою - місць справді нема, -
    тому текст пропонує перевірити, а не стверджує поломку.
    """
    if not ADMIN_ID or _stale_alert_quiet_day():
        return
    now = utc_now()
    found = recent_sightings(limit=1)
    quiet_since = found[0] if found else None
    if quiet_since is not None and now - quiet_since < STALE_AFTER:
        return
    session = DBSession()
    try:
        row = session.query(EqueueStatus).filter(EqueueStatus.service == SERVICE_KEY).first()
        if row is None:
            row = EqueueStatus(service=SERVICE_KEY)
            session.add(row)
        if row.last_stale_alert_at is not None and row.last_stale_alert_at > now - STALE_ALERT_COOLDOWN:
            return
        if quiet_since is None:
            since = "жодного разу за весь час спостережень"
        else:
            hours = int((now - quiet_since).total_seconds() // 3600)
            since = f"востаннє {_format_berlin_time(quiet_since)} ({hours} год тому)"
        try:
            admin_digest.queue(
                "equeue:stale",
                "🟡 <b>ДП Документ: давно не було вільних термінів</b>\n\n"
                f"Перевірка проходить успішно, але вільних місць не бачили {html.escape(since)}.\n\n"
                "Можливо, місць справді немає — але так само виглядає й перевірка, "
                "що мовчки почала читати не ту сторінку. Варто відкрити сайт руками "
                "й звірити з тим, що показує бот.\n\n"
                f"Сайт: {SERVICE_URL}",
                kind="warn",
            )
        except Exception:
            logger.exception("Could not notify admin about a stale e-queue")
            return
        row.last_stale_alert_at = now
        session.commit()
    finally:
        session.close()


def _with_site_button(keyboard: InlineKeyboardMarkup, user_id: int, section: str) -> InlineKeyboardMarkup:
    """28.11.2026 (H5a): внизу уведомления кнопка «🏠 Відкрити в Потсдамботі» (раздел терминов на сайте внутри Telegram).
    Нет ссылки Mini App или любая ошибка: клавиатура остаётся прежней."""
    try:
        from user_jobs import housing_site_buttons

        extra = housing_site_buttons.terms_keyboard(user_id, section)
        if extra is not None:
            return InlineKeyboardMarkup([list(row) for row in keyboard.inline_keyboard] + [list(row) for row in extra.inline_keyboard])
    except Exception:
        logger.exception("Could not add the site button to the terms notification")
    return keyboard


def _notify_available(bot, subscribers, result: Dict[str, object]) -> int:
    sent = 0
    for user_id, last_status, _last_notified_at in subscribers:
        if last_status == "available":
            continue
        lang = i18n.get_lang(user_id)
        # Технічна причина («після вибору послуги сайт не написав…») - для
        # адміна; підписникам досить знати, що місця є.
        text = i18n.t("equeue.notify.available", lang, title=html.escape(SERVICE_TITLE))
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(i18n.t("equeue.btn.open_queue", lang), url=SERVICE_URL)],
            [InlineKeyboardButton(i18n.t("support.btn.booked", lang), callback_data="equeue:booked")],
            [InlineKeyboardButton(i18n.t("equeue.btn.unsubscribe_short", lang), callback_data="equeue:unsubscribe")],
        ])
        keyboard = _with_site_button(keyboard, user_id, "dp")
        try:
            bot.send_message(
                user_id,
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )
            sent += 1
        except Exception:
            logger.exception("Could not notify e-queue subscriber %s", user_id)
    return sent


def _log_check(status: str, reason: str, text: str, subscribers: int, notified: int) -> None:
    normalized = re.sub(r"\s+", " ", text or "").strip()
    page_hash = hashlib.sha1(normalized.encode("utf-8")).hexdigest() if normalized else None
    session = DBSession()
    try:
        previous = (
            session.query(EqueueCheckLog.page_hash)
            .filter(EqueueCheckLog.service == SERVICE_KEY, EqueueCheckLog.page_hash.isnot(None))
            .order_by(EqueueCheckLog.checked_at.desc())
            .first()
        )
        changed = page_hash is not None and (previous is None or previous[0] != page_hash)
        session.add(EqueueCheckLog(
            service=SERVICE_KEY,
            checked_at=utc_now(),
            status=status,
            reason=str(reason or "")[:500],
            page_hash=page_hash,
            page_text=str(text)[:4000] if changed else None,
            subscribers=subscribers,
            notified=notified,
        ))
        session.commit()
    except Exception:
        # Журнал - для аналізу, він не має ламати сповіщення підписників.
        logger.exception("Could not log the DP Document check")
    finally:
        session.close()


def handle_browser_result(bot, payload: Dict[str, object]) -> Dict[str, object]:
    if payload.get("source") != SERVICE_KEY:
        return {"ok": False, "error": "unsupported source"}
    if not ENABLED:
        return {"ok": True, "ignored": "dp_document_disabled"}
    manual_chat = _pending_manual_checks.pop(str(payload.get("request_id") or ""), None)
    response = _handle_browser_result(bot, payload, quiet_admin=manual_chat is not None)
    if manual_chat is not None:
        _send_manual_check_report(bot, manual_chat, payload)
    _log_check(
        response["status"],
        str(payload.get("reason") or ""),
        str(payload.get("text_sample") or ""),
        int(response.get("subscribers") or 0),
        int(response.pop("sent", 0)),
    )
    return response


def _handle_browser_result(bot, payload: Dict[str, object], quiet_admin: bool = False) -> Dict[str, object]:
    subscribers = _active_subscribers()
    status = str(payload.get("status") or "unknown")
    result = {
        # unknown - расширение не смогло выбрать услугу: без этого сайт об отказе
        # не пишет, и такую проверку нельзя считать ни «есть», ни «нет».
        "ok": status not in {"blocked", "error", "http_error", "unknown"},
        "available": bool(payload.get("available")) or status == "available",
        "status": status,
        "reason": str(payload.get("reason") or ""),
        "autoclick": payload.get("cloudflare_click"),
    }
    _record_service_status(status, str(result["reason"]))
    if status != "blocked" and not quiet_admin:
        _notify_admin_autoclick_passed(bot, result["autoclick"])
    # A failed/blocked check is worth alerting the admin about regardless of
    # whether anyone is currently subscribed - it's an operational problem
    # with the checker itself, not something that only matters to subscribers.
    if not result["ok"]:
        # На позачергову перевірку адмін і так отримає звіт з тією ж кнопкою.
        if not quiet_admin:
            _notify_admin_error(bot, result)
        _update_status_for_active(status, notified=False)
        return {"ok": True, "subscribers": len(subscribers), "status": status}
    # Знахідка - факт про сайт, а не про підписки: пишеться навіть коли
    # підписників нема, інакше історія в меню мала б дірки саме за ті періоди,
    # коли ніхто не був підписаний.
    if result["available"]:
        _record_available_sighting(str(result["reason"]))
    else:
        _notify_admin_stale(bot)
    if not subscribers:
        _update_status_for_active(status, notified=False)
        return {"ok": True, "subscribers": 0, "status": status}
    if result["available"]:
        sent = _notify_available(bot, subscribers, result)
        _update_status_for_active(status, notified=True)
        return {"ok": True, "subscribers": len(subscribers), "status": status, "notified": True, "sent": sent}
    _update_status_for_active(status, notified=False)
    return {"ok": True, "subscribers": len(subscribers), "status": status, "notified": False}


def check_job(context: CallbackContext) -> None:
    if not ENABLED or BROWSER_ONLY:
        return
    result = check_equeue_availability()
    status = str(result.get("status") or "unknown")
    if not result.get("ok"):
        logger.warning("E-queue check failed: %s", result)
        _notify_admin_error(context.bot, result)
        _update_status_for_active(status, notified=False)
        return

    subscribers = _active_subscribers()
    if not subscribers:
        return

    if not result.get("available"):
        _update_status_for_active(status, notified=False)
        return

    _notify_available(context.bot, subscribers, result)
    _update_status_for_active(status, notified=True)


def _to_berlin(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc).astimezone(BERLIN_TZ)


def _top_counts(counter: Counter, fmt, limit: int = 8) -> str:
    items = sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return ", ".join(f"{fmt(key)} — {count}" for key, count in sorted(items))


def _appearances(rows, state: Optional[str]) -> list:
    """Моменти, коли форма запису з'явилась після "всі місця зайняті".

    Cloudflare та інші збої стан не міняють: форма, яка була до блокування й
    лишилась після нього, - це та сама поява, а не нова. Кінець появи - перша
    перевірка з "місць немає", тож тривалість - оцінка зверху з точністю до
    інтервалу перевірок.
    """
    found = []
    for row in rows:
        if row.status not in ("available", "none"):
            continue
        if row.status == "available" and state == "none":
            found.append([row.checked_at, None])
        elif row.status == "none" and state == "available" and found and found[-1][1] is None:
            found[-1][1] = row.checked_at
        state = row.status
    return found


def _blocked_episodes(rows) -> list:
    episodes = []
    start = None
    for row in rows:
        if row.status == "blocked":
            start = start or row.checked_at
        elif start is not None:
            episodes.append((start, row.checked_at))
            start = None
    if start is not None:
        episodes.append((start, rows[-1].checked_at))
    return episodes


def monitoring_report_text(lang: str = "uk", since: Optional[datetime] = None, until: Optional[datetime] = None) -> str:
    until = until or utc_now()
    session = DBSession()
    try:
        if since is None:
            first = (
                session.query(EqueueCheckLog.checked_at)
                .filter(EqueueCheckLog.service == SERVICE_KEY)
                .order_by(EqueueCheckLog.checked_at)
                .first()
            )
            if first is None:
                return i18n.t("equeue.report.empty", lang)
            since = first[0]
        rows = (
            session.query(EqueueCheckLog)
            .filter(
                EqueueCheckLog.service == SERVICE_KEY,
                EqueueCheckLog.checked_at >= since,
                EqueueCheckLog.checked_at <= until,
            )
            .order_by(EqueueCheckLog.checked_at)
            .all()
        )
        if not rows:
            return i18n.t("equeue.report.empty", lang)
        before = (
            session.query(EqueueCheckLog.status)
            .filter(
                EqueueCheckLog.service == SERVICE_KEY,
                EqueueCheckLog.checked_at < since,
                EqueueCheckLog.status.in_(("available", "none")),
            )
            .order_by(EqueueCheckLog.checked_at.desc())
            .first()
        )
        subs = session.query(EqueueSubscription).filter(EqueueSubscription.service == SERVICE_KEY).all()
    finally:
        session.close()

    weekdays = i18n.t("equeue.report.weekdays", lang).split(",")
    statuses = Counter(row.status for row in rows)
    expected = max(1, int((until - since) / CHECK_INTERVAL))
    parts = [i18n.t(
        "equeue.report.title", lang,
        start=_format_berlin_time(since), end=_format_berlin_time(until),
        days=max(1, round((until - since).total_seconds() / 86400)),
    )]

    in_period = lambda value: value is not None and since <= value <= until
    left = [row for row in subs if not row.active and in_period(row.updated_at)]
    parts.append(i18n.t(
        "equeue.report.subscribers", lang,
        active=sum(1 for row in subs if row.active),
        ever=len({row.user_id for row in subs}),
        new=sum(1 for row in subs if in_period(row.created_at)),
        left=len(left),
        left_after_notify=sum(
            1 for row in left
            if row.last_notified_at is not None
            and timedelta(0) <= row.updated_at - row.last_notified_at <= UNSUBSCRIBE_AFTER_NOTIFY
        ),
        sent=sum(row.notified or 0 for row in rows),
    ))

    other = len(rows) - statuses["none"] - statuses["available"] - statuses["blocked"]
    parts.append(i18n.t(
        "equeue.report.checks", lang,
        total=len(rows), expected=expected, coverage=min(100, round(100 * len(rows) / expected)),
        none=statuses["none"], available=statuses["available"], blocked=statuses["blocked"],
        blocked_pct=round(100 * statuses["blocked"] / len(rows)), other=other,
    ))

    episodes = _blocked_episodes(rows)
    if episodes:
        blocked_hours = Counter(_to_berlin(row.checked_at).hour for row in rows if row.status == "blocked")
        parts.append(i18n.t(
            "equeue.report.blocked", lang,
            episodes=len(episodes),
            hours=round(sum((end - start).total_seconds() for start, end in episodes) / 3600, 1),
            hours_top=_top_counts(blocked_hours, lambda hour: f"{hour:02d}:00"),
        ))
    else:
        parts.append(i18n.t("equeue.report.blocked_none", lang))

    found = _appearances(rows, before[0] if before else None)
    if found:
        starts = [_to_berlin(start) for start, _end in found]
        parts.append(i18n.t(
            "equeue.report.appearances", lang,
            count=len(found),
            by_hour=_top_counts(Counter(value.hour for value in starts), lambda hour: f"{hour:02d}–{(hour + 1) % 24:02d}", limit=24),
            by_weekday=_top_counts(Counter(value.weekday() for value in starts), lambda day: weekdays[day], limit=7),
        ))
        items = []
        for start, end in found[-REPORT_APPEARANCES_SHOWN:]:
            local = _to_berlin(start)
            when = f"{weekdays[local.weekday()]} {local.strftime('%d.%m %H:%M')}"
            if end is None:
                items.append(i18n.t("equeue.report.item_open", lang, when=when))
            else:
                minutes = int((end - start).total_seconds() // 60)
                items.append(i18n.t("equeue.report.item_closed", lang, when=when, minutes=minutes))
        parts.append(i18n.t("equeue.report.recent", lang, items="\n".join(items)))
    else:
        parts.append(i18n.t("equeue.report.appearances_none", lang))

    parts.append(i18n.t("equeue.report.page_changes", lang, count=sum(1 for row in rows if row.page_text)))
    return "\n\n".join(parts)


def stats_command(update: Update, context: CallbackContext) -> None:
    user = update.effective_user
    if not user or not ADMIN_ID or user.id != ADMIN_ID:
        return
    lang = i18n.get_lang(user.id)
    since = None
    if context.args and context.args[0].isdigit():
        since = utc_now() - timedelta(days=int(context.args[0]))
    update.effective_message.reply_text(
        monitoring_report_text(lang, since=since), parse_mode="HTML", disable_web_page_preview=True,
    )


def report_job(context: CallbackContext) -> None:
    """Звіт тестових тижнів сам приходить адміну на 7-й і 14-й день журналу."""
    if not ENABLED or not ADMIN_ID:
        return
    session = DBSession()
    try:
        first = (
            session.query(EqueueCheckLog.checked_at)
            .filter(EqueueCheckLog.service == SERVICE_KEY)
            .order_by(EqueueCheckLog.checked_at)
            .first()
        )
    finally:
        session.close()
    if first is None:
        return
    days = (_to_berlin(utc_now()).date() - _to_berlin(first[0]).date()).days
    if days not in REPORT_DAYS:
        return
    try:
        context.bot.send_message(
            ADMIN_ID, monitoring_report_text(i18n.get_lang(ADMIN_ID)),
            parse_mode="HTML", disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("Could not send the DP Document monitoring report")


def handle_callback(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    user = query.from_user
    lang = i18n.get_lang(user.id)
    if not ENABLED:
        reply_disabled(update, context)
        return
    if not is_allowed(user.id):
        query.answer(i18n.t("equeue.no_access", lang), show_alert=True)
        return
    if query.data == "equeue:menu":
        query.answer()
        show_menu(update, context, edit=True)
    elif query.data == "equeue:subscribe":
        _upsert_subscription(user)
        query.answer(i18n.t("equeue.toast.subscribed", lang))
        show_menu(update, context, edit=True, prefix=i18n.t("equeue.prefix.subscribed", lang))
    elif query.data == "equeue:unsubscribe":
        _deactivate_subscription(user.id)
        query.answer(i18n.t("equeue.toast.unsubscribed", lang))
        show_menu(update, context, edit=True, prefix=i18n.t("equeue.prefix.unsubscribed", lang))
    elif query.data == "equeue:booked":
        _deactivate_subscription(user.id)
        support.booked(query, context.bot, i18n.t("anon.btn.equeue", lang), "equeue:menu")
    elif query.data == "equeue:cf_done":
        if user.id != ADMIN_ID:
            query.answer(i18n.t("equeue.no_access", lang), show_alert=True)
            return
        _request_manual_check(query, context, lang)
    elif query.data == "equeue:check":
        if BROWSER_ONLY:
            query.answer(i18n.t("equeue.toast.showing_latest", lang))
            show_menu(update, context, edit=True, prefix=_latest_status_text(user.id, lang))
            return
        query.answer(i18n.t("equeue.toast.checking", lang))
        result = check_equeue_availability()
        if result.get("available"):
            prefix = i18n.t("equeue.prefix.available_now", lang)
        elif result.get("ok"):
            prefix = i18n.t("equeue.prefix.none_now", lang)
        else:
            prefix = i18n.t("equeue.prefix.check_failed", lang, reason=result.get('reason'))
        show_menu(update, context, edit=True, prefix=prefix)


command_handler = CommandHandler("dps_document", show_menu, Filters.chat_type.private)
callback_handler = CallbackQueryHandler(handle_callback, pattern=r"^equeue:")
stats_handler = CommandHandler("dps_stats", stats_command, Filters.chat_type.private)
