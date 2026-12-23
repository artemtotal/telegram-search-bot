"""Автопроверка чеков оплаты жилья (23.12.2026, идея А2 владельца). Общая часть - user_jobs/receipt_check.py.

Режим pay_auto_mode (по умолчанию off - всё как было):
  off     чек сразу владельцу с кнопками, как раньше;
  shadow  бот читает чек моделью и дописывает в карточку владельцу «🤖 Я б прийняв» / «Я б не прийняв: причина»,
          решает владелец (проверка на живых чеках);
  auto    всё сошлось - бот сам делает ровно то же, что кнопка «✅ Дозволити» (вызывает housing_payment._decide),
          владельцу мгновенно ничего; не сошлось или сомнение - карточка как раньше плюс строка, что не так.
Режим: переменная PAY_AUTO_MODE (важнее) или команда владельца /payauto off|shadow|auto (пишет в журнал).

Чек с сайта и из чата: файл читается в фоне (модель 3-25 с), оплата сразу помечается «чек отримано» (sent), чтобы
человек не слал его снова. Бот перезапустился посреди проверки - сторож раз в 10 минут отдаёт такие чеки владельцу.
Журнал решений и отпечатков чеков - отдельный sqlite (PAY_JOURNAL_PATH); журнал рекламного бота читается только на
чтение (PAY_PEER_JOURNALS), поэтому один чек не пройдёт в обоих ботах.

Предохранители: не больше N автооплат на человека за 30 дней (2), предел суммы одной автооплаты (самый дорогой
тариф/пакет), оплата по запрошенню друга - всегда владельцу. Раз в неделю (вс 20:45 Берлин) список автопринятых
с кнопкой «не прийшло» = откат (та же кнопка «Відхилити» + возврат доступа к состоянию до оплаты).
Строка в вечерней сводке: по правилам тишины (QUIET_RULES=1) - digest_item, её берёт evening_quiet.collect
(off - нет, ждут владельца - «Требует тебя», первые 7 вечеров shadow/auto - «Для сведения», дальше раз в неделю);
при старой сводке (QUIET_RULES=0) - 20:50 в копилку admin_digest: «Оплаты: N приняты сами (сумма), M ждут тебя».
"""
import html
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, Filters

from database import DBSession, HousingAccessUser, HousingPayment
from user_jobs import receipt_check as rc

logger = logging.getLogger(__name__)

BOT_NAME = "potsdambot"
BERLIN = pytz.timezone("Europe/Berlin")
JOURNAL_PATH = os.getenv("PAY_JOURNAL_PATH", "/app/config/pay_receipts_potsdambot.db")
PEER_JOURNALS = [p.strip() for p in os.getenv("PAY_PEER_JOURNALS", "/adbot/pay_receipts_adbot.db").split(",") if p.strip()]
ADBOT_DB = os.getenv("ANON_TOPIC_SOURCE_DB", "").strip()      # база рекламного бота (только чтение): сколько ждут там
DAILY_TIME = dtime(20, 50, tzinfo=BERLIN)                     # до вечерней сводки 21:00
WEEKLY_TIME = dtime(20, 45, tzinfo=BERLIN)
WEEKLY_DAY = 6                                                # воскресенье (PTB: 0 - понедельник)
STALE_AFTER = timedelta(minutes=10)
MAX_FILE = 15 * 1024 * 1024
HANDLER_GROUP = 41                                             # своя группа: другие ветки берут 1-7

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="payauto")
_lock = threading.Lock()
_in_progress: Dict[int, List[Callable[[], None]]] = {}      # payment_id -> отложенные «ещё файл к оплате»
_journal: Dict[str, rc.Journal] = {}


def _hp():
    from user_handlers import housing_payment

    return housing_payment


def journal() -> rc.Journal:
    path = JOURNAL_PATH
    if path not in _journal:
        _journal[path] = rc.Journal(path, BOT_NAME, PEER_JOURNALS)
    return _journal[path]


def _setting(key: str, env: str, default: str) -> str:
    raw = os.getenv(env, "").strip()
    if raw:
        return raw
    if os.path.exists(JOURNAL_PATH):      # файла нет - настроек ещё никто не менял (и тесты не создают его)
        try:
            stored = journal().get_setting(key)
        except Exception:
            logger.exception("pay_autocheck: could not read the setting %s", key)
            stored = None
        if stored is not None and stored.strip():
            return stored.strip()
    return default


