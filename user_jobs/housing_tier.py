"""Who gets new flats instantly and who a couple of hours later.

Housing monitoring is open to everyone. The free tier gets every flat its
filters catch, but only once the listing is FREE_DELAY old; a paid
subscription (an active `housing_access_user` row, which the admin grants)
gets it on the very scan that finds it. In a market where a good flat can
be gone within hours, that head start is what people pay for.

Also the one place every real send is written down (`log_sent`), whatever
the source: the per-source `*_delivery` tables mix real sends with the
silent baseline taken at filter creation and die with the filter, so they
could never say how many flats a person actually got.
"""

import html
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Dict, Optional, Set, Tuple

import pytz

import i18n
from database import DBSession, HousingAccessUser, HousingHeldMatch, HousingSendLog
from user_jobs import housing_packages, housing_tiers, sublet

logger = logging.getLogger(__name__)

ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
FREE_DELAY = timedelta(hours=float(os.getenv("HOUSING_FREE_DELAY_HOURS", "2") or 2))
# «від N €» у всіх текстах - ціна найкоротшого пакета (1 місяць).
PREMIUM_PRICE_EUR = housing_packages.price_eur(housing_packages.M1)

# Тиха ніч за берлінським часом - функція підписки (25.10.2026): у платних
# увімкнена за замовчуванням, безкоштовні отримують квартири й уночі. Бот
# вирішує сам для всіх площадок, включно з Immowelt; налаштування тихої ночі
# у приймачі check-Wohnung більше не використовується.
BERLIN = pytz.timezone("Europe/Berlin")
QUIET_START_HOUR = int(os.getenv("HOUSING_QUIET_HOURS_START", "23") or 23) % 24
QUIET_END_HOUR = int(os.getenv("HOUSING_QUIET_HOURS_END", "8") or 8) % 24
CHECK_WOHNUNG_BASE_URL = os.getenv("CHECK_WOHNUNG_BASE_URL", "http://host.docker.internal:18765")

def utc_now() -> datetime:
    return datetime.utcnow()


def premium_user_ids() -> Set[int]:
    session = DBSession()
    try:
        ids = {
            int(row.user_id)
            for row in session.query(HousingAccessUser.user_id).filter(HousingAccessUser.active.is_(True))
        }
    finally:
        session.close()
    if ADMIN_ID:
        ids.add(ADMIN_ID)
    ids |= _guest_ids()
    return ids


def _guest_ids() -> Set[int]:
    """Вторые аккаунты подписки тарифа max (HOUSING_TIERS=1): получают квартиры сразу, как платные."""
    try:
        from user_jobs import housing_guest_store, housing_tiers

        if housing_tiers.tiers_on() and housing_tiers.feature_enabled(housing_tiers.INVITE):
            return housing_guest_store.active_guest_ids()
    except Exception:
        logger.exception("Could not read the guest accounts")
    return set()


def is_premium(user_id: int) -> bool:
    return int(user_id) in premium_user_ids()


def is_quiet_hours(now: Optional[datetime] = None) -> bool:
    """`now` - naive UTC, як усюди в базі бота. Вікно 23-8 переходить через
    північ, тому просте `start <= h < end` для нього не годиться."""
    if QUIET_START_HOUR == QUIET_END_HOUR:
        return False
    hour = pytz.utc.localize(now or utc_now()).astimezone(BERLIN).hour
    if QUIET_START_HOUR < QUIET_END_HOUR:
        return QUIET_START_HOUR <= hour < QUIET_END_HOUR
    return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR


def quiet_hours_label() -> str:
    return f"{QUIET_START_HOUR:02d}:00–{QUIET_END_HOUR:02d}:00"


def wants_quiet_night(user_id: int) -> bool:
    """Платна людина не вимикала «🌙 Тиху ніч» (за замовчуванням увімкнена)."""
    from user_jobs import user_settings_store

    try:
        return not user_settings_store.get_quiet_night_off(int(user_id))
    except Exception:
        logger.exception("Could not read the quiet-night switch of %s", user_id)
        return True


