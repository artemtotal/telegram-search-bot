"""Scheduled ImmoScout24 scan: the mobile app's JSON API, no browser.

The website sits behind an AWS WAF image CAPTCHA; the app's API serves the
same Potsdam results to a plain POST (see `immoscout_parser`). Each scan
reads every result page (≈5 of 50, newest first), then each new listing's
own page once — for the full rent, the exact district and the gallery — and
only listings whose page has been read are matched: before that the warm
bound and the district would be guesses.

Since 02.11.2026 the scan also reads Berlin and the whole of Brandenburg
(`REGIONS`) for filters with a place (`housing_area`): only the new pages each
time and the full list once in four hours, and a listing page only for fresh
regional flats that fit somebody — there are thousands of them.

23.12.2026: a 429 used to pause the whole source for 30 minutes, and the full
Berlin list (≈100 pages in one go) hit a 429 on every attempt from 08.11 on:
Potsdam was read every 45 minutes instead of 15 and Brandenburg not at all
from 16.12. Now every kind of request (Potsdam, each region, listing pages)
has its own pause that grows 30 min → 1 h → 2 h → 4 h on repeated 429s and
resets after a success; regions are read at most every
`IMMOSCOUT_REGION_INTERVAL_MINUTES`; the full list is read in chunks of
`IMMOSCOUT_REGION_SWEEP_PAGES` pages over several scans. Fewer requests, not
more: no other client, address or proxy.

When the source went live (12.10.2026) every filter people had already made
got an ImmoScout24 part too (`_backfill_existing_searches`) — after the first
scan had stored the current listings, so that the flats already online on
that day count as seen and nobody gets two hundred messages at once.
"""

import html
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import requests
from telegram import InputMediaPhoto

import i18n
from database import ImmoscoutListing
from user_jobs import (
    admin_digest, alert_cooldown, delivery_dedup, housing_area, housing_search_store, housing_tier,
    immoscout_matching, immoscout_parser, immoscout_store,
)

logger = logging.getLogger(__name__)

from user_jobs import housing_site_buttons  # noqa: E402  (28.11.2026, H5a: кнопки под уведомлением)

CHECK_ENABLED = os.getenv("IMMOSCOUT_CHECK_ENABLED", "1") == "1"
TIMEOUT = int(os.getenv("IMMOSCOUT_TIMEOUT", "30") or 30)
CHECK_INTERVAL_SECONDS = 15 * 60
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
ERROR_ALERT_COOLDOWN = timedelta(hours=2)
# 50 оголошень на сторінку; у Потсдамі їх ≈200 — ліміт лише від нескінченного циклу.
MAX_PAGES = 10
# Скільки карток оголошень читати за один обхід. Першого дня їх ≈200 — решту
# дочитають наступні обходи, а нові оголошення зазвичай укладаються в один.
DETAILS_PER_SCAN = 40
DETAIL_PAUSE_SECONDS = 0.5
# Етап 1 «Берлін і Бранденбург» (02.11.2026, docs/housing-region-plan.md).
REGIONS = tuple(
    region.strip() for region in os.getenv("IMMOSCOUT_REGIONS", "berlin,brandenburg").split(",")
    if region.strip() in immoscout_parser.REGION_GEOCODES and region.strip() != "potsdam"
)
# 08.11.2026: повний обхід Берліна (≈94 сторінки підряд по 0,3 с) упирався в 429 Too Many Requests
# на ~53-й сторінці; 23.12.2026: і з паузою 1,5 с — на ~41-й, щоразу з 08.11. Тепер повний
# обхід іде частинами по REGION_SWEEP_PAGES сторінок за обхід, а регіони — не частіше REGION_INTERVAL.
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _backoff_steps() -> Tuple[timedelta, ...]:
    raw = os.getenv("IMMOSCOUT_BACKOFF_MINUTES", "") or "30,60,120,240"
    try:
        steps = tuple(timedelta(minutes=float(part)) for part in raw.split(",") if part.strip())
    except ValueError:
        steps = ()
    return steps or (timedelta(minutes=30), timedelta(hours=1), timedelta(hours=2), timedelta(hours=4))