def mode() -> str:
    value = _setting("mode", "PAY_AUTO_MODE", "off").lower()
    return value if value in rc.MODES else "off"


def _int_setting(key: str, env: str, default: int) -> int:
    try:
        return int(float(_setting(key, env, str(default)).replace(",", ".")))
    except ValueError:
        return default


def default_max_uah() -> int:
    """Самый дорогой тариф или пакет, который бот сейчас продаёт."""
    from user_jobs import housing_packages, housing_tiers

    hp = _hp()
    rate = hp.eur_uah_rate()
    values = []
    if housing_tiers.tiers_on():
        values += [housing_tiers.amount_uah(t, m, rate) for t in housing_tiers.TIER_CODES for m in housing_tiers.terms()]
    if housing_packages.enabled():
        values += [housing_packages.amount_uah(code, rate) for code in housing_packages.CODES]
    if not values:
        values = [hp.amount_uah(max(hp.MONTH_OPTIONS), rate)]
    return int(max(values))


def payee_names() -> List[str]:
    raw = _setting("payee", "PAY_AUTO_PAYEE", _hp().PAY_CARD_HOLDER)
    return [x.strip() for x in raw.split(";") if x.strip()]


def card_last4() -> str:
    return "".join(ch for ch in _setting("card4", "PAY_AUTO_CARD_LAST4", _hp().PAY_CARD[-4:]) if ch.isdigit())[-4:]


def rules() -> rc.Rules:
    return rc.Rules(max_amount=_int_setting("maxsum", "PAY_AUTO_MAX_UAH", default_max_uah()),
                    max_per_30d=_int_setting("per30", "PAY_AUTO_MAX_PER_30D", 2),
                    max_total_7d=_int_setting("per7", "PAY_AUTO_MAX_PER_7D", rc.MAX_TOTAL_7D))


def gateway() -> rc.Gateway:
    from user_handlers import msg_ai

    models = [m.strip() for m in os.getenv("PAY_AUTO_MODELS", ",".join(rc.DEFAULT_MODELS)).split(",") if m.strip()]
    return rc.Gateway(url=msg_ai.OPENROUTER_URL, key=msg_ai.OPENROUTER_API_KEY, models=models)


def expected_for(payment: HousingPayment) -> rc.Expected:
    return rc.Expected(amount=float(payment.amount_uah), currency="UAH", payee_names=payee_names(),
                       card_last4=card_last4(), chosen_at=payment.created_at)


def _submit(fn, *args) -> None:
    """Фоновая проверка (тесты подменяют на прямой вызов)."""
    _executor.submit(fn, *args)


# --- приём чека -----------------------------------------------------------------------------

def _claim(payment: HousingPayment, user_id: int, source: dict) -> Optional[int]:
    """Чек принят в проверку: запись «checking» в журнале и статус «sent» (человек видит «отримано»).
    None - не берём (выключено, по этой оплате уже было решение, или чек уже проверяется - тогда файл к ней)."""
    m = mode()
    if m == "off" or not _hp().enabled():
        return None
    try:
        if journal().has_decision(payment.id):
            return None
        log_id = journal().log(payment_id=payment.id, user_id=user_id, mode=m, decision="checking", reasons=[],
                               reading=None, expected=expected_for(payment), outcome=json.dumps(source))
    except Exception:
        logger.exception("pay_autocheck: journal is not available, receipt goes the old way")
        return None
    if payment.status == "awaiting_receipt":
        _hp()._set_status(payment.id, "sent", receipt_at=_hp().utc_now())
    return log_id


def _reserve(payment_id: int, extra: Optional[Callable[[], None]]) -> Optional[bool]:
    """None - оплата свободна и теперь занята этим чеком; True - уже проверяется (файл отложен к ней);
    False - уже проверяется, а файл некуда отложить (сайт)."""
    with _lock:
        extras = _in_progress.get(int(payment_id))
        if extras is None:
            _in_progress[int(payment_id)] = []
            return None
        if extra is None:
            return False
        extras.append(extra)       # второй файл (альбом): покажем владельцу, если решать будет он
        return True


