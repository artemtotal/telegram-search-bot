"""Підписки на вільні терміни посольства України в Берліні (e-Consul).

Розклад читає Chrome-розширення під акаунтом адміна (e-Consul віддає його лише
після входу через Дію/BankID), рахує вільні часи й шле по днях у той самий
приймач, що й ДП Документ. Люди тут лише підписуються й отримують
сповіщення - записуються вони самі під своїм входом, бот їхніх даних не бачить.
"""

import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import requests

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackContext, CallbackQueryHandler, CommandHandler, Filters

import i18n
from user_handlers import support
from user_jobs import admin_digest
from database import (
    DBSession,
    EconsulDay,
    EconsulService,
    EconsulSnapshot,
    EconsulState,
    EqueueAvailableSighting,
    EqueueSubscription,
)


logger = logging.getLogger(__name__)

SOURCE = "econsul_berlin"
SUB_PREFIX = SOURCE + ":"
SUB_ALL = SUB_PREFIX + "*"
BOOKING_URL = "https://e-consul.gov.ua/"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
BERLIN_TZ = ZoneInfo("Europe/Berlin")
# Поки розрахунок не звірено з сайтом, меню бачать тільки адмін і перелічені ID.
PUBLIC = os.getenv("ECONSUL_PUBLIC", "0") == "1"
# 17.12.2026: посольство (e-Consul) у боті вимкнено. Повернути: ECONSUL_ENABLED=1.
ENABLED = os.getenv("ECONSUL_ENABLED", "1") != "0"
ADMIN_ALERT_COOLDOWN = timedelta(hours=3)
# Перевірка йде кілька разів на день лише в будні (вхід треба підтверджувати),
# тож і нічна, і вихідна пауза - норма; «застаріло» - лише після кількох днів.
STALE_AFTER = timedelta(days=3)
SIGHTINGS_SHOWN = 3
LIFETIME_WINDOW = timedelta(days=14)
LIFETIME_MIN_EPISODES = 3
DAYS_PER_SERVICE_IN_NOTIFY = 5
BROKEN_STATUSES = {"auth_required", "error"}
# Скільки разів на день перевіряти залежно від кількості людей із підпискою
# (рішення Артёма 27.10.2026): кожна перевірка - вхід через monobank. Години -
# берлінські, ті самі вікна, де з'являлися нові дати (див. econsul_snapshot).
# Нікого немає - запрошень увійти бот адміну не шле, перевірки стоять.
SCHEDULE_FULL = [6, 11, 16, 20]
SCHEDULE_FEW = [6, 20]
FEW_PEOPLE = int(os.getenv("ECONSUL_FEW_PEOPLE", "5") or 5)
_pushed_hours: Optional[List[int]] = None


def utc_now() -> datetime:
    return datetime.utcnow()


def _berlin(value: datetime, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BERLIN_TZ).strftime(fmt)


def _date_dot(value: str) -> str:
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return value


def _allowed_user_ids() -> set:
    raw = os.getenv("ECONSUL_ALLOWED_USER_IDS", "").strip()
    ids = {ADMIN_ID} if ADMIN_ID else set()
    for part in re.split(r"[,;\s]+", raw):
        if part and part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def is_allowed(user_id: Optional[int]) -> bool:
    if not user_id or not ENABLED:
        return False
    return PUBLIC or user_id in _allowed_user_ids()


def not_allowed_key() -> str:
    return "econsul.not_allowed" if ENABLED else "econsul.disabled"


def reply_disabled(update: Update, context: CallbackContext) -> None:
    """Стара кнопка/команда після вимкнення: коротка відповідь мовою людини."""
    user = update.effective_user
    lang = i18n.get_lang(user.id) if user else "uk"
    text = i18n.t("econsul.disabled", lang)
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
    return [[InlineKeyboardButton(i18n.t("econsul.btn.home", i18n.get_lang(user_id)), callback_data="econsul:menu")]]