def night_hold(user_id: int, premium: bool, now: Optional[datetime] = None) -> bool:
    """Притримати квартиру до ранку: зараз тиха ніч, людина з підпискою і не
    вимикала її. Безкоштовних не стримуємо - тиха ніч входить у підписку.
    Квартира не позначається доставленою - її підбере перший ранковий обхід."""
    if not premium or not is_quiet_hours(now):
        return False
    return wants_quiet_night(user_id)


def free_delay_hours() -> str:
    return f"{FREE_DELAY.total_seconds() / 3600:g}"


def free_footer(user_id: int) -> str:
    """The note under every flat a free-tier person gets: the next hint about
    one paid feature (housing_free_hints), and the old fixed line when hints
    are off or anything in them fails - the flat must be delivered anyway."""
    lang = i18n.get_lang(int(user_id))
    try:        # тарифы включены, дата не прошла: раз в 3 дня строка «с 1 января бесплатной версии не будет»
        end_line = housing_tiers.end_hint(int(user_id), lang)
    except Exception:  # noqa: BLE001
        logger.exception("End-of-free hint failed for %s", user_id)
        end_line = ""
    try:
        from user_jobs import housing_free_hints

        if housing_free_hints.enabled():
            hint = housing_free_hints.build(int(user_id))
            if hint:
                return hint + end_line
    except Exception:
        logger.exception("Free-tier hint failed for %s, using the fixed footer", user_id)
    return "\n\n" + i18n.t(
        "housing.free.footer", lang, hours=free_delay_hours(), price=PREMIUM_PRICE_EUR,
    ) + end_line


# Що з квартири запам'ятати в журналі відправок (housing_send_log.snapshot).
SNAPSHOT_FIELDS = ("rooms", "area_m2", "price_eur", "price_warm_eur", "total_rent_eur", "district")


def listing_snapshot(listing: Optional[Dict]) -> Optional[str]:
    """Числа квартири на момент відправки — JSON для вечірньої самоперевірки.

    Орендодавці піднімають ціну вже після публікації: Krampnitz 31.10.2026
    пішла за 903,75 €, а ввечері в базі стояло 1039 €, і самоперевірка
    вирішила, що квартира пішла не тим фільтрам."""
    if not listing:
        return None
    values = {key: listing.get(key) for key in SNAPSHOT_FIELDS if listing.get(key) not in (None, "")}
    try:
        return json.dumps(values, ensure_ascii=False, default=str) if values else None
    except (TypeError, ValueError):
        return None


def log_sent(
    user_id: int, source: str, listing_key: str, filter_id: Optional[int] = None, delayed: bool = False,
    snapshot: Optional[str] = None,
) -> None:
    """Never lets a logging problem get in the way of the send itself."""
    session = DBSession()
    try:
        session.add(HousingSendLog(
            user_id=int(user_id),
            source=str(source),
            listing_key=str(listing_key),
            filter_id=int(filter_id) if filter_id is not None else None,
            delayed=bool(delayed),
            sent_at=utc_now(),
            snapshot=snapshot,
        ))
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not log a %s send to %s", source, user_id)
    finally:
        session.close()


# Відповіді Telegram, після яких цій людині не дійде вже ніщо.
_GONE_MARKERS = (
    "bot was blocked", "user_is_blocked", "user is deactivated", "chat not found",
    "bot was kicked", "peer_id_invalid",
)


def recipient_gone(exc: BaseException) -> bool:
    """Чи означає помилка відправки, що людина недосяжна назавжди."""
    from telegram.error import BadRequest, Unauthorized

    if isinstance(exc, Unauthorized):
        # 403 «Forbidden: bot was blocked…» / «…user is deactivated» - людина пішла; 401 «Unauthorized» -
        # біда з токеном бота, а не з людиною: з 23.12 позначка живе в базі, і такий збій
        # позначив би «пішли» всіх підряд.
        text = str(exc).lower()
        return "forbidden" in text or any(marker in text for marker in _GONE_MARKERS)
    return isinstance(exc, BadRequest) and any(marker in str(exc).lower() for marker in _GONE_MARKERS)