def _release(payment_id: int) -> None:
    """Чек в проверку не взят: отложенные за это время файлы - владельцу, как раньше."""
    with _lock:
        extras = _in_progress.pop(int(payment_id), [])
    for send in extras:
        send()


def take_chat_receipt(bot, message, user_id: int, payment: HousingPayment) -> bool:
    """Фото или файл чека в чате. True - чек взят в проверку (ответ человеку и карточка владельцу будут из фона)."""
    if mode() == "off":
        return False
    busy = _reserve(payment.id, lambda: _copy_extra(bot, message, payment.id))
    if busy is not None:
        return busy
    log_id = _claim(payment, user_id, {"chat_id": message.chat_id, "message_id": message.message_id})
    if log_id is None:
        _release(payment.id)
        return False

    def fetch():
        return _download(bot, message)

    def forward(line: str) -> None:
        _hp().forward_chat_receipt(bot, message, user_id, payment, line)

    _submit(_run, bot, payment, user_id, log_id, fetch, forward)
    return True


def take_site_receipt(bot, payment: HousingPayment, user_id: int, raw: bytes, note: str, send_media) -> bool:
    """Чек с сайта (байты уже есть). True - взят в проверку; сайт сразу отвечает «отримано»."""
    if mode() == "off":
        return False
    if _reserve(payment.id, None) is not None:
        return False              # сайт и так не даёт слать чаще раза в 30 с; второй файл - как раньше, владельцу
    log_id = _claim(payment, user_id, {"site": True})
    if log_id is None:
        _release(payment.id)
        return False

    def forward(line: str) -> None:
        if _hp().submit_receipt(bot, payment, user_id, note, send_media, auto_line=line) is None:
            logger.error("pay_autocheck: site receipt of %s could not reach the admin", user_id)

    _submit(_run, bot, payment, user_id, log_id, lambda: (raw, ""), forward)
    return True


def _download(bot, message):
    item = None
    if getattr(message, "photo", None):
        item = message.photo[-1]
    elif getattr(message, "document", None):
        item = message.document
        if (item.file_size or 0) > MAX_FILE:
            return None, item.file_unique_id or ""
    if item is None:
        return None, ""
    data = bot.get_file(item.file_id).download_as_bytearray()
    return bytes(data), item.file_unique_id or ""


def _copy_extra(bot, message, payment_id: int) -> None:
    try:
        bot.copy_message(chat_id=_hp().ADMIN_ID, from_chat_id=message.chat_id, message_id=message.message_id,
                         caption=f"📎 Ще файл до оплати #{int(payment_id)}")
    except Exception:
        logger.exception("pay_autocheck: could not copy an extra receipt file")


def _referral_pending(payment: HousingPayment) -> bool:
    """Друг пришёл по приглашению и ещё не оплачивал: после «Дозволити» запрошувач получит месяц - решает владелец."""
    try:
        from user_handlers import housing_referral
        from user_jobs import housing_pay_store

        if not housing_referral.enabled():
            return False
        ref = housing_pay_store.get_referral(payment.user_id)
        return ref is not None and ref.rewarded_at is None
    except Exception:
        logger.exception("pay_autocheck: referral check failed, the owner decides")
        return True