def _parse_iso(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


# --- стан і підписки ---

def _get_state(session) -> EconsulState:
    row = session.query(EconsulState).filter(EconsulState.source == SOURCE).first()
    if row is None:
        row = EconsulState(source=SOURCE, baseline_done=False)
        session.add(row)
    return row


def _user_subscriptions(session, user_id: int) -> Dict[str, EqueueSubscription]:
    rows = (
        session.query(EqueueSubscription)
        .filter(EqueueSubscription.user_id == user_id, EqueueSubscription.service.like(SUB_PREFIX + "%"))
        .all()
    )
    return {row.service: row for row in rows}


def _active_codes(rows: Dict[str, EqueueSubscription]) -> set:
    """`{'*'}` для «усі послуги», інакше коди вибраних послуг."""
    return {service[len(SUB_PREFIX):] for service, row in rows.items() if row.active}


def _set_subscription(session, user, service: str, active: bool) -> None:
    now = utc_now()
    row = (
        session.query(EqueueSubscription)
        .filter(EqueueSubscription.user_id == user.id, EqueueSubscription.service == service)
        .first()
    )
    if row is None:
        if not active:
            return
        row = EqueueSubscription(
            user_id=user.id,
            service=service,
            created_at=now,
        )
        session.add(row)
    row.username = user.username or ""
    row.display_name = user.full_name or ""
    row.active = active
    row.updated_at = now


def _served_services(session) -> List[EconsulService]:
    return (
        session.query(EconsulService)
        .filter(EconsulService.served == 1)
        .order_by(EconsulService.name)
        .all()
    )


# --- приймання результату з браузера ---

def _day_line(day: Dict[str, object], lang: str) -> str:
    return i18n.t(
        "econsul.notify.day", lang,
        date=_date_dot(str(day["date"])), first=html.escape(str(day.get("first") or "")), count=day["count"],
    )


def _update_services(session, services: List[dict], now: datetime) -> None:
    seen = set()
    for item in services:
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        seen.add(code)
        days = sorted(
            (day for day in item.get("days") or [] if int(day.get("count") or 0) > 0 and day.get("date")),
            key=lambda day: str(day["date"]),
        )
        row = session.query(EconsulService).filter(EconsulService.code == code).first()
        if row is None:
            row = EconsulService(code=code)
            session.add(row)
        row.name = str(item.get("name") or code)[:300]
        row.minutes = int(item.get("minutes") or 0) or None
        row.served = bool(item.get("served", True))
        row.free_count = sum(int(day["count"]) for day in days)
        row.nearest = f"{days[0]['date']} {days[0].get('first') or ''}".strip() if days else None
        row.updated_at = now
    if seen:
        session.query(EconsulService).filter(~EconsulService.code.in_(seen)).delete(synchronize_session=False)


def _track_days(session, services: List[dict], now: datetime, baseline: bool) -> Dict[str, List[dict]]:
    """Оновлює епізоди доступності; повертає нові дні по кодах послуг."""
    fresh: Dict[str, List[dict]] = {}
    current = {}
    for item in services:
        code = str(item.get("code") or "").strip()
        if not code:
            continue
        for day in item.get("days") or []:
            count = int(day.get("count") or 0)
            if count > 0 and day.get("date"):
                current[(code, str(day["date"]))] = {"date": str(day["date"]), "count": count, "first": day.get("first")}

    open_rows = session.query(EconsulDay).filter(EconsulDay.gone_at.is_(None)).all()
    by_key = {(row.service_code, row.date): row for row in open_rows}
    for key, row in by_key.items():
        if key not in current:
            row.gone_at = now
    for (code, date), day in sorted(current.items()):
        row = by_key.get((code, date))
        if row is None:
            row = EconsulDay(service_code=code, date=date, first_seen_at=now, notified_count=0)
            session.add(row)
        row.count = day["count"]
        row.first_time = str(day.get("first") or "")
        if baseline:
            row.notified_count = max(row.notified_count or 0, row.count)
            continue
        if row.count > (row.notified_count or 0):
            fresh.setdefault(code, []).append(day)
            row.notified_count = row.count
    return fresh


def _record_sighting(fresh: Dict[str, List[dict]], names: Dict[str, str]) -> None:
    summary = "; ".join(
        f"{names.get(code, code)}: {', '.join(_date_dot(day['date']) for day in days[:3])}"
        for code, days in fresh.items()
    )
    session = DBSession()
    try:
        session.add(EqueueAvailableSighting(service=SOURCE, found_at=utc_now(), reason=summary[:500]))
        session.commit()
    finally:
        session.close()


def _subscribers_for(fresh: Dict[str, List[dict]]) -> Dict[int, set]:
    session = DBSession()
    try:
        rows = (
            session.query(EqueueSubscription)
            .filter(EqueueSubscription.service.like(SUB_PREFIX + "%"), EqueueSubscription.active == 1)
            .all()
        )
        wanted: Dict[int, set] = {}
        for row in rows:
            code = row.service[len(SUB_PREFIX):]
            codes = set(fresh) if code == "*" else ({code} & set(fresh))
            if codes:
                wanted.setdefault(row.user_id, set()).update(codes)
        return wanted
    finally:
        session.close()


def active_people() -> int:
    """Скільки різних людей має хоч одну активну підписку на посольство."""
    session = DBSession()
    try:
        rows = (
            session.query(EqueueSubscription.user_id)
            .filter(EqueueSubscription.service.like(SUB_PREFIX + "%"), EqueueSubscription.active == 1)
            .distinct()
            .all()
        )
        return len(rows)
    finally:
        session.close()


def wanted_hours(people: int) -> List[int]:
    return SCHEDULE_FULL if people >= FEW_PEOPLE else SCHEDULE_FEW


def push_schedule(hours: List[int]) -> bool:
    try:
        response = requests.post(
            f"{CHECK_WOHNUNG_BASE_URL}/api/econsul/schedule", json={"hours": hours}, timeout=10,
        )
        return response.ok
    except requests.RequestException:
        logger.warning("Could not push the e-Consul schedule %s", hours, exc_info=True)
        return False


def schedule_job(context) -> None:
    """Раз на пів години: розклад перевірок за кількістю підписників.
    Надсилає приймачу check-Wohnung лише зміни (і раз після старту бота)."""
    global _pushed_hours
    if not ENABLED:
        return
    hours = wanted_hours(active_people())
    if hours != _pushed_hours and push_schedule(hours):
        logger.info("e-Consul schedule set to %s", hours)
        _pushed_hours = hours


def _notify_text(fresh: Dict[str, List[dict]], codes: set, names: Dict[str, str], institution: str, lang: str) -> str:
    parts = [i18n.t("econsul.notify.title", lang, institution=html.escape(institution))]
    for code in sorted(codes, key=lambda item: names.get(item, item)):
        days = sorted(fresh[code], key=lambda day: day["date"])
        lines = [f"\n<b>{html.escape(names.get(code, code))}</b>"]
        lines.extend(_day_line(day, lang) for day in days[:DAYS_PER_SERVICE_IN_NOTIFY])
        if len(days) > DAYS_PER_SERVICE_IN_NOTIFY:
            lines.append(i18n.t("econsul.notify.more", lang, count=len(days) - DAYS_PER_SERVICE_IN_NOTIFY))
        parts.append("\n".join(lines))
    parts.append("\n" + i18n.t("econsul.notify.footer", lang))
    return "\n".join(parts)


def _booked_callback(codes: Iterable[str]) -> str:
    """«✅ Я записався» несе коди послуг цього сповіщення, щоб далі спитати:
    відписати лише від них чи від усіх. Telegram дає 64 байти на callback -
    якщо коди не вміщаються, питання буде без «лише від цих»."""
    data = "econsul:bk:" + ",".join(sorted(codes))
    return data if len(data.encode()) <= 64 else "econsul:bk:"


def _codes_from(data: str, prefix: str) -> set:
    return {code for code in data[len(prefix):].split(",") if code and code != "*"}


def _unsubscribe_codes(session, user, codes: set) -> None:
    """Відписує лише від `codes`. Хто підписаний на «усі послуги», той далі
    отримує решту обслуговуваних послуг - уже окремими підписками."""
    active = _active_codes(_user_subscriptions(session, user.id))
    if "*" in active:
        _set_subscription(session, user, SUB_ALL, False)
        for service in _served_services(session):
            if service.code not in codes:
                _set_subscription(session, user, SUB_PREFIX + service.code, True)
        return
    for code in codes:
        _set_subscription(session, user, SUB_PREFIX + code, False)


def _booked_choice_keyboard(codes: set, lang: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            i18n.t("econsul.booked.only_these", lang, names=_service_names(codes, lang)[:40]),
            callback_data=_booked_callback(codes).replace("econsul:bk:", "econsul:bko:", 1),
        )],
        [InlineKeyboardButton(i18n.t("econsul.booked.all", lang), callback_data="econsul:bka")],
    ]
    return InlineKeyboardMarkup(rows)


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