# 01.12.2026: хто заблокував бота (чи видалив акаунт) - тому квартири не шлемо,
# доки він сам не напише боту (або Telegram не пришле my_chat_member «member»).
# Раніше кожен обхід знову пробував надіслати й сипав user_is_blocked (37 за 3 години).
# 23.12.2026: позначка більше не лише в пам'яті. Після кожного перезапуску бот знову
# пробував слати всім, хто заблокував (ProPotsdam: 43 трасування за ранок 23.12), а
# щотижневе зведення 21.12 упало на 28 таких людях. Тепер (лише в самому боті, див.
# enable_gone_persistence у robot.py) список береться з housing_leave_event: остання подія
# людини «blocked» (my_chat_member) чи «blocked_send» (помилка відправки) = не слати, доки
# не прийде «unblocked» або вона сама не напише боту. «blocked_send» у вечірнє зведення не йде.
# 23.12.2026 (незалежна перевірка): у базі 9 людей з останньою подією «blocked», яким потім
# успішно пішли квартири (одна платна: 22 відправки, остання 23.12) - «unblocked» доходить
# не завжди. Тому (1) позначка, після якої в housing_send_log є успішна відправка, не діє;
# (2) позначка старша за HOUSING_GONE_RETRY_DAYS (14) днів знімається - одна спроба, і якщо
# людина справді пішла, нова «blocked_send» ще на 14 днів (раніше те саме давав перезапуск).
_GONE_USERS: Set[int] = set()
_GONE_AT: Dict[int, datetime] = {}
_EVER_GONE: Set[int] = set()
GONE_KINDS = ("blocked", "blocked_send")
try:
    GONE_RETRY = timedelta(days=float(os.getenv("HOUSING_GONE_RETRY_DAYS", "14") or 14))
except ValueError:
    GONE_RETRY = timedelta(days=14)
_gone_persist = False
_gone_loaded = False


def enable_gone_persistence() -> None:
    """Викликає robot.py на старті. Тести й разові скрипти лишаються з позначкою в пам'яті."""
    global _gone_persist
    _gone_persist = True
    _load_gone()


def _load_gone() -> None:
    global _gone_loaded
    if _gone_loaded or not _gone_persist:
        return
    _gone_loaded = True
    from database import HousingLeaveEvent

    from sqlalchemy import func

    session = DBSession()
    try:
        rows = (session.query(HousingLeaveEvent.user_id, HousingLeaveEvent.kind, HousingLeaveEvent.created_at)
                .filter(HousingLeaveEvent.kind.in_(GONE_KINDS + ("unblocked",)))
                .order_by(HousingLeaveEvent.created_at, HousingLeaveEvent.id).all())
        last: Dict[int, Tuple[str, Optional[datetime]]] = {}
        for uid, kind, at in rows:
            last[int(uid)] = (kind, at)
        marked = [uid for uid, (kind, _) in last.items() if uid > 0 and kind in GONE_KINDS]
        sent_after: Dict[int, datetime] = {}
        if marked:
            sent_after = dict(session.query(HousingSendLog.user_id, func.max(HousingSendLog.sent_at))
                              .filter(HousingSendLog.user_id.in_(marked)).group_by(HousingSendLog.user_id).all())
    except Exception:
        logger.exception("Could not load who blocked the bot")
        return
    finally:
        session.close()
    now = utc_now()
    reached = old = 0
    for uid in marked:
        at = last[uid][1]
        last_sent = sent_after.get(uid)
        if at is not None and last_sent is not None and last_sent > at:
            reached += 1          # після позначки квартира дійшла: людина досяжна
            continue
        _EVER_GONE.add(uid)
        if at is not None and now - at >= GONE_RETRY:
            old += 1              # давня позначка: дати одну спробу
            continue
        _GONE_USERS.add(uid)
        if at is not None:
            _GONE_AT[uid] = at
    logger.info("Blocked the bot (from housing_leave_event): %s; reached after the mark %s; older than %s days %s",
                len(_GONE_USERS), reached, int(GONE_RETRY.days), old)


def _persist_gone(user_id: int, kind: str) -> None:
    from database import HousingLeaveEvent

    session = DBSession()
    try:
        session.add(HousingLeaveEvent(user_id=int(user_id), kind=kind, had_filters=False, created_at=utc_now()))
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not remember that %s blocked the bot", user_id)
    finally:
        session.close()