def _run(bot, payment: HousingPayment, user_id: int, log_id: int, fetch, forward) -> None:
    m = mode()
    line, decision, outcome, snapshot = "", "owner", "", ""
    verdict = rc.Verdict()
    try:
        try:
            data, unique_id = fetch()
        except Exception:
            logger.exception("pay_autocheck: could not download the receipt of %s", user_id)
            data, unique_id = None, ""
        extra = [("referral", {})] if _referral_pending(payment) else []
        # remember=True: отпечаток пишется в журнал до поиска повторов (один чек к двум оплатам одновременно).
        verdict = rc.check(data, unique_id=unique_id, payment_id=payment.id, user_id=user_id,
                           expected=expected_for(payment), rules=rules(), gateway=gateway(), journal=journal(),
                           extra=extra, remember=True, log_id=log_id)
        if m == "auto" and verdict.accept:
            current = _hp().get_payment(payment.id)
            if current is None or current.status not in ("awaiting_receipt", "sent"):
                verdict.reasons.append(("not_open", {}))
            else:
                snapshot = access_snapshot(user_id)
                ok, outcome = _press(bot, payment.id, approve=True)
                if ok:
                    journal().finish(log_id, decision="auto_approved", reasons=[], reading=verdict.reading,
                                     model=verdict.model, snapshot=snapshot, outcome=outcome)
                    return
                verdict.reasons.append(("approve_failed", {}))
        decision = ("shadow_yes" if verdict.accept else "shadow_no") if m == "shadow" else "owner"
        line = rc.owner_line(m, verdict.reasons, "uk")
    except Exception:
        logger.exception("pay_autocheck: check failed for payment %s, the owner decides", payment.id)
        decision, line = "owner", ""
    try:
        journal().finish(log_id, decision=decision, reasons=verdict.reasons, reading=verdict.reading,
                         model=verdict.model, outcome=outcome)
    except Exception:
        logger.exception("pay_autocheck: could not finish the journal row %s", log_id)
    _hand_to_owner(payment.id, forward, line)


def _hand_to_owner(payment_id: int, forward, line: str) -> None:
    try:
        forward(line)
    except Exception:
        logger.exception("pay_autocheck: could not hand the receipt of payment %s to the owner", payment_id)
    finally:
        with _lock:
            extras = _in_progress.pop(int(payment_id), [])
        for send in extras:
            send()


def _finish_without_owner(payment_id: int) -> None:
    with _lock:
        _in_progress.pop(int(payment_id), None)


# --- кнопка владельца без владельца ---------------------------------------------------------

class _Query:
    """То, что видит housing_payment._decide вместо нажатия владельца: ответы и правка карточки - в память."""

    def __init__(self, data: str) -> None:
        self.data = data
        self.answers: List[str] = []
        self.outcome = ""
        self.message = None

    def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append(str(text or ""))

    def edit_message_caption(self, caption=None, **kwargs):
        self.outcome = str(caption or "")

    def edit_message_text(self, text=None, **kwargs):
        self.outcome = str(text or "")

    def edit_message_reply_markup(self, *args, **kwargs):
        return None


def _press(bot, payment_id: int, approve: bool):
    """Ровно та же функция, что под кнопками «✅ Дозволити» / «✖ Відхилити» в карточке владельца."""
    hp = _hp()
    query = _Query(f"housing:pay:{'ok' if approve else 'no'}:{int(payment_id)}")
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=hp.ADMIN_ID), effective_message=None)
    context = SimpleNamespace(bot=bot, bot_data={}, user_data={}, chat_data={})
    try:
        hp._decide(update, context, approve=approve)
    finally:
        _finish_without_owner(payment_id)
    after = hp.get_payment(payment_id)
    ok = after is not None and after.status == ("approved" if approve else "rejected")
    plain = re.sub(r"<[^>]+>", "", query.outcome or " ".join(query.answers)).strip()
    return ok, plain.splitlines()[-1] if plain else ""


_SNAP_FIELDS = ("active", "expires_at", "is_trial", "trial_grace_ends_at", "expiry_notice_sent", "tier", "tier_next",
                "tier_switch_at", "display_name")


def access_snapshot(user_id: int) -> str:
    """Доступ человека до автоприёма: при откате вернём ровно его."""
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).get(int(user_id))
        if row is None:
            return json.dumps({"exists": False})
        data = {"exists": True}
        for name in _SNAP_FIELDS:
            value = getattr(row, name, None)
            data[name] = value.isoformat() if isinstance(value, datetime) else value
        return json.dumps(data, ensure_ascii=False)
    finally:
        session.close()


def restore_access(user_id: int, snapshot: str) -> None:
    try:
        data = json.loads(snapshot or "{}")
    except ValueError:
        data = {}
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).get(int(user_id))
        if row is None:
            return
        if not data.get("exists"):
            row.active = False          # доступа до оплаты не было
        else:
            for name in _SNAP_FIELDS:
                if not hasattr(row, name) or name not in data:
                    continue
                value = data[name]
                if name in ("expires_at", "trial_grace_ends_at", "tier_switch_at") and value:
                    value = datetime.fromisoformat(value)
                setattr(row, name, value)
        row.updated_at = datetime.utcnow()
        session.commit()
    finally:
        session.close()


