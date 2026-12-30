"""WG-Gesucht: рідкий обхід списку для тих, кому джерело ввімкнено (рішення власника 30.12.2026).

Межі, які тут не можна послаблювати:
- лише сторінка списку, яку дозволяє robots.txt (звіряємо раз на добу самі); /api/ і сторінки оголошень
  не відкриваємо; без входу, без капчі, без проксі (trust_env=False) і без підміни браузера;
- капча, 403, 429 чи переадресація → джерело саме замовкає: 1 год, далі 2, 4, … до доби, запис у журнал.
  Повторів «ще раз зараз» немає;
- один запит на місто раз на 25 хвилин; Берлін — лише коли хтось увімкнений шукає там кімнату;
- нікого не ввімкнено — жодного запиту.

Вимикач без перезапуску: housing_wg_source у bot_switches.json (true / [id, …] / false), див.
user_handlers/housing_wg_link.py. Його перевіряємо перед кожним запитом і кожним повідомленням.
"""

import logging
import os
import time
from datetime import timedelta
from typing import Dict, List
from urllib.robotparser import RobotFileParser

import requests

import i18n
from user_jobs import (
    admin_digest, alert_cooldown, housing_search_store, housing_site_buttons, housing_tier, housing_tiers, sublet,
    wggesucht_matching, wggesucht_parser, wggesucht_store as store,
)

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; HousingSearch/1.0)"
ROBOTS_URL = wggesucht_parser.BASE_URL + "/robots.txt"
TIMEOUT = 30
CHECK_INTERVAL_SECONDS = max(20 * 60, int(os.getenv("WGGESUCHT_CHECK_INTERVAL_SECONDS", "1500") or 1500))
REGIONS = ("potsdam", "berlin")
PAGE_PAUSE_SECONDS = 12
# Перший прохід: список сортує «хто останній оновив», тож старе потім спливає нагору.
# Потсдам (≈8 сторінок) запам'ятовуємо весь, Берлін — тільки верх: він завеликий.
BASELINE_PAGES = {"potsdam": 12, "berlin": 3}
# Берлін: за 4 хвилини нагорі змінюються 20 карток із 28, і майже всі — старі, які автори підняли (замір
# 30.12.2026). Номери ростуть із часом, тож новим там вважаємо лише номер, більший за найбільший на першому
# проході. Відновлене старе оголошення через це не прийде — краще так, ніж потік старих.
TOP_NUMBER_REGIONS = ("berlin",)
# Після такої перерви те, що вгорі, вже не «щойно з'явилось»: знову лише запам'ятовуємо.
GAP = timedelta(hours=6)
BLOCK_CODES = (401, 403, 429, 503)
PAUSE_MIN = timedelta(hours=1)
PAUSE_MAX = timedelta(hours=24)
# Стільки чекає оголошення, поки в людини тиха ніч.
FRESH = timedelta(hours=12)
MAX_PER_SCAN = 8
MAX_PER_DAY = 40
CAPTION_LIMIT = 1024
STALE_AFTER = timedelta(hours=24)

_robots: Dict[str, object] = {"at": 0.0, "parser": None}


class Blocked(Exception):
    def __init__(self, reason: str, retry_after: int = 0):
        super().__init__(reason)
        self.retry_after = retry_after


class SwitchedOff(Exception):
    """Джерело вимкнули посеред обходу."""


def _enabled(user_id: int) -> bool:
    from user_handlers import housing_wg_link

    return housing_wg_link.source_enabled(user_id)


def _get(url: str):
    session = requests.Session()
    session.trust_env = False       # жодних проксі з оточення
    try:
        return session.get(
            url, timeout=TIMEOUT, allow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "de-DE,de;q=0.9"},
        )
    finally:
        session.close()


def _retry_after(response) -> int:
    raw = str((getattr(response, "headers", None) or {}).get("Retry-After") or "")
    return int(raw) if raw.isdigit() else 0


def _allowed_by_robots(url: str) -> bool:
    if _robots["parser"] is None or time.time() - float(_robots["at"]) > 24 * 3600:
        response = _get(ROBOTS_URL)
        if response.status_code in BLOCK_CODES or response.status_code != 200:
            raise Blocked(f"robots.txt: код {response.status_code}", _retry_after(response))
        parser = RobotFileParser()
        parser.parse(response.text.splitlines())
        _robots.update(at=time.time(), parser=parser)
    return _robots["parser"].can_fetch(USER_AGENT, url)


