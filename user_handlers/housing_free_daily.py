"""Суточное сообщение бесплатным после конца бесплатной версии (HOUSING_TIERS=1, с HOUSING_FREE_END).

С этой даты бесплатным квартиры не приходят. Раз в сутки днём (13:00 по Берлину, не ночью) тому, у кого
есть активный поиск, приходит одно сообщение «за сутки под твой фильтр вышло N квартир» с кнопкой оплаты.
N настоящее: сколько объявлений, впервые увиденных за последние 24 часа, подходят под его активные поиски
(по всем площадкам, дубль считается раз). Нет подходящих (N = 0) - не пишем. Платным, их вторым аккаунтам,
админу, заблокировавшим бота - не пишем. Не чаще раза в сутки (таблица housing_free_daily).
До HOUSING_FREE_END и при HOUSING_TIERS=0 задание ничего не делает. В сам день HOUSING_FREE_END тоже: утром уходит
рассылка «бесплатная версия выключена», второе сообщение в тот же день лишнее; первое суточное - на следующий день.
"""

import logging
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from typing import Dict, List, Optional, Set, Tuple

import pytz
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import i18n
from database import DBSession, HousingFreeDaily
from user_handlers import housing_monitor as hm
from user_jobs import housing_tier, housing_tiers

logger = logging.getLogger(__name__)

# Днём по Берлину (PTB 13 под APScheduler 3 принимает только pytz-зоны).
SEND_TIME = dtime(13, 0, tzinfo=pytz.timezone("Europe/Berlin"))
WINDOW = timedelta(hours=24)
MIN_GAP = timedelta(hours=20)
FIRST_AFTER = timedelta(days=1)      # от HOUSING_FREE_END до первого суточного сообщения
SEND_PAUSE_SECONDS = 0.1


class DayCatalog:
    """Объявления, впервые увиденные за окно: свои площадки читаются из таблиц бота, Immowelt - из каталога приёмника."""

    def __init__(self, cutoff: datetime, immowelt_filters: Optional[list] = None) -> None:
        self.cutoff = cutoff
        self.immowelt_filters = immowelt_filters if immowelt_filters is not None else hm._all_immowelt_filters()
        self.local: Dict[str, List[Dict]] = {}
        session = DBSession()
        try:
            for source, model in hm._LISTING_MODELS.items():
                store, _matching = hm._LOCAL_SOURCE_MODULES[source]
                self.local[source] = [
                    store.listing_to_dict(row)
                    for row in session.query(model).filter(model.first_seen_at >= cutoff).all()
                ]
        finally:
            session.close()


def _immowelt_matched(filters: List[Dict]) -> Set[str]:
    keys = set()
    for filt in filters:
        criteria = hm._immowelt_match_criteria(filt)
        preview = hm._preview_criteria({**criteria, "since_days": 1, "include_rows": True})
        for row in (preview.get("rows") or []) if isinstance(preview, dict) else []:
            if row.get("match"):
                keys.add("immowelt:" + str(row.get("listing_key")))
    return keys


def count_for_user(catalog: DayCatalog, user_id: int) -> int:
    """Сколько объявлений окна подходят под активные поиски человека (по всем площадкам, дубль считается раз)."""
    found: Set[str] = set()
    for source, (store, matching) in hm._LOCAL_SOURCE_MODULES.items():
        filters = store.list_filters(user_id=user_id, active_only=True)
        if not filters:
            continue
        for index, listing in enumerate(catalog.local.get(source, [])):
            if any(matching.matches_filter(listing, f) for f in filters):
                found.add("%s:%s" % (source, listing.get("listing_key") or "#%d" % index))
    mine = [f for f in catalog.immowelt_filters if int(f.get("user_id") or 0) == int(user_id) and f.get("active")]
    if mine:
        found |= _immowelt_matched(mine)
    return len(found)


def candidates(catalog: DayCatalog) -> Set[int]:
    """Люди с активным поиском, кроме платных (включая вторые аккаунты) и админа."""
    ids: Set[int] = set()
    for store, _matching in hm._LOCAL_SOURCE_MODULES.values():
        ids |= {int(f["user_id"]) for f in store.list_filters(active_only=True)}
    ids |= {int(f["user_id"]) for f in catalog.immowelt_filters if f.get("active") and f.get("user_id")}
    return ids - housing_tier.premium_user_ids() - {int(hm.ADMIN_ID or 0)}


def _last_sent(user_id: int) -> Optional[datetime]:
    session = DBSession()
    try:
        row = session.query(HousingFreeDaily).get(int(user_id))
        return row.last_sent_at if row is not None else None
    finally:
        session.close()


def _mark_sent(user_id: int, now: datetime) -> None:
    session = DBSession()
    try:
        row = session.query(HousingFreeDaily).get(int(user_id))
        if row is None:
            session.add(HousingFreeDaily(user_id=int(user_id), last_sent_at=now))
        else:
            row.last_sent_at = now
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not remember the daily message of %s", user_id)
    finally:
        session.close()


def message(user_id: int, n: int) -> Tuple[str, InlineKeyboardMarkup]:
    from user_handlers import housing_payment

    lang = i18n.get_lang(int(user_id))
    text = i18n.t("tier.daily.text", lang, n=n)
    callback = "housing:pay:start" if housing_payment.enabled() else "housing:access_request"
    return text, InlineKeyboardMarkup([[InlineKeyboardButton(i18n.t("tier.daily.btn", lang), callback_data=callback)]])


def run(bot, now: Optional[datetime] = None, catalog: Optional[DayCatalog] = None,
        only: Optional[Set[int]] = None) -> Dict[str, int]:
    """Одно прохождение. `now` - naive UTC. До конца бесплатной версии и в первый день без неё ничего не делает."""
    now = now or datetime.utcnow()
    result = {"sent": 0, "skipped_zero": 0, "skipped_recent": 0, "failed": 0}
    if not housing_tiers.free_over(now - FIRST_AFTER):
        return result
    catalog = catalog or DayCatalog(now - WINDOW)
    for user_id in sorted(candidates(catalog) if only is None else only):
        if housing_tier.is_gone(user_id):
            continue
        last = _last_sent(user_id)
        if last is not None and now - last < MIN_GAP:
            result["skipped_recent"] += 1
            continue
        n = count_for_user(catalog, user_id)
        if n <= 0:
            result["skipped_zero"] += 1
            continue
        text, keyboard = message(user_id, n)
        try:
            bot.send_message(chat_id=user_id, text=text, parse_mode="HTML", reply_markup=keyboard)
        except Exception as exc:
            result["failed"] += 1
            if housing_tier.recipient_gone(exc):
                housing_tier.note_gone(user_id)
            logger.warning("Could not send the daily free message to %s", user_id, exc_info=True)
            continue
        _mark_sent(user_id, now)
        result["sent"] += 1
        time.sleep(SEND_PAUSE_SECONDS)
    logger.info("Free daily message: %s", result)
    return result


def daily_job(context) -> None:
    run(context.bot)