def rollback(bot, log_id: int) -> str:
    """«Не прийшло»: та же кнопка «Відхилити» (людині обычное «оплату не підтверджено») и доступ как до оплаты."""
    j = journal()
    entry = j.get(log_id)
    if entry is None or entry["bot"] != BOT_NAME or entry["decision"] != "auto_approved":
        return "Не нашёл такую автооплату."
    if entry["rolled_back_at"]:
        return "Уже отменено."
    hp = _hp()
    payment = hp.get_payment(int(entry["payment_id"]))
    if payment is None or payment.status != "approved":
        j.mark_rolled_back(log_id, "оплата уже не одобрена, ничего не менял")
        return "Оплата уже не одобрена, ничего не менял."
    hp._set_status(payment.id, "sent")            # снова «ждёт решения» - иначе кнопка «Відхилити» ответит «вже оброблено»
    ok, _ = _press(bot, payment.id, approve=False)
    restore_access(int(payment.user_id), entry["snapshot"])
    j.mark_rolled_back(log_id, "откат владельцем" + ("" if ok else " (отклонение не прошло)"))
    return (f"↩️ Отменено: жильё #{payment.id}, {payment.amount_uah} грн. Человеку ушло «оплату не підтверджено», "
            f"доступ вернул как был до оплаты.")


# --- сторож: проверка оборвалась (перезапуск) ------------------------------------------------

def stale_job(context) -> None:
    bot = context.bot
    try:
        rows = journal().stale_checking(STALE_AFTER) if os.path.exists(JOURNAL_PATH) else []
    except Exception:
        logger.exception("pay_autocheck: could not read stale checks")
        return
    hp = _hp()
    for row in rows:
        payment_id = int(row["payment_id"])
        with _lock:
            if payment_id in _in_progress:
                continue
        payment = hp.get_payment(payment_id)
        journal().finish(int(row["id"]), decision="owner", reasons=[("model_down", {})], reading=None,
                         outcome="проверка оборвалась, отдал владельцу")
        if payment is None or payment.status != "sent":
            continue
        try:
            source = json.loads(row["outcome"] or "{}")
        except ValueError:
            source = {}

        def send_media(caption, keyboard, source=source):
            if source.get("chat_id") and source.get("message_id"):
                bot.copy_message(chat_id=hp.ADMIN_ID, from_chat_id=int(source["chat_id"]),
                                 message_id=int(source["message_id"]), caption=caption, parse_mode="HTML",
                                 reply_markup=keyboard)
                return
            raise RuntimeError("файл с сайта не сохранился")

        hp.submit_receipt(bot, payment, int(payment.user_id), "", send_media,
                          auto_line="🤖 Перевірка обірвалась (перезапуск бота) — вирішуй ти.")


# --- сводка, неделя, команда ----------------------------------------------------------------

def _waiting_housing() -> int:
    session = DBSession()
    try:
        return session.query(HousingPayment).filter(HousingPayment.status == "sent").count()
    finally:
        session.close()


def _waiting_ads() -> Optional[int]:
    if not ADBOT_DB or not os.path.exists(ADBOT_DB):
        return None
    import sqlite3

    try:
        conn = sqlite3.connect(f"file:{ADBOT_DB}?mode=ro", uri=True, timeout=3)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM ad_payments WHERE status = 'sent'").fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return None