REGION_FULL_SWEEP = timedelta(hours=_env_float("IMMOSCOUT_REGION_SWEEP_HOURS", 24))
REGION_INTERVAL = timedelta(minutes=_env_float("IMMOSCOUT_REGION_INTERVAL_MINUTES", 30))
REGION_SWEEP_PAGES = max(1, int(_env_float("IMMOSCOUT_REGION_SWEEP_PAGES", 8)))
REGION_MAX_PAGES = 120
REGION_NEW_PAGES = 10
REGION_PAGE_PAUSE = 0.3
REGION_FULL_PAGE_PAUSE = 1.5
# Пауза після 429 — окремо для кожного виду запиту («potsdam», «berlin», «brandenburg»,
# «expose»): 30 хв → 1 год → 2 год → 4 год, якщо після паузи знову 429; успіх скидає.
BACKOFF_STEPS = _backoff_steps()
POTSDAM = "potsdam"
EXPOSE = "expose"
# Незалежна перевірка 23.12: Потсдам і картки (без картки квартира не розсилається) - те, за що
# платять; їх сходинки не вище години (раніше пауза була 30 хв завжди), лише регіони - до 4 год.
# Retry-After від сервісу все одно діє, якщо він довший.
PRIORITY_MAX = timedelta(minutes=_env_float("IMMOSCOUT_POTSDAM_BACKOFF_MAX_MINUTES", 60))


class RateLimited(requests.HTTPError):
    """429 від API: зачекати, це не поломка (тривогу не шлемо)."""


def _backoff_state(kind: str) -> Tuple[int, Optional[datetime]]:
    """(сходинка, пауза до) — у таблиці статусів, тож переживає перезапуск."""
    row = immoscout_store.latest_status_for(f"backoff:{kind}") or {}
    if row.get("last_status") != "backoff":
        return 0, None
    try:
        until = datetime.fromisoformat(str(row.get("last_error") or ""))
    except ValueError:
        until = None
    return int(row.get("listings_count") or 0), until


def paused(kind: str) -> bool:
    _, until = _backoff_state(kind)
    return until is not None and immoscout_store.utc_now() < until


def paused_until(kind: str) -> Optional[datetime]:
    _, until = _backoff_state(kind)
    return until if until is not None and immoscout_store.utc_now() < until else None


def _retry_after(response) -> Optional[timedelta]:
    """Заголовок Retry-After у секундах, якщо сервіс його назвав (не більше доби)."""
    try:
        value = int(str((getattr(response, "headers", None) or {}).get("Retry-After") or "").strip())
    except ValueError:
        return None
    return timedelta(seconds=min(max(value, 0), 86400)) if value > 0 else None