def _notify_subscribers(bot, fresh: Dict[str, List[dict]], names: Dict[str, str], institution: str) -> int:
    sent = 0
    for user_id, codes in _subscribers_for(fresh).items():
        lang = i18n.get_lang(user_id)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(i18n.t("econsul.btn.book", lang), url=BOOKING_URL)],
            [InlineKeyboardButton(i18n.t("support.btn.booked", lang), callback_data=_booked_callback(codes))],
            [InlineKeyboardButton(i18n.t("econsul.btn.settings", lang), callback_data="econsul:menu")],
        ])
        keyboard = _with_site_button(keyboard, user_id, "consul")
        try:
            bot.send_message(
                user_id,
                _notify_text(fresh, codes, names, institution, lang),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )
            sent += 1
        except Exception:
            logger.exception("Could not notify e-Consul subscriber %s", user_id)
    return sent


def _send_admin(bot, key: str, **kwargs) -> bool:
    if not ADMIN_ID:
        return False
    if key == "econsul.admin.recovered":
        return True   # 02.12.2026: «снова работает» - не повод для сообщения; сводка сама покажет «уже прошло»
    try:
        # 02.12.2026: сбои e-Consul не мгновенно, а в дневную сводку (user_jobs/admin_digest).
        admin_digest.queue("econsul:" + key.rsplit(".", 1)[-1], i18n.t(key, i18n.get_lang(ADMIN_ID), **kwargs))
        return True
    except Exception:
        logger.exception("Could not send e-Consul admin alert %s", key)
        return False