def daily_line(now: Optional[datetime] = None) -> str:
    """«Оплаты: N приняты сами (сумма), M ждут тебя» за сутки по обоим ботам. Пусто - писать нечего."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=1)
    own = journal().day_stats(since, now + timedelta(minutes=1)) if os.path.exists(JOURNAL_PATH) else rc._stats([])
    peers = [s for s in (rc.peer_stats(p, since, now + timedelta(minutes=1)) for p in PEER_JOURNALS) if s]
    auto = own["auto"] + sum(s["auto"] for s in peers)
    total = own["auto_sum"] + sum(s["auto_sum"] for s in peers)
    shadow_yes = own["shadow_yes"] + sum(s["shadow_yes"] for s in peers)
    shadow_no = own["shadow_no"] + sum(s["shadow_no"] for s in peers)
    waiting = _waiting_housing() + (_waiting_ads() or 0)
    if mode() == "off" and not peers:
        return ""
    if not (auto or waiting or shadow_yes or shadow_no):
        return ""
    line = f"Оплаты: {auto} приняты сами ({int(total)} грн), {waiting} ждут тебя"
    if shadow_yes or shadow_no:
        line += f"; проверка в тени: принял бы {shadow_yes} из {shadow_yes + shadow_no}"
    return line


def daily_line_job(context) -> None:
    """20:50: строка в копилку для СТАРОЙ сводки (QUIET_RULES=0). По правилам тишины копилка - это «Сломано»,
    поэтому там строку берёт evening_quiet.collect через digest_item, а сюда ничего не кладём."""
    try:
        from user_jobs import evening_quiet

        if evening_quiet.enabled():
            track_mode()
            return
        line = daily_line()
        if line:
            from user_jobs import admin_digest

            admin_digest.queue("pay_auto:day", line, kind="info")
    except Exception:
        logger.exception("pay_autocheck: daily line failed")


# --- строка сводки 21:00 по правилам тишины (24.12.2026, по образцу kb_auto.digest_item) ----------------------
# Период shadow или auto начинается при каждом переходе режима (off -> shadow, shadow -> auto, auto -> off -> auto):
# первые DIGEST_DAILY_DAYS вечеров строка идёт каждый вечер, дальше раз в неделю. Начало периода и последний
# замеченный режим - в настройках журнала (mode_since, seen_mode). В режиме off файл журнала не создаётся.

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


DIGEST_DAILY_DAYS = _env_int("PAY_AUTO_DIGEST_DAYS", 7)


def track_mode(now: Optional[datetime] = None) -> str:
    """Помнить режим и начало текущего периода shadow/auto. Кличут команда /payauto, задание 20:50 и сама сводка
    (режим мог смениться переменной PAY_AUTO_MODE при пересоздании). Пишет только при смене. Возвращает mode()."""
    current = mode()
    if current == "off" and not os.path.exists(JOURNAL_PATH):
        return current
    try:
        j = journal()
        if j.get_setting("seen_mode") != current:
            j.set_setting("seen_mode", current)
            if current != "off":
                j.set_setting("mode_since", rc._iso(now))
                logger.info("pay_autocheck: mode %s from now on, evening line every day for %s days",
                            current, DIGEST_DAILY_DAYS)
    except Exception:
        logger.exception("pay_autocheck: could not remember the mode change")
    return current


def mode_since() -> Optional[datetime]:
    if not os.path.exists(JOURNAL_PATH):
        return None
    return rc._parse_iso(journal().get_setting("mode_since") or "")


def _window_numbers(since: datetime, until: datetime) -> Dict[str, float]:
    since, until = rc._aware_utc(since), rc._aware_utc(until)
    own = journal().day_stats(since, until) if os.path.exists(JOURNAL_PATH) else rc._stats([])
    peers = [s for s in (rc.peer_stats(p, since, until) for p in PEER_JOURNALS) if s]
    out = {key: own[key] + sum(s[key] for s in peers) for key in ("auto", "auto_sum", "shadow_yes", "shadow_no")}
    out["peer_active"] = any(s["auto"] or s["shadow_yes"] or s["shadow_no"] for s in peers)
    return out


def _digest_text(n: Dict[str, float], current: str, label: str, waiting: int) -> str:
    parts = []
    if current == "auto" or n["auto"]:
        parts.append(f"приняты сами {int(n['auto'])} ({int(n['auto_sum'])} грн)")
    checked = int(n["shadow_yes"] + n["shadow_no"])
    if checked:
        parts.append(f"проверка в тени: принял бы {int(n['shadow_yes'])} из {checked}")
    elif current == "shadow":
        parts.append("проверка в тени: чеков не было")
    if waiting:
        parts.append(f"ждут тебя: {waiting}")
    return f"💳 <b>Оплаты</b>{label} (режим: {current}): " + "; ".join(parts)


def digest_item(since: datetime, until: datetime, weekly: bool = False,
                now: Optional[datetime] = None) -> Optional[dict]:
    """Строка «Оплаты» для сводки 21:00 по правилам тишины. None - строки нет.

    - off (и рекламный бот за сутки сам ничего не проверял) - строки нет;
    - чеки ждут решения владельца (M > 0) - всегда «Требует тебя» (kind "need");
    - первые DIGEST_DAILY_DAYS вечеров shadow/auto - каждый вечер «Для сведения» (kind "info"), в тени
      «принял бы X из Y», даже если чеков не было;
    - дальше раз в неделю (weekly=True) одной строкой за 7 дней в «За неделю» (kind "week").
    Ошибка журнала - исключение: evening_quiet.collect покажет «не собрался раздел»."""
    now = rc._aware_utc(now) or datetime.now(timezone.utc)
    current = track_mode(now)
    n = _window_numbers(since, until)
    if current == "off" and not n["peer_active"]:
        return None
    waiting = _waiting_housing() + (_waiting_ads() or 0)
    started = mode_since() if current != "off" else None
    if waiting:
        return {"key": "pay_auto", "kind": "need", "text": _digest_text(n, current, "", waiting)}
    if current == "off" or started is None or now - started < timedelta(days=max(0, DIGEST_DAILY_DAYS)):
        label = "" if current == "off" else f" · день {1 if started is None else (now - started).days + 1} из {DIGEST_DAILY_DAYS}"
        return {"key": "pay_auto", "kind": "info", "text": _digest_text(n, current, label, 0)}
    if not weekly:
        return None
    week = _window_numbers(rc._aware_utc(until) - timedelta(days=7), until)
    return {"key": "week:pay_auto", "kind": "week", "text": _digest_text(week, current, " за неделю", 0)}


WEEK_MAX_BACK = timedelta(days=35)


def _week_since(now: datetime) -> datetime:
    """С прошлого отправленного списка (не просто 7 дней): бот лежал в воскресенье 20:45 - список той недели
    не потеряется, придёт в следующее воскресенье вместе с новым. Не глубже 35 дней."""
    since = now - timedelta(days=7)
    try:
        raw = journal().get_setting("week_sent_at") if os.path.exists(JOURNAL_PATH) else None
    except Exception:
        raw = None
    last = rc._parse_iso(raw or "")
    if last is not None and last < since:
        since = max(last, now - WEEK_MAX_BACK)
    return since


def week_items(now: Optional[datetime] = None, since: Optional[datetime] = None) -> List[dict]:
    if not os.path.exists(JOURNAL_PATH):
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    for row in journal().auto_list(since or now - timedelta(days=7), now + timedelta(minutes=1)):
        if row["rolled_back_at"]:
            continue
        try:
            reading = json.loads(row["reading"] or "{}")
        except ValueError:
            reading = {}
        out.append({"id": int(row["id"]), "payment_id": int(row["payment_id"]), "amount": row["amount"],
                    "when": reading.get("datetime") or row["created_at"][:16].replace("T", " "),
                    "payer": reading.get("payer_card_last4") or "?"})
    return out


def week_message(now: Optional[datetime] = None, since: Optional[datetime] = None):
    items = week_items(now, since)
    if not items:
        return "", None
    lines = ["🧾 <b>Жильё: приняты сами за неделю</b> — сверь с банком:"]
    buttons = []
    for n, item in enumerate(items, start=1):
        lines.append(f"{n}) {html.escape(str(item['when']))} · {int(item['amount'] or 0)} грн · карта плательщика "
                     f"*{html.escape(str(item['payer']))} · #{item['payment_id']}")
        buttons.append([InlineKeyboardButton(f"↩️ {n}) не пришло", callback_data=f"payauto:undo:{item['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def weekly_job(context) -> None:
    try:
        now = datetime.now(timezone.utc)
        text, keyboard = week_message(now, _week_since(now))
        if text:
            context.bot.send_message(chat_id=_hp().ADMIN_ID, text=text, parse_mode="HTML", reply_markup=keyboard)
        if os.path.exists(JOURNAL_PATH):
            journal().set_setting("week_sent_at", rc._iso(now))
    except Exception:
        logger.exception("pay_autocheck: weekly list failed")


def status_text() -> str:
    r = rules()
    now = datetime.now(timezone.utc)
    week = journal().day_stats(now - timedelta(days=7), now + timedelta(minutes=1)) if os.path.exists(JOURNAL_PATH) else rc._stats([])
    env_note = " (задан переменной PAY_AUTO_MODE)" if os.getenv("PAY_AUTO_MODE", "").strip() else ""
    return (
        "💳 <b>Автопроверка чеков (жильё)</b>\n"
        f"Режим: <b>{mode()}</b>{env_note} — off как раньше, shadow «я бы принял» в карточке, auto принимает сам\n"
        f"Предел: {r.max_per_30d} автооплат на человека за 30 дней, до {int(r.max_amount)} грн за раз, "
        f"всего {r.max_total_7d} за 7 дней\n"
        f"Получатель для сверки: {len(payee_names())} вариант(а) имени, карта *{html.escape(card_last4() or '—')}\n"
        f"За 7 дней: сами {week['auto']} ({int(week['auto_sum'])} грн), тебе {week['owner']}, "
        f"в тени: принял бы {week['shadow_yes']} из {week['shadow_yes'] + week['shadow_no']}\n\n"
        "Менять: <code>/payauto off|shadow|auto</code>, <code>/payauto per30 2</code>, <code>/payauto per7 10</code>, <code>/payauto maxsum 6300</code>, "
        "<code>/payauto payee Фамилия И.; Имя Ф.</code>, <code>/payauto card 1234</code>, <code>/payauto week</code>"
    )


def command(update, context) -> None:
    user = update.effective_user
    message = update.effective_message
    if not user or not message or int(user.id) != int(_hp().ADMIN_ID):
        return
    parts = (message.text or "").split(maxsplit=2)
    arg = parts[1].lower() if len(parts) > 1 else ""
    value = parts[2].strip() if len(parts) > 2 else ""
    if arg in rc.MODES:
        journal().set_setting("mode", arg)
        track_mode()
    elif arg in ("per30", "per7", "maxsum") and value.isdigit():
        journal().set_setting(arg, value)
    elif arg == "payee" and value:
        journal().set_setting("payee", value)
    elif arg == "card" and value.isdigit() and len(value) == 4:
        journal().set_setting("card4", value)
    elif arg == "week":
        text, keyboard = week_message()
        message.reply_text(text or "За неделю сами ничего не принимал.", parse_mode="HTML", reply_markup=keyboard)
        return
    elif arg:
        message.reply_text("Не понял. Пример: <code>/payauto shadow</code>", parse_mode="HTML")
    message.reply_text(status_text(), parse_mode="HTML")


def callback(update, context) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != int(_hp().ADMIN_ID):
        if query:
            query.answer()
        return
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    try:
        log_id = int(parts[2])
    except (IndexError, ValueError):
        query.answer()
        return
    if action == "undo":
        entry = journal().get(log_id)
        amount = int(entry["amount"] or 0) if entry is not None else 0
        query.answer()
        query.message.reply_text(
            f"Отменить оплату #{entry['payment_id'] if entry is not None else '?'} на {amount} грн? "
            "Человек потеряет доступ, который дала эта оплата.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Да, не пришло", callback_data=f"payauto:undo2:{log_id}"),
                InlineKeyboardButton("Нет", callback_data=f"payauto:keep:{log_id}"),
            ]]),
        )
    elif action == "undo2":
        text = rollback(context.bot, log_id)
        query.answer(text[:190])
        try:
            query.edit_message_text(text)
        except Exception:
            query.message.reply_text(text)
    else:
        query.answer("Оставил как есть.")
        try:
            query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass


def install(dispatcher, job_queue) -> None:
    """Подключение в robot.py одной строкой: команда, кнопки, задания."""
    dispatcher.add_handler(CommandHandler("payauto", command, filters=Filters.chat_type.private), group=HANDLER_GROUP)
    dispatcher.add_handler(CallbackQueryHandler(callback, pattern=r"^payauto:"), group=HANDLER_GROUP)
    job_queue.run_repeating(stale_job, interval=600, first=720)
    job_queue.run_daily(daily_line_job, time=DAILY_TIME)
    job_queue.run_daily(weekly_job, time=WEEKLY_TIME, days=(WEEKLY_DAY,))