def _back_off(kind: str = POTSDAM, at_least: Optional[timedelta] = None) -> datetime:
    level, _ = _backoff_state(kind)
    level = min(level + 1, len(BACKOFF_STEPS))
    step = BACKOFF_STEPS[level - 1]
    if kind in (POTSDAM, EXPOSE):
        step = min(step, PRIORITY_MAX)
    pause = max(step, at_least or timedelta(0))
    until = immoscout_store.utc_now() + pause
    immoscout_store.record_status_for(f"backoff:{kind}", "backoff", listings_count=level, error=until.isoformat())
    logger.warning("ImmoScout24 %s: 429 Too Many Requests — pause %s min (step %s/%s) until %s",
                   kind, int(pause.total_seconds() // 60), level, len(BACKOFF_STEPS), until)
    return until


def _succeeded(kind: str) -> None:
    """Запит цього виду пройшов: пауза скинута, час останнього успіху — для сторожа джерел."""
    level, until = _backoff_state(kind)
    if level or until:
        immoscout_store.record_status_for(f"backoff:{kind}", "clear")
    immoscout_store.record_status_for(f"ok:{kind}", "ok")


def _reset_backoff() -> None:
    """Для тестів і ручного запуску: зняти всі паузи."""
    for kind in (POTSDAM, EXPOSE) + tuple(immoscout_parser.REGION_GEOCODES):
        immoscout_store.record_status_for(f"backoff:{kind}", "clear")
# Картку читаємо лише свіжим оголошенням регіону: старі, що вже були онлайн,
# новій людині все одно не розсилаються (база фільтра).
REGION_DETAIL_WINDOW = timedelta(days=2)
GALLERY_ALBUM_MAX = 10
CAPTION_LIMIT = 1024
# Позначка в immoscout_status: існуючим фільтрам частину ImmoScout24 вже додано.
BACKFILL_KEY = "backfill_existing_searches"
SOURCE = "immoscout"
# Фільтри одного кооперативу — до них портали не додаємо.
KARLMARX_ONLY = {"karlmarx"}
# Обмін квартир: Kleinanzeigen їх відкидає давно, тут вони за 20.10 пішли
# 53 людям (вечірня самоперевірка 20.10.2026). Сама перевірка — у
# immoscout_matching.is_swap, щоб діяла на всіх шляхах відправки.
_is_swap = immoscout_matching.is_swap


def _headers() -> Dict[str, str]:
    return {"User-Agent": immoscout_parser.USER_AGENT, "Accept": "application/json"}


def _list_page(region: str, page: int) -> Dict:
    response = requests.post(
        immoscout_parser.LIST_URL,
        params=dict(immoscout_parser.list_params(region), pagenumber=page),
        json=immoscout_parser.LIST_BODY,
        headers=_headers(),
        timeout=TIMEOUT,
    )
    if getattr(response, "status_code", 200) == 429:
        _back_off(region, _retry_after(response))
        raise RateLimited(f"429 Too Many Requests ({region}, page {page})", response=response)
    response.raise_for_status()
    return response.json()


def _fetch_listings() -> List[Dict]:
    """Уся видача Потсдама — щообходу, як до 02.11.2026."""
    listings: List[Dict] = []
    seen = set()
    page = 1
    while page <= MAX_PAGES:
        payload = _list_page("potsdam", page)
        for listing in immoscout_parser.parse_listings(payload):
            if listing["listing_key"] not in seen:
                seen.add(listing["listing_key"])
                listings.append(listing)
        if page >= immoscout_parser.page_count(payload):
            break
        page += 1
    return listings


def _read_pages(region: str, known: set, start: int, limit: int, stop_when_stale: bool,
                pause: float) -> Tuple[List[Dict], Optional[int]]:
    """Сторінки видачі регіону від `start`, не більше `limit` штук.

    Повертає (оголошення, наступна сторінка або None, якщо видача скінчилась).
    `stop_when_stale` — зупинитися на першій сторінці без жодного нового.
    На 429 виняток несе `partial` (що встигли) і `next_page` (з якої продовжити)."""
    listings: List[Dict] = []
    seen = set()
    page = start
    while page < start + limit:
        try:
            payload = _list_page(region, page)
        except RateLimited as exc:
            exc.partial = listings   # що встигли — зберегти, але не як повний обхід
            exc.next_page = page
            raise
        fresh = 0
        for listing in immoscout_parser.parse_listings(payload):
            key = listing["listing_key"]
            if key in seen:
                continue
            seen.add(key)
            fresh += key not in known
            listings.append(dict(listing, region=region))
        if page >= immoscout_parser.page_count(payload):
            return listings, None
        if stop_when_stale and not fresh:
            break
        page += 1
        if page < start + limit:
            time.sleep(pause)
    return listings, page


def _fetch_region(region: str, known: set, full: bool) -> List[Dict]:
    """Видача Берліна чи Бранденбургу, найновіші першими: лише нові сторінки
    (до першої без жодного нового) або, з `full`, уся видача одним заходом."""
    if full:
        return _read_pages(region, known, 1, REGION_MAX_PAGES, False, REGION_FULL_PAGE_PAUSE)[0]
    return _read_pages(region, known, 1, REGION_NEW_PAGES, True, REGION_PAGE_PAUSE)[0]


def _sweep_cursor(region: str) -> Tuple[Optional[int], Optional[datetime]]:
    """Незавершений повний обхід: (з якої сторінки далі, коли почався) або (None, None)."""
    row = immoscout_store.latest_status_for(f"region_sweep:{region}") or {}
    if row.get("last_status") != "running":
        return None, None
    try:
        started = datetime.fromisoformat(str(row.get("last_error") or ""))
    except ValueError:
        return None, None
    return max(1, int(row.get("listings_count") or 1)), started


def _full_sweep_due(region: str) -> bool:
    if _sweep_cursor(region)[0] is not None:
        return True
    last = (immoscout_store.latest_status_for(f"region_full:{region}") or {}).get("last_checked_at")
    return last is None or immoscout_store.utc_now() - last >= REGION_FULL_SWEEP


def _region_due(region: str) -> bool:
    last = (immoscout_store.latest_status_for(f"region:{region}") or {}).get("last_checked_at")
    return last is None or immoscout_store.utc_now() - last >= REGION_INTERVAL


def _sweep_chunk(region: str, known: set, skip) -> List[Dict]:
    """Наступна частина повного обходу регіону (REGION_SWEEP_PAGES сторінок).

    Коли видача дочитана до кінця — знятими стають квартири регіону, яких не
    бачили від початку цього повного обходу."""
    start, started = _sweep_cursor(region)
    if start is None:
        start, started = 1, immoscout_store.utc_now()
    try:
        listings, next_page = _read_pages(region, known, start, REGION_SWEEP_PAGES, False, REGION_FULL_PAGE_PAUSE)
    except RateLimited as exc:
        immoscout_store.record_status_for(f"region_sweep:{region}", "running",
                                          listings_count=getattr(exc, "next_page", start), error=started.isoformat())
        raise
    listings = [item for item in listings if item["listing_key"] not in skip]
    immoscout_store.upsert_listings(listings, region=region, deactivate_missing=False)
    if next_page is None:
        removed = immoscout_store.deactivate_unseen(region, started)
        immoscout_store.record_status_for(f"region_sweep:{region}", "idle")
        immoscout_store.record_status_for(f"region_full:{region}", "ok", listings_count=len(listings))
        logger.info("ImmoScout24 %s full sweep finished (pages from %s), taken down %s", region, start, removed)
    else:
        immoscout_store.record_status_for(f"region_sweep:{region}", "running",
                                          listings_count=next_page, error=started.isoformat())
    return listings


def _scan_regions(bot, skip=frozenset()) -> List[Dict]:
    """Берлін і Бранденбург (етап 1, 02.11.2026). Помилка тут не зупиняє Потсдам.

    Кожен регіон — не частіше REGION_INTERVAL і зі своєю паузою після 429; частина
    повного обходу — щонайбільше одному регіону за обхід. Після 429 у цьому обході
    інші регіони чекають наступного (не підганяти ліміт), але їх пауза не чіпає.
    Повертає нові оголошення регіонів цього обходу (для читання карток)."""
    fetched: List[Dict] = []
    known = immoscout_store.known_keys()
    sweep_done = False
    for region in REGIONS:
        if paused(region) or not _region_due(region):
            continue
        try:
            # Потсдамські квартири з пошуку «Бранденбург» — справа потсдамського пошуку.
            listings = [item for item in _fetch_region(region, known, False) if item["listing_key"] not in skip]
            stored = immoscout_store.upsert_listings(listings, region=region, deactivate_missing=False)
            fetched.extend(listings)
            swept: List[Dict] = []
            if not sweep_done and _full_sweep_due(region):
                sweep_done = True
                swept = _sweep_chunk(region, known, skip)
                fetched.extend(swept)
        except RateLimited as exc:
            partial = [item for item in getattr(exc, "partial", []) if item["listing_key"] not in skip]
            if partial:   # неповний обхід: нові зберігаємо, знятими нічого не позначаємо
                immoscout_store.upsert_listings(partial, region=region, deactivate_missing=False)
                fetched.extend(partial)
            immoscout_store.record_status_for(f"region:{region}", "rate_limited", error=str(exc))
            break
        except Exception as exc:
            previous = immoscout_store.latest_status_for(f"region:{region}")
            _notify_admin_fetch_failed(bot, exc, previous)
            immoscout_store.record_status_for(f"region:{region}", "error", error=str(exc))
            logger.warning("ImmoScout24 %s scan failed: %s", region, exc)
            continue
        _succeeded(region)
        immoscout_store.record_status_for(f"region:{region}", "ok", listings_count=stored)
        logger.info("ImmoScout24 %s scan listings=%s new=%s sweep_pages_listings=%s", region, len(listings),
                    sum(1 for item in listings if item["listing_key"] not in known), len(swept))
    return fetched


def _wanted_by_someone(listing: Dict, filters: List[Dict]) -> bool:
    """Квартира поза Потсдамом підходить хоч комусь за тим, що видно у видачі.

    Картки читаємо лише таким: у Берліні й Бранденбурзі тисячі оголошень, а
    шукають там поки одиниці."""
    return any(filt.get("area") and immoscout_matching.matches_filter(listing, filt) for filt in filters)


def _detail_candidates(potsdam: List[Dict], regional: List[Dict], filters: List[Dict]) -> List[Dict]:
    """Потсдам — усі, як раніше; регіони — нові (до 2 діб), що комусь підходять."""
    recent = immoscout_store.recent_keys_without_details(immoscout_store.utc_now() - REGION_DETAIL_WINDOW)
    seen = {item["listing_key"] for item in potsdam}
    picked = []
    for listing in regional:
        key = listing["listing_key"]
        if key in seen or key not in recent or housing_area.from_potsdam_search(listing):
            continue
        seen.add(key)
        if _wanted_by_someone(listing, filters):
            picked.append(listing)
    return list(potsdam) + picked


def _add_details(listings: List[Dict]) -> int:
    """Дочитує картки оголошень, яких ще не читали (найновіші — першими)."""
    if paused(EXPOSE):
        return 0
    known = immoscout_store.keys_with_details()
    filled = 0
    limited = False
    for listing in listings:
        if filled >= DETAILS_PER_SCAN:
            break
        key = listing["listing_key"]
        if key in known:
            continue
        try:
            response = requests.get(
                immoscout_parser.EXPOSE_API_URL.format(listing_id=key), headers=_headers(), timeout=TIMEOUT,
            )
            if getattr(response, "status_code", 200) == 429:
                # 23.12.2026: раніше 429 тут лише писався в журнал, і обхід смикав ще до 40 карток.
                _back_off(EXPOSE, _retry_after(response))
                limited = True
                break
            response.raise_for_status()
            details = immoscout_parser.parse_expose(response.json())
        except Exception as exc:
            logger.warning("Could not read ImmoScout24 listing %s: %s", key, exc)
            continue
        for field in ("price_eur", "price_warm_eur", "address", "district"):
            if details.get(field) not in (None, ""):
                listing[field] = details[field]
        if details.get("gallery_urls"):
            listing["gallery_urls"] = details["gallery_urls"]
        listing["detail_fetched"] = True
        filled += 1
        time.sleep(DETAIL_PAUSE_SECONDS)
    # Незалежна перевірка 23.12: 429 після кількох прочитаних карток раніше тут же скидав
    # щойно поставлену паузу, і наступний обхід за 15 хв знову бив у ліміт зі сходинки 1.
    if filled and not limited:
        _succeeded(EXPOSE)
    return filled


def _filter_kwargs(criteria: Dict) -> Dict:
    return {
        "districts": ",".join(str(d) for d in (criteria.get("districts") or [])),
        **{key: criteria.get(key) for key in (
            "min_rooms", "max_rooms", "min_area_m2", "max_area_m2",
            "min_price_eur", "max_price_eur", "min_price_warm_eur", "max_price_warm_eur",
        )},
    }


def _backfill_existing_searches() -> int:
    """Раз за весь час: додати ImmoScout24 до кожного вже створеного фільтра."""
    if immoscout_store.latest_status_for(BACKFILL_KEY):
        return 0
    added = 0
    for search in housing_search_store.list_all():
        sources = {source for source, _ in search["members"]}
        if SOURCE in sources:
            continue
        if sources and sources <= KARLMARX_ONLY:
            # Старий фільтр «лише Karl Marx» — без цін і районів: портал із
            # ним розсилав би все підряд (12.10 так прийшли квартири по 2600 €).
            continue
        criteria = search["criteria"]
        filter_id = immoscout_store.create_filter(
            user_id=search["user_id"], title="ImmoScout24", **_filter_kwargs(criteria),
        )
        housing_search_store.add_member(search["search_id"], SOURCE, filter_id)
        added += 1
    immoscout_store.record_status_for(BACKFILL_KEY, "done", listings_count=added)
    logger.info("ImmoScout24 added to %s existing filters", added)
    return added


def _send_listing(bot, chat_id: int, listing: Dict, text: str, reply_markup=None) -> bool:
    """Галерея з текстом підписом; False — текст треба надіслати окремо."""
    photos = [url for url in (listing.get("gallery_urls") or []) if str(url).strip()]
    if not photos:
        cover = str(listing.get("cover_image_url") or "").strip()
        photos = [cover] if cover else []
    photos = photos[:GALLERY_ALBUM_MAX]
    if not photos:
        return False
    caption = text if len(text) <= CAPTION_LIMIT else None
    try:
        if len(photos) == 1:
            bot.send_photo(
                chat_id=chat_id, photo=photos[0], caption=caption, parse_mode="HTML" if caption else None,
                **housing_site_buttons.kw(reply_markup if caption else None),
            )
        else:
            media = []
            for index, url in enumerate(photos, start=1):
                item_kwargs = {"media": url}
                if index == 1 and caption:
                    item_kwargs["caption"] = caption
                    item_kwargs["parse_mode"] = "HTML"
                media.append(InputMediaPhoto(**item_kwargs))
            bot.send_media_group(chat_id=chat_id, media=media)
            if caption:
                housing_site_buttons.after_album(bot, chat_id, reply_markup)
        return caption is not None
    except Exception:
        logger.exception("Could not send ImmoScout24 post to %s", chat_id)
        return False


def _should_alert_fetch_error(previous_status: Dict) -> bool:
    if not previous_status or previous_status.get("last_status") != "error":
        return True
    return alert_cooldown.due("immoscout:fetch", ERROR_ALERT_COOLDOWN)


def _notify_admin_fetch_failed(bot, error: Exception, previous_status: Dict) -> bool:
    if not ADMIN_ID or not _should_alert_fetch_error(previous_status):
        return False
    status_code = getattr(getattr(error, "response", None), "status_code", None)
    hint = ""
    if status_code == 429:   # 08.11.2026: перевантаження — не поломка, без тривоги
        return False
    if status_code in (401, 403):
        hint = (
            f"\n\n🚫 Код {status_code} — схоже, API застосунку перестало пускати нас. "
            "Можливо, треба оновити версію в USER_AGENT (immoscout_parser)."
        )
    text = f"⚠️ <b>ImmoScout24: не вдалося перевірити оголошення</b>\n\nПричина: {html.escape(str(error))}{hint}"
    try:
        admin_digest.queue("immoscout:fetch", text)
        alert_cooldown.mark("immoscout:fetch")
        return True
    except Exception:
        logger.exception("Could not notify admin about an ImmoScout24 fetch failure")
        return False


def check_job(context) -> Dict[str, int]:
    if not CHECK_ENABLED:
        immoscout_store.record_status("disabled", listings_count=0)
        return {"ok": 1, "enabled": 0, "sent": 0}
    bot = context.bot
    # Потсдам — головне: на його паузі не ходимо й у регіони (не витрачати ліміт).
    # Пауза регіону чи карток Потсдам не зупиняє (23.12.2026).
    until = paused_until(POTSDAM)
    if until is not None:
        immoscout_store.record_status("rate_limited", listings_count=0, error=f"pause after 429 until {until:%H:%M} UTC")
        return {"ok": 1, "enabled": 1, "sent": 0, "rate_limited": 1}
    try:
        all_listings = _fetch_listings()
        _succeeded(POTSDAM)
    except RateLimited as exc:
        immoscout_store.record_status("rate_limited", listings_count=0, error=str(exc))
        return {"ok": 1, "enabled": 1, "sent": 0, "rate_limited": 1}
    except Exception as exc:
        previous_status = immoscout_store.latest_status()
        alerted = _notify_admin_fetch_failed(bot, exc, previous_status)
        immoscout_store.record_status("error", listings_count=0, error=str(exc))
        logger.warning("ImmoScout24 scan failed; admin_alerted=%s: %s", alerted, exc)
        return {"ok": 0, "enabled": 1, "sent": 0, "admin_alerted": int(alerted)}
    potsdam_keys = {item["listing_key"] for item in all_listings}
    regional = _scan_regions(bot, skip=potsdam_keys)
    detailed = _add_details(_detail_candidates(all_listings, regional, immoscout_store.list_filters(active_only=True)))
    stored = immoscout_store.upsert_listings(all_listings)
    for region in REGIONS:
        read = [item for item in regional if item.get("region") == region and item.get("detail_fetched")]
        if read:
            immoscout_store.upsert_listings(read, region=region, deactivate_missing=False)
    immoscout_store.record_status("ok", listings_count=stored)
    try:
        _backfill_existing_searches()
    except Exception:
        logger.exception("Could not add ImmoScout24 to existing filters")
    # Лише ті, чию картку прочитано: до того невідомі повна оренда й точний район.
    active_listings = [
        item for item in immoscout_store.list_active_listings()
        if item.get("detail_fetched") and not _is_swap(item)
    ]
    filters = immoscout_store.list_filters(active_only=True)
    matches = immoscout_store.select_unsent_matches(active_listings, filters, immoscout_store.delivered_pairs())
    sent = 0
    dedup = delivery_dedup.PerUserDedup()
    gate = housing_tier.DeliveryGate(SOURCE, ImmoscoutListing)
    for filt, listing in matches:
        chat_id = int(filt["user_id"])
        listing_key = str(listing["listing_key"])
        if not gate.due(chat_id, listing):
            continue
        if not dedup.claim(chat_id, listing_key):
            immoscout_store.mark_delivered(int(filt["filter_id"]), listing_key)
            continue
        text = immoscout_matching.format_notification(listing, lang=i18n.get_lang(chat_id))
        text = gate.finish(text, chat_id, listing_key)
        markup = gate.keyboard(chat_id, listing_key, listing.get("detail_url"))
        try:
            if not _send_listing(bot, chat_id, listing, text, **housing_site_buttons.kw(markup)):
                bot.send_message(
                    chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=False, **housing_site_buttons.kw(markup),
                )
        except Exception as exc:
            # Людина заблокувала бота чи видалила акаунт: пробувати далі марно.
            # Раніше виняток тут обривав увесь обхід, і всі фільтри після неї
            # не отримували нічого (знайдено 12.10.2026).
            if housing_tier.recipient_gone(exc):
                immoscout_store.mark_delivered(int(filt["filter_id"]), listing_key)
            else:
                logger.exception("Could not send immoscout listing %s to %s", listing_key, chat_id)
            continue
        immoscout_store.mark_delivered(int(filt["filter_id"]), listing_key)
        gate.sent(chat_id, listing_key, int(filt["filter_id"]))
        sent += 1
    logger.info(
        "ImmoScout24 scan total=%s stored=%s details=%s filters=%s sent=%s",
        len(all_listings), stored, detailed, len(filters), sent,
    )
    return {"ok": 1, "enabled": 1, "stored": stored, "filters": len(filters), "sent": sent}