LOGIN_STATUSES = {"login_needed", "login_reminder", "login_link", "login_failed", "login_done", "login_timeout"}
CHECK_WOHNUNG_BASE_URL = os.getenv("CHECK_WOHNUNG_BASE_URL", "http://host.docker.internal:18765").rstrip("/")


def _request_button(login_id: str, key: str, lang: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(i18n.t(key, lang), callback_data=f"econsul:login:{login_id}")


def _login_message(status: str, payload: Dict[str, object], login_id: str, lang: str):
    """Текст і кнопки повідомлення входу для кожного кроку."""
    minutes = int(payload.get("wait_minutes") or 40)
    if status in ("login_needed", "login_reminder"):
        key = "econsul.admin.login_reminder" if status == "login_reminder" else "econsul.admin.login_needed"
        since = _parse_iso(payload.get("since")) or utc_now()
        return (
            i18n.t(key, lang, minutes=minutes, since=_berlin(since)),
            InlineKeyboardMarkup([[_request_button(login_id, "econsul.btn.get_link", lang)]]),
        )
    if status == "login_link":
        link = str(payload.get("link") or "")
        text = i18n.t("econsul.admin.login_link", lang)
        rows = []
        if link.startswith(("https://", "http://")):
            rows.append([InlineKeyboardButton(i18n.t("econsul.btn.login", lang), url=link)])
        else:
            text += "\n\n<code>" + html.escape(link) + "</code>"
        rows.append([_request_button(login_id, "econsul.btn.new_link", lang)])
        return text, InlineKeyboardMarkup(rows)
    if status == "login_failed":
        return (
            i18n.t("econsul.admin.login_failed", lang, reason=html.escape(str(payload.get("reason") or "—"))),
            InlineKeyboardMarkup([[_request_button(login_id, "econsul.btn.get_link", lang)]]),
        )
    key = "econsul.admin.login_done" if status == "login_done" else "econsul.admin.login_timeout"
    return i18n.t(key, lang, minutes=minutes), None


def _handle_login(bot, state: EconsulState, status: str, payload: Dict[str, object]) -> None:
    """Одне повідомлення адміну на спробу входу, далі тільки правки.

    Запит BankID живе лічені хвилини, тож розширення йде до monobank лише коли
    адмін натисне «Отримати посилання» - і посилання приходить свіжим.
    """
    if not ADMIN_ID:
        return
    lang = i18n.get_lang(ADMIN_ID)
    login_id = str(payload.get("login_id") or "")
    text, keyboard = _login_message(status, payload, login_id, lang)
    same_login = state.login_id == login_id and state.login_message_id
    edited = False
    # 18.11.2026 (адмін): готове посилання теж приходить НОВИМ повідомленням, а не
    # правкою «⏳ Готую посилання…» - правка не дає сповіщення, і посилання, що
    # живе кілька хвилин, лишалося непоміченим.
    if status in ("login_reminder", "login_link"):
        # Нагадування в годину розкладу: старе повідомлення прибираємо, щоб у
        # чаті висіло одне, а нове спливає сповіщенням. Без нього вхід, не
        # підтверджений 05.10, мовчки зупинив перевірки на три тижні.
        if state.login_message_id:
            try:
                bot.delete_message(ADMIN_ID, state.login_message_id)
            except Exception:
                # Старше 48 год Telegram видаляти не дає - тоді хоча б знімаємо кнопки.
                try:
                    bot.edit_message_reply_markup(ADMIN_ID, state.login_message_id, reply_markup=None)
                except Exception:
                    logger.info("Could not retire the old e-Consul login message %s", state.login_message_id)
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
                logger.exception("Could not update the e-Consul login message")
    if not edited and status in ("login_needed", "login_reminder", "login_link", "login_failed"):
        try:
            message = bot.send_message(
                ADMIN_ID, text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True,
            )
        except Exception:
            logger.exception("Could not send the e-Consul login message")
            return
        state.login_id = login_id
        state.login_message_id = getattr(message, "message_id", None)
    if status in ("login_done", "login_timeout"):
        state.login_id = None
        state.login_message_id = None


def request_login_link(login_id: str) -> bool:
    """Передає розширенню (через приймач check-Wohnung) «йди по посилання»."""
    try:
        response = requests.post(
            f"{CHECK_WOHNUNG_BASE_URL}/api/econsul/login-request", json={"login_id": login_id}, timeout=10,
        )
        return response.ok
    except requests.RequestException:
        logger.exception("Could not ask the extension for an e-Consul login link")
        return False


def _record_snapshot(session, services: List[dict], now: datetime) -> None:
    compact = [
        {"code": str(item.get("code")), "days": [
            [str(day.get("date")), int(day.get("count") or 0), str(day.get("first") or "")]
            for day in item.get("days") or [] if int(day.get("count") or 0) > 0
        ]}
        for item in services if item.get("served", True)
    ]
    session.add(EconsulSnapshot(checked_at=now, services=json.dumps(compact, ensure_ascii=False)))


def handle_browser_result(bot, payload: Dict[str, object]) -> Dict[str, object]:
    if payload.get("source") != SOURCE:
        return {"ok": False, "error": "unsupported source"}
    if not ENABLED:
        return {"ok": True, "ignored": "econsul_disabled"}
    status = str(payload.get("status") or "unknown")
    reason = str(payload.get("reason") or "")
    now = utc_now()
    session = DBSession()
    try:
        state = _get_state(session)
        if status in ("login_needed", "login_reminder", "auth_required") and active_people() == 0:
            # Ніхто не підписаний - не просимо адміна входити через monobank.
            # Розширення чекатиме входу; з першим підписником нагадування
            # знову прийде в годину розкладу.
            return {"ok": True, "status": status, "suppressed": "no subscribers"}
        if status in LOGIN_STATUSES:
            _handle_login(bot, state, status, payload)
            session.commit()
            return {"ok": True, "status": status}
        previous = state.last_status
        state.last_checked_at = now
        state.last_status = status
        state.last_reason = reason[:500]
        token_expires_at = _parse_iso(payload.get("token_expires_at"))
        if token_expires_at is not None:
            state.token_expires_at = token_expires_at

        if status != "ok":
            # Поломка після вдалої перевірки - новина завжди; кулдаун стримує
            # лише повтори, поки перевірка так і лежить. Інакше свіжий вихід з
            # e-Consul мовчки ховався за кулдауном попередньої тривоги.
            alert_due = (
                previous == "ok"
                or state.last_admin_alert_at is None
                or state.last_admin_alert_at <= now - ADMIN_ALERT_COOLDOWN
            )
            key = "econsul.admin.auth_required" if status == "auth_required" else "econsul.admin.error"
            if alert_due and _send_admin(bot, key, reason=html.escape(reason or "—"), url=BOOKING_URL):
                state.last_admin_alert_at = now
            session.commit()
            return {"ok": True, "status": status}

        if previous in BROKEN_STATUSES and state.last_admin_alert_at is not None:
            _send_admin(bot, "econsul.admin.recovered")
        state.last_admin_alert_at = None
        state.last_ok_at = now
        institution = payload.get("institution") or {}
        if isinstance(institution, dict) and institution.get("name"):
            state.institution_name = str(institution["name"])[:300]
        services = [item for item in payload.get("services") or [] if isinstance(item, dict)]
        baseline = not state.baseline_done
        _update_services(session, services, now)
        _record_snapshot(session, services, now)
        fresh = _track_days(session, services, now, baseline)
        state.baseline_done = True
        institution_name = state.institution_name or i18n.t("econsul.default_institution", "uk")
        session.commit()
    finally:
        session.close()

    if not fresh:
        return {"ok": True, "status": status, "baseline": baseline, "new_days": 0}
    names = {str(item.get("code")): str(item.get("name") or item.get("code")) for item in services}
    _record_sighting(fresh, names)
    sent = _notify_subscribers(bot, fresh, names, institution_name)
    return {
        "ok": True,
        "status": status,
        "new_days": sum(len(days) for days in fresh.values()),
        "notified": sent,
    }


# --- меню ---

def _duration_text(delta: timedelta, lang: str) -> str:
    minutes = max(int(delta.total_seconds() // 60), 1)
    if minutes < 60:
        return i18n.t("econsul.duration.minutes", lang, minutes=minutes)
    return i18n.t("econsul.duration.hours", lang, hours=minutes // 60, minutes=minutes % 60)


def typical_lifetime(session, now: Optional[datetime] = None) -> Optional[timedelta]:
    """Медіана того, скільки дата лишалась вільною, поки її не розібрали.

    Дні, що зникли лише тому, що настали (перевірка рахує від завтра), сюди не
    входять - їх ніхто не розбирав.
    """
    now = now or utc_now()
    rows = (
        session.query(EconsulDay)
        .filter(EconsulDay.gone_at.isnot(None), EconsulDay.gone_at >= now - LIFETIME_WINDOW)
        .all()
    )
    durations = []
    for row in rows:
        gone_day = _berlin(row.gone_at, "%Y-%m-%d")
        if row.date <= (datetime.strptime(gone_day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d"):
            continue
        durations.append((row.gone_at - row.first_seen_at).total_seconds())
    if len(durations) < LIFETIME_MIN_EPISODES:
        return None
    return timedelta(seconds=median(durations))


def _status_text(state: Optional[EconsulState], lang: str) -> str:
    if state is None or state.last_checked_at is None:
        return i18n.t("econsul.status.never_checked", lang)
    if state.last_status in BROKEN_STATUSES:
        since = _berlin(state.last_ok_at) if state.last_ok_at else "—"
        return i18n.t("econsul.status.broken", lang, since=since)
    if state.last_ok_at is None or utc_now() - state.last_ok_at > STALE_AFTER:
        return i18n.t("econsul.status.stale", lang, checked=_berlin(state.last_ok_at) if state.last_ok_at else "—")
    return i18n.t("econsul.status.ok", lang, checked=_berlin(state.last_ok_at))


def _free_text(services: List[EconsulService], lang: str) -> str:
    free = [service for service in services if service.free_count]
    if not services:
        return ""
    if not free:
        return i18n.t("econsul.free.nothing", lang)
    lines = [i18n.t("econsul.free.title", lang)]
    for service in free:
        date, _, time = (service.nearest or "").partition(" ")
        lines.append(i18n.t(
            "econsul.free.line", lang,
            name=html.escape(service.name), nearest=f"{_date_dot(date)} {time}".strip(), count=service.free_count,
        ))
    return "\n".join(lines)


def _sightings_text(session, lang: str) -> str:
    rows = (
        session.query(EqueueAvailableSighting)
        .filter(EqueueAvailableSighting.service == SOURCE)
        .order_by(EqueueAvailableSighting.found_at.desc())
        .limit(SIGHTINGS_SHOWN)
        .all()
    )
    if not rows:
        return i18n.t("econsul.sightings.none", lang)
    lines = [i18n.t("econsul.sightings.title", lang)]
    lines.extend(f"• {_berlin(row.found_at)}" for row in rows)
    return "\n".join(lines)


def _short(name: str, limit: int = 48) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def _nearest_text(service: Optional[EconsulService], lang: str) -> str:
    if service is None or not service.free_count or not service.nearest:
        return i18n.t("econsul.subs.nothing_free", lang)
    date, _, time = service.nearest.partition(" ")
    return i18n.t("econsul.subs.nearest", lang, nearest=f"{_date_dot(date)} {time}".strip())


def _subscriptions_block(session, codes: set, lang: str) -> str:
    if not codes:
        return i18n.t("econsul.subs.empty", lang)
    lines = [i18n.t("econsul.subs.title", lang)]
    if "*" in codes:
        lines.append(i18n.t("econsul.subs.all_line", lang))
        return "\n".join(lines)
    services = {row.code: row for row in session.query(EconsulService).all()}
    for code in sorted(codes, key=lambda item: (services[item].name if item in services else item)):
        service = services.get(code)
        name = html.escape(service.name if service else code)
        lines.append(f"• <b>{name}</b> — {_nearest_text(service, lang)}")
    return "\n".join(lines)


def _home_keyboard(codes: set, lang: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(i18n.t("econsul.btn.add", lang), callback_data="econsul:add")]]
    if codes:
        rows.append([InlineKeyboardButton(i18n.t("econsul.btn.manage", lang), callback_data="econsul:manage")])
    rows.append([InlineKeyboardButton(i18n.t("econsul.btn.free", lang), callback_data="econsul:free")])
    rows.append([InlineKeyboardButton(i18n.t("econsul.btn.open_site", lang), url=BOOKING_URL)])
    rows.append([InlineKeyboardButton(i18n.t("anon.btn.back_home", lang), callback_data="anon:home")])
    from user_handlers import masters_hint as _mh      # 28.11.2026 (H5a): сверху «Зручніше на сайті»
    return _mh.with_site_row(InlineKeyboardMarkup(rows), lang, "terms_consul")


def render_menu(user_id: int, lang: str, prefix: str = ""):
    """Головний екран: коротко статус і власні підписки, без переліку всіх послуг."""
    session = DBSession()
    try:
        state = session.query(EconsulState).filter(EconsulState.source == SOURCE).first()
        codes = _active_codes(_user_subscriptions(session, user_id))
        institution = (state.institution_name if state else None) or i18n.t("econsul.default_institution", lang)
        blocks = [
            i18n.t("econsul.menu.text", lang, institution=html.escape(institution)),
            _status_text(state, lang),
            _subscriptions_block(session, codes, lang),
        ]
        if session.query(EqueueAvailableSighting).filter(EqueueAvailableSighting.service == SOURCE).count():
            blocks.append(_sightings_text(session, lang))
        lifetime = typical_lifetime(session)
        if lifetime is not None:
            blocks.append(i18n.t("econsul.lifetime", lang, duration=_duration_text(lifetime, lang)))
        text = "\n\n".join(block for block in blocks if block)
        if prefix:
            text = prefix + "\n\n" + text
        return text, _home_keyboard(codes, lang)
    finally:
        session.close()


def render_picker(user_id: int, lang: str, picked: set):
    """Вибір послуг для нової підписки: галочки, внизу одна кнопка «Підписатися»."""
    session = DBSession()
    try:
        codes = _active_codes(_user_subscriptions(session, user_id))
        back = [InlineKeyboardButton(i18n.t("econsul.btn.cancel", lang), callback_data="econsul:menu")]
        if "*" in codes:
            return i18n.t("econsul.pick.already_all", lang), InlineKeyboardMarkup([back])
        services = [service for service in _served_services(session) if service.code not in codes]
        if not services:
            return i18n.t("econsul.pick.nothing_left", lang), InlineKeyboardMarkup([back])
        rows = [[InlineKeyboardButton(i18n.t("econsul.btn.pick_all", lang), callback_data="econsul:add_all")]]
        for service in services:
            callback = f"econsul:p:{service.code}"
            if len(callback.encode("utf-8")) > 64:
                continue
            mark = "✅" if service.code in picked else "▫️"
            rows.append([InlineKeyboardButton(f"{mark} {_short(service.name)}", callback_data=callback)])
        chosen = [code for code in picked if any(service.code == code for service in services)]
        if chosen:
            rows.append([InlineKeyboardButton(
                i18n.t("econsul.btn.subscribe", lang, count=len(chosen)), callback_data="econsul:save",
            )])
        rows.append(back)
        return i18n.t("econsul.pick.text", lang), InlineKeyboardMarkup(rows)
    finally:
        session.close()


def render_manage(user_id: int, lang: str, prefix: str = ""):
    """Власні підписки з кнопкою ❌ біля кожної."""
    session = DBSession()
    try:
        codes = _active_codes(_user_subscriptions(session, user_id))
        names = {row.code: row.name for row in session.query(EconsulService).all()}
        rows = []
        for code in sorted(codes, key=lambda item: names.get(item, item)):
            label = i18n.t("econsul.subs.all", lang) if code == "*" else names.get(code, code)
            rows.append([InlineKeyboardButton(f"❌ {_short(label)}", callback_data=f"econsul:u:{code}")])
        if len(codes) > 1:
            rows.append([InlineKeyboardButton(i18n.t("econsul.btn.none", lang), callback_data="econsul:none")])
        rows.append([InlineKeyboardButton(i18n.t("econsul.btn.back", lang), callback_data="econsul:menu")])
        text = i18n.t("econsul.manage.text", lang) if codes else i18n.t("econsul.subs.empty", lang)
        if prefix:
            text = prefix + "\n\n" + text
        return text, InlineKeyboardMarkup(rows)
    finally:
        session.close()


def render_free(lang: str):
    """Повний перелік того, що вільно зараз - лише на окремий запит."""
    session = DBSession()
    try:
        text = _free_text(_served_services(session), lang) or i18n.t("econsul.status.never_checked", lang)
    finally:
        session.close()
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("econsul.btn.add", lang), callback_data="econsul:add")],
        [InlineKeyboardButton(i18n.t("econsul.btn.back", lang), callback_data="econsul:menu")],
    ])
    return text, keyboard


def _subscribe(session, user, codes: set) -> None:
    if "*" in codes:
        for service in _user_subscriptions(session, user.id):
            _set_subscription(session, user, service, False)
        _set_subscription(session, user, SUB_ALL, True)
        return
    for code in codes:
        _set_subscription(session, user, SUB_PREFIX + code, True)


def _unsubscribe(session, user, code: Optional[str]) -> None:
    """`None` - відписатися від усього."""
    for service in _user_subscriptions(session, user.id):
        if code is None or service == SUB_PREFIX + code:
            _set_subscription(session, user, service, False)


def _service_names(codes: Iterable[str], lang: str) -> str:
    session = DBSession()
    try:
        names = {row.code: row.name for row in session.query(EconsulService).all()}
    finally:
        session.close()
    return ", ".join(
        html.escape(i18n.t("econsul.subs.all", lang) if code == "*" else names.get(code, code))
        for code in sorted(codes, key=lambda item: names.get(item, item))
    )


def _edit(query, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise


def show_menu(update: Update, context: CallbackContext, edit: bool = False, prefix: str = "") -> None:
    user = update.effective_user
    lang = i18n.get_lang(user.id) if user else "uk"
    if not ENABLED:
        reply_disabled(update, context)
        return
    if not user or not is_allowed(user.id):
        text = i18n.t("econsul.not_allowed", lang)
        if edit and update.callback_query:
            update.callback_query.edit_message_text(text)
        else:
            update.effective_message.reply_text(text)
        return
    text, keyboard = render_menu(user.id, lang, prefix)
    if edit and update.callback_query:
        _edit(update.callback_query, text, keyboard)
    else:
        update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True,
        )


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
        query.answer(i18n.t("econsul.not_allowed", lang), show_alert=True)
        return
    data = query.data
    if data.startswith("econsul:login:"):
        if user.id != ADMIN_ID:
            query.answer()
            return
        ok = request_login_link(data[len("econsul:login:"):])
        query.answer(i18n.t("econsul.toast.link_coming" if ok else "econsul.toast.link_failed", lang),
                     show_alert=not ok)
        if ok:
            try:
                query.edit_message_text(i18n.t("econsul.admin.link_coming", lang), parse_mode="HTML")
            except Exception:
                logger.exception("Could not mark the e-Consul login message as pending")
        return
    picked = context.user_data.setdefault("econsul_pick", set())

    if data == "econsul:menu":
        picked.clear()
        query.answer()
        show_menu(update, context, edit=True)
    elif data == "econsul:add":
        picked.clear()
        query.answer()
        _edit(query, *render_picker(user.id, lang, picked))
    elif data.startswith("econsul:p:"):
        code = data[len("econsul:p:"):]
        picked.symmetric_difference_update({code})
        query.answer()
        _edit(query, *render_picker(user.id, lang, picked))
    elif data in ("econsul:save", "econsul:add_all"):
        codes = {"*"} if data == "econsul:add_all" else set(picked)
        picked.clear()
        if not codes:
            query.answer()
            _edit(query, *render_picker(user.id, lang, picked))
            return
        session = DBSession()
        try:
            _subscribe(session, user, codes)
            session.commit()
        finally:
            session.close()
        query.answer(i18n.t("econsul.toast.saved", lang))
        prefix = i18n.t("econsul.prefix.subscribed", lang, names=_service_names(codes, lang))
        show_menu(update, context, edit=True, prefix=prefix)
    elif data == "econsul:manage":
        query.answer()
        _edit(query, *render_manage(user.id, lang))
    elif data.startswith("econsul:u:") or data == "econsul:none":
        code = data[len("econsul:u:"):] if data.startswith("econsul:u:") else None
        session = DBSession()
        try:
            _unsubscribe(session, user, code)
            session.commit()
            left = _active_codes(_user_subscriptions(session, user.id))
        finally:
            session.close()
        query.answer(i18n.t("econsul.toast.unsubscribed", lang))
        if left:
            _edit(query, *render_manage(user.id, lang))
        else:
            show_menu(update, context, edit=True, prefix=i18n.t("econsul.prefix.unsubscribed_all", lang))
    elif data.startswith("econsul:bk:"):
        # Спершу питаємо: лише від послуг цього сповіщення чи від усіх. Якщо
        # іншої підписки в людини немає, різниці нема - відписуємо одразу.
        codes = _codes_from(data, "econsul:bk:")
        session = DBSession()
        try:
            active = _active_codes(_user_subscriptions(session, user.id))
        finally:
            session.close()
        if not codes or "*" not in active and active <= codes:
            _booked_all(query, context, user, lang)
            return
        query.answer()
        try:
            query.edit_message_reply_markup(reply_markup=_booked_choice_keyboard(codes, lang))
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    elif data.startswith("econsul:bko:"):
        codes = _codes_from(data, "econsul:bko:")
        if not codes:
            _booked_all(query, context, user, lang)
            return
        session = DBSession()
        try:
            _unsubscribe_codes(session, user, codes)
            session.commit()
        finally:
            session.close()
        support.booked(query, context.bot, _service_names(codes, lang), "econsul:menu")
    elif data in ("econsul:bka", "econsul:booked"):
        _booked_all(query, context, user, lang)
    elif data == "econsul:free":
        query.answer()
        _edit(query, *render_free(lang))
    else:
        query.answer()


def _booked_all(query, context: CallbackContext, user, lang: str) -> None:
    session = DBSession()
    try:
        _unsubscribe(session, user, None)
        session.commit()
    finally:
        session.close()
    support.booked(query, context.bot, i18n.t("anon.btn.econsul", lang), "econsul:menu")


command_handler = CommandHandler("embassy", show_menu, Filters.chat_type.private)
callback_handler = CallbackQueryHandler(handle_callback, pattern=r"^econsul:")