def _fetch_page(region: str, page: int) -> Dict:
    url = wggesucht_parser.page_url(region, page)
    if not _allowed_by_robots(url):
        raise Blocked("robots.txt закрив сторінку списку")
    response = _get(url)
    if response.status_code in BLOCK_CODES or 300 <= response.status_code < 400:
        raise Blocked(f"код {response.status_code}", _retry_after(response))
    response.raise_for_status()
    response.encoding = "utf-8"
    if wggesucht_parser.is_human_check(response.text):
        raise Blocked("перевірка «я людина»")
    return wggesucht_parser.parse_page(response.text, region)


def _fetch_region(region: str, users: List[int]) -> int:
    """Прочитати місто. Повертає, скільки нових, які можна надсилати."""
    last = store.status(region).get("at")
    baseline = last is None or store.utc_now() - last > GAP
    pages = BASELINE_PAGES[region] if baseline else 1
    found: Dict[str, Dict] = {}
    seen = set()
    for page in range(pages):
        if page:
            time.sleep(PAGE_PAUSE_SECONDS)
        if not any(_enabled(user_id) for user_id in users):
            raise SwitchedOff()
        try:
            result = _fetch_page(region, page)
        except wggesucht_parser.PageError:
            if page:
                break       # за останньою сторінкою карток немає
            raise
        fresh = set(result["keys"]) - seen
        if page and not fresh:
            break
        seen |= fresh
        for item in result["listings"]:
            found.setdefault(item["listing_key"], item)
    old_below = 0
    if region in TOP_NUMBER_REGIONS:
        if baseline:
            store.record_status(f"{region}_top", "ok", max(map(int, seen)))
        old_below = int(store.status(f"{region}_top").get("count") or 0)
    new = store.upsert(found.values(), baseline=baseline, old_below=old_below)
    store.record_status(region, "ok", len(found))
    logger.info("WG-Gesucht %s: pages=%s cards=%s usable=%s new=%s baseline=%s",
                region, pages if not baseline else page + 1, len(seen), len(found), new, baseline)
    return new


def _pause_after(exc: Blocked) -> timedelta:
    _until, streak = store.pause()
    wait = min(PAUSE_MAX, max(PAUSE_MIN * (2 ** min(streak, 5)), timedelta(seconds=exc.retry_after)))
    store.record_status("pause", "paused", streak + 1, str(exc), at=store.utc_now() + wait)
    return wait


def _alert_if_stale(reason: str) -> None:
    """Один рядок у вечірнє зведення, коли ввімкнене джерело добу не дає жодного вдалого обходу."""
    since = store.status("since").get("at")      # останній вдалий обхід або перша невдача
    if since is None:
        store.record_status("since", "ok")
        return
    if store.utc_now() - since < STALE_AFTER:
        return
    if alert_cooldown.due("wggesucht:fetch", STALE_AFTER):
        admin_digest.queue("wggesucht:fetch", f"⚠️ <b>WG-Gesucht: сутки без удачного обхода</b>\n\nПричина: {reason}. "
                                              "Бот сам делает паузы и защиту не обходит.")
        alert_cooldown.mark("wggesucht:fetch")


class _People:
    """Хто ввімкнений і які його пошуки зараз працюють (пауза — це пауза й тут)."""

    def __init__(self) -> None:
        self.premium = housing_tier.premium_user_ids()
        free_over = housing_tiers.free_over()
        self.searches: Dict[int, List[Dict]] = {}
        for search in housing_search_store.list_all():
            user_id = int(search["user_id"])
            if _enabled(user_id) and (user_id in self.premium or not free_over) and not housing_tier.is_gone(user_id):
                self.searches.setdefault(user_id, []).append(search)
        self._active: Dict[int, set] = {}

    def active(self, user_id: int) -> List[Dict]:
        if user_id not in self._active:
            from user_handlers import housing_monitor as hm
            try:
                self._active[user_id] = {
                    int(item["search_id"]) for item in hm.user_searches(user_id) if not hm._search_paused(item)
                }
            except Exception:
                logger.exception("WG-Gesucht: could not read the searches of a user")
                self._active[user_id] = set()
        return [item for item in self.searches[user_id] if int(item["search_id"]) in self._active[user_id]]

    def wants(self, region: str) -> List[int]:
        return [
            user_id for user_id, searches in self.searches.items()
            if any(wggesucht_matching.region_wanted(region, item["criteria"]) for item in searches)
            and any(wggesucht_matching.region_wanted(region, item["criteria"]) for item in self.active(user_id))
        ]