def note_gone(user_id, persist: bool = True) -> None:
    """`persist=False` — подію вже записав той, хто кличе (my_chat_member, приймач Immowelt)."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return
    if user_id <= 0:          # групи й канали не чіпаємо
        return
    if is_gone(user_id):
        return
    _GONE_USERS.add(user_id)
    _GONE_AT[user_id] = utc_now()
    _EVER_GONE.add(user_id)
    if persist and _gone_persist:
        _persist_gone(user_id, "blocked_send")


def clear_gone(user_id) -> None:
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return
    _GONE_USERS.discard(user_id)
    _GONE_AT.pop(user_id, None)
    _EVER_GONE.discard(user_id)


def ever_gone(user_id) -> bool:
    """Позначка була (зокрема давня, знята для повторної спроби). Невдала повторна спроба -
    не новий «Заблокували бота» у вечірньому зведенні, а лише «blocked_send»."""
    _load_gone()
    try:
        return int(user_id) in _EVER_GONE
    except (TypeError, ValueError):
        return False


def returned(user_id) -> bool:
    """Людина сама написала боту, а була позначена: зняти позначку й записати «unblocked»,
    щоб після перезапуску її знову не вважали тою, що заблокувала. True — позначка була."""
    if not is_gone(user_id) and not ever_gone(user_id):
        return False
    clear_gone(user_id)
    if _gone_persist:
        _persist_gone(int(user_id), "unblocked")
    return True


def is_gone(user_id) -> bool:
    _load_gone()
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return False
    if user_id not in _GONE_USERS:
        return False
    at = _GONE_AT.get(user_id)
    if at is not None and utc_now() - at >= GONE_RETRY:
        _GONE_USERS.discard(user_id)      # давня позначка: одна спроба (див. GONE_RETRY)
        _GONE_AT.pop(user_id, None)
        return False
    return True


class DeliveryGate:
    """One per scan of a source: decides whether a match may go out now.

    A free-tier match that isn't old enough yet is simply skipped - not
    marked delivered - so the same match comes up again on a later scan and
    goes out once it is. A listing taken down before then is never sent to
    the free tier - instead it is written down as held (HousingHeldMatch) and
    housing_missed tells the person it was taken down while they waited.
    """

    def __init__(
        self, source: str, listing_model=None, now: Optional[datetime] = None, quiet_hours: bool = True,
    ) -> None:
        self.source = source
        self.now = now or utc_now()
        self.premium = premium_user_ids()
        self._listing_model = listing_model
        self._first_seen: Optional[Dict[str, datetime]] = None
        self._wants_rooms: Dict[int, bool] = {}
        # quiet_hours=False - для ручного «надіслати за останню годину»: там
        # людина сама попросила й чекає відповіді просто зараз.
        self._quiet_hours = quiet_hours
        self._night_hold: Dict[int, bool] = {}
        self._held: Optional[Set[Tuple[int, str]]] = None

    def _held_for_night(self, user_id: int) -> bool:
        if not self._quiet_hours:
            return False
        user_id = int(user_id)
        if user_id not in self._night_hold:
            self._night_hold[user_id] = night_hold(user_id, self.is_premium(user_id), self.now)
        return self._night_hold[user_id]

    def is_premium(self, user_id: int) -> bool:
        return int(user_id) in self.premium

    def _first_seen_at(self, listing: Dict) -> Optional[datetime]:
        value = listing.get("first_seen_at")
        if isinstance(value, datetime):
            return value
        if self._listing_model is None:
            return None
        if self._first_seen is None:
            session = DBSession()
            try:
                model = self._listing_model
                self._first_seen = {
                    str(key): seen for key, seen in session.query(model.listing_key, model.first_seen_at)
                }
            finally:
                session.close()
        return self._first_seen.get(str(listing.get("listing_key") or ""))

    def _sublet_unwanted(self, user_id: int, listing: Dict) -> bool:
        if listing.get("room_chosen"):      # WG-Gesucht: кімнату людина обрала окремою кнопкою (wggesucht_monitor)
            return False
        if not (sublet.is_sublet(listing.get("title")) or sublet.is_room_sized(listing.get("area_m2"))):
            return False
        user_id = int(user_id)
        if user_id not in self._wants_rooms:
            self._wants_rooms[user_id] = sublet.wants_rooms(user_id)
        return not self._wants_rooms[user_id]

    def due(self, user_id: int, listing: Dict, remember: bool = True) -> bool:
        """`remember=False` - for flats that don't really match the filter
        (Kleinanzeigen near-misses): no "it was taken down while you waited"
        notice for those."""
        if is_gone(user_id):        # заблокував бота: не пробуємо, доки сам не напише
            return False
        try:        # след фото прошлой квартиры не должен попасть в строку журнала следующей
            from user_jobs import housing_photo_fallback
            housing_photo_fallback.reset_trace()
        except Exception:  # noqa: BLE001
            pass
        # Суборенда — лише тим, хто шукає кімнату (див. user_jobs/sublet.py).
        # Не позначається доставленою: якщо людина потім обере кімнати, вона
        # отримає й це оголошення.
        if self._sublet_unwanted(user_id, listing):
            return False
        premium = self.is_premium(user_id)
        if premium:
            # Тиха ніч - лише для підписки; уранці квартира піде сама.
            return not self._held_for_night(user_id)
        if housing_tiers.free_over(self.now):
            # З HOUSING_FREE_END безкоштовної версії немає: квартири не йдуть (і «знято, поки чекали» не пишемо).
            return False
        first_seen = self._first_seen_at(listing)
        if first_seen is None or self.now - first_seen >= FREE_DELAY:
            return True
        if remember:
            self._remember_held(user_id, listing)
        return False

    def _remember_held(self, user_id: int, listing: Dict) -> None:
        """Записує, що квартира чекає на безкоштовну людину: якщо її знімуть
        раніше, housing_missed скаже про це (а не мовчки викине)."""
        key = str(listing.get("listing_key") or "")
        if not key:
            return
        session = DBSession()
        try:
            if self._held is None:
                self._held = {
                    (int(uid), str(k))
                    for uid, k in session.query(HousingHeldMatch.user_id, HousingHeldMatch.listing_key)
                    .filter(HousingHeldMatch.source == self.source)
                }
            if (int(user_id), key) in self._held:
                return
            session.add(HousingHeldMatch(
                user_id=int(user_id), source=self.source, listing_key=key,
                summary=listing_summary(listing), held_at=self.now,
            ))
            session.commit()
            self._held.add((int(user_id), key))
        except Exception:
            session.rollback()
            logger.exception("Could not remember a held %s flat for %s", self.source, user_id)
        finally:
            session.close()

    def footer(self, user_id: int, listing_key: Optional[str] = None) -> str:
        """Under every flat: the free-tier note, and the «✍️ Лист орендодавцю»
        link (a subscription feature; free people see it with a ⚡)."""
        premium = self.is_premium(user_id)
        text = "" if premium else free_footer(user_id)
        if listing_key and not premium:
            from user_jobs import housing_links

            text += housing_links.free_social_footer(user_id, self.source, str(listing_key))
        if listing_key:
            from user_jobs import housing_letter_store

            text += housing_letter_store.letter_link(user_id, self.source, str(listing_key), premium)
        return text

    def keyboard(self, user_id: int, listing_key: str, detail_url: Optional[str] = None):
        """28.11.2026 (H5a): кнопки под уведомлением («Відкрити в Потсдамботі» + «Оголошення на сайті») или None
        (ссылки Mini App нет, кнопки выключены, любая ошибка): тогда сообщение уходит как раньше."""
        try:
            from user_jobs import housing_links, housing_site_buttons
            from user_handlers import masters_hint

            if not masters_hint.SITE_BUTTONS or not masters_hint.APP_LINK:
                return None
            url = str(detail_url or "") or housing_links.stored_url(self._listing_model, str(listing_key))
            return housing_site_buttons.listing_keyboard(user_id, self.source, str(listing_key), url)
        except Exception:
            logger.exception("Could not build the site buttons of %s", listing_key)
            return None

    def finish(self, text: str, user_id: int, listing_key: str) -> str:
        """The ready notification: the portal address in it goes through our
        redirect (HOUSING_LINK_REDIRECT), then the footer. Any problem in the
        redirect leaves the direct link in the text."""
        try:
            from user_jobs import housing_links

            text = housing_links.rewrite_for_gate(text, user_id, self.source, str(listing_key), self._listing_model)
        except Exception:
            logger.exception("Could not route the link of %s through the redirect", listing_key)
        return text + self.footer(user_id, listing_key)

    def sent(self, user_id: int, listing_key: str, filter_id: Optional[int] = None) -> None:
        try:
            from user_jobs import housing_photo_fallback
            housing_photo_fallback.log_send(self.source)
        except Exception:  # noqa: BLE001  журнал не должен мешать доставке
            pass
        log_sent(
            user_id, self.source, listing_key, filter_id, delayed=not self.is_premium(user_id),
            snapshot=self._snapshot(listing_key),
        )
        forget_held(user_id, self.source, listing_key)

    def _snapshot(self, listing_key: str) -> Optional[str]:
        if self._listing_model is None:
            return None
        session = DBSession()
        try:
            row = session.query(self._listing_model).get(str(listing_key))
            if row is None:
                return None
            return listing_snapshot({column.name: getattr(row, column.name) for column in row.__table__.columns})
        except Exception:
            logger.exception("Could not snapshot %s %s", self.source, listing_key)
            return None
        finally:
            session.close()


def listing_summary(listing: Dict) -> str:
    """«Wohnung · Babelsberg · 3 кімн. · 75 м² · 850 €» без мови: цифри й
    позначки, які зрозумілі українською, російською й німецькою."""
    def num(value):
        try:
            return f"{float(value):g}"
        except (TypeError, ValueError):
            return ""
    parts = [str(listing.get("title") or "").strip()[:80], str(listing.get("address") or "").strip()[:60]]
    if num(listing.get("rooms")):
        parts.append(f"🚪 {num(listing.get('rooms'))}")
    if num(listing.get("area_m2")):
        parts.append(f"{num(listing.get('area_m2'))} m²")
    if num(listing.get("price_eur")):
        parts.append(f"{num(listing.get('price_eur'))} €")
    return " · ".join(part for part in parts if part)


def forget_held(user_id: int, source: str, listing_key: str) -> None:
    session = DBSession()
    try:
        session.query(HousingHeldMatch).filter(
            HousingHeldMatch.user_id == int(user_id),
            HousingHeldMatch.source == str(source),
            HousingHeldMatch.listing_key == str(listing_key),
        ).delete(synchronize_session=False)
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not forget a held %s flat for %s", source, user_id)
    finally:
        session.close()


def missed_notice(user_id: int, source_label: str, summary: str, listing_key: str = "", source: str = ""):
    """(text, keyboard) of "this flat was taken down before the free tier
    could send it" - the same for polled sources and Immowelt.
    25.11.2026: plus the real «⚡ Підписники отримали о … · відкрили: N» line
    (housing_links.listing_social_line) when there is something real to say."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    lang = i18n.get_lang(int(user_id))
    text = i18n.t(
        "housing.missed.notice", lang, source=html.escape(source_label), summary=html.escape(summary or "—"),
        hours=free_delay_hours(), price=PREMIUM_PRICE_EUR,
    )
    if listing_key:
        try:
            from user_jobs import housing_links
            line = housing_links.listing_social_line(str(listing_key), lang, source or None)
            if line:
                text += "\n\n" + html.escape(line)
        except Exception:
            logger.exception("Social line for the missed notice failed")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        i18n.t("housing.btn.request_access", lang), callback_data="housing:access_request",
    )]])
    return text, keyboard


# 28.11.2026: если Telegram не смог сам скачать фото, бот скачивает его и шлёт файлом (см. housing_photo_fallback).
try:
    from user_jobs import housing_photo_fallback as _housing_photo_fallback

    _housing_photo_fallback.install()
except Exception:  # noqa: BLE001  фото-запас не должен мешать запуску бота
    logger.exception("Could not install the photo fallback")