def _keyboard(gate, user_id: int, listing: Dict, lang: str):
    """Перша кнопка — оригінал на WG-Gesucht; «відкрити в боті-сайті» лишаємо, коли вона є."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    key, url = str(listing["listing_key"]), str(listing["detail_url"])
    common = gate.keyboard(user_id, key, url)
    rows = [list(row) for row in common.inline_keyboard] if common else []
    original = rows.pop()[0].url if rows else url
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(i18n.t("housing.wgs.open", lang), url=original)]] + rows)


def _send(bot, gate, user_id: int, listing: Dict) -> None:
    lang = i18n.get_lang(user_id)
    key = str(listing["listing_key"])
    text = gate.finish(wggesucht_matching.format_card(listing, lang), user_id, key)
    markup = housing_site_buttons.kw(_keyboard(gate, user_id, listing, lang))
    photo = str(listing.get("cover_image_url") or "")
    if photo and len(text) <= CAPTION_LIMIT:
        try:
            bot.send_photo(chat_id=user_id, photo=photo, caption=text, parse_mode="HTML", **markup)
            return
        except Exception as exc:
            if housing_tier.recipient_gone(exc):
                raise
            logger.info("WG-Gesucht: photo refused, sending the text only: %s", exc)
    bot.send_message(chat_id=user_id, text=text, parse_mode="HTML", disable_web_page_preview=True, **markup)


def _deliver(bot, people: _People, started: Dict[int, object]) -> int:
    now = store.utc_now()
    fresh = store.fresh_listings(now - FRESH)
    if not fresh:
        return 0
    gate = housing_tier.DeliveryGate(store.SOURCE, store.WgGesuchtListing)
    sent = 0
    for user_id in people.searches:
        mine = [item for item in fresh if item["first_seen_at"] > started[user_id]]
        if not mine:
            continue
        done, rooms = store.delivered(user_id), sublet.wants_rooms(user_id)
        room_left = min(MAX_PER_SCAN, MAX_PER_DAY - store.sent_since(user_id, now - timedelta(hours=24)))
        for listing in mine:
            if room_left <= 0:
                logger.info("WG-Gesucht: limit of messages reached for one user, the rest waits")
                break
            key = str(listing["listing_key"])
            if key in done:
                continue
            search = next((item for item in people.active(user_id)
                           if wggesucht_matching.matches(listing, item["criteria"], rooms)), None)
            if search is None:
                continue
            # Чи хоче людина кімнати, вже вирішив її пошук; спільне правило про суборенду дивиться лише на типи.
            if not gate.due(user_id, dict(listing, room_chosen=listing["kind"] == "room")):
                continue
            if not _enabled(user_id):
                break
            try:
                _send(bot, gate, user_id, listing)
            except Exception as exc:
                if housing_tier.recipient_gone(exc):
                    store.mark_delivered(user_id, key)
                    break
                logger.exception("WG-Gesucht: could not send listing %s", key)
                continue
            store.mark_delivered(user_id, key)
            gate.sent(user_id, key, None)
            room_left -= 1
            sent += 1
    return sent


def check_job(context) -> Dict[str, object]:
    people = _People()
    started = store.sync_users(people.searches)
    if not people.searches:
        return {"ok": 1, "enabled": 0, "sent": 0}
    new, error = 0, ""
    until, _streak = store.pause()
    if until is not None and store.utc_now() < until:
        logger.info("WG-Gesucht: paused until %s UTC, no requests", until.strftime("%d.%m %H:%M"))
        _alert_if_stale(store.status("pause").get("error") or "пауза")
        error = "paused"
    else:
        try:
            read = 0
            for region in REGIONS:
                users = people.wants(region)
                if not users:
                    continue
                if read:
                    time.sleep(PAGE_PAUSE_SECONDS)
                new += _fetch_region(region, users)
                read += 1
            if read:
                store.record_status("pause", "ok")
                store.record_status("since", "ok")
                store.record_status("global", "ok", new)
        except SwitchedOff:
            logger.info("WG-Gesucht: switched off during the scan")
            return {"ok": 1, "enabled": 0, "sent": 0}
        except Blocked as exc:
            wait = _pause_after(exc)
            error = str(exc)
            store.record_status("global", "error", error=error)
            logger.warning("WG-Gesucht: %s, no requests for %s", exc, wait)
            _alert_if_stale(error)
        except (requests.RequestException, wggesucht_parser.PageError) as exc:
            error = str(exc)[:200]
            store.record_status("global", "error", error=error)
            logger.warning("WG-Gesucht scan failed: %s", error)
            _alert_if_stale(error)
    sent = _deliver(context.bot, people, started)
    store.drop_old()
    logger.info("WG-Gesucht scan: people=%s new=%s sent=%s error=%s", len(people.searches), new, sent, error or "-")
    return {"ok": int(not error), "enabled": len(people.searches), "new": new, "sent": sent}
