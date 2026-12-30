"""«Показувати й кімнати в WG» одним дотиком (30.12.2026): у розсилці й у картці фільтра.

Вибір лежить окремою позначкою пошуку `criteria["wg_rooms"]` (wggesucht_matching.ROOMS_KEY) і діє лише на
WG-Gesucht. Чому не в `property_types`: порожній список там означає «усі три позначки», Immowelt і решта
площадок читають саме його, тож дописане «room» або згорнулось би назад у порожнє, або змінило б те, що
людина отримує звідти. Позначка нічого з цього не чіпає, а «Не показувати» просто знімає її.

Кнопки з розсилки (hcard:wra / wrz / wrn) діють на всі пошуки людини, що зараз працюють; кнопка в картці
(hcard:wr1 / wr0) — на відкритий фільтр. Пошук змінюється лише разом із номером власника.
"""

import html
from typing import Dict, Iterable, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import i18n
from user_handlers import housing_monitor as hm, housing_wg_link
from user_jobs import housing_area, housing_search_store, wggesucht_matching

PREFIX = "hcard:"
ON, OFF, DISMISS = "wra", "wrz", "wrn"
CARD_ON, CARD_OFF = "wr1", "wr0"
ACTIONS = (ON, OFF, DISMISS)
FROM_NEWS = "n"
MAX_CALLBACK = 64


def _t(key: str, lang: str, **kwargs) -> str:
    return i18n.t(f"housing.wgr.{key}", lang, **kwargs)


def covered(criteria: Dict) -> bool:
    """WG-Gesucht читаємо лише в Потсдамі й Берліні."""
    area = criteria.get("area")
    return housing_area.touches_potsdam(area) or housing_area.touches_berlin(area)


def set_rooms(search: Dict, on: bool) -> bool:
    """Увімкнути чи вимкнути кімнати в одному пошуку його власника. Повторний виклик нічого не змінює."""
    explicit = "room" in (search["criteria"].get("property_types") or [])
    # Без позначки діє вибір типів, тож «як було» — це саме її відсутність.
    value = None if explicit == on else on
    return housing_search_store.set_criteria_key(
        int(search["search_id"]), int(search["user_id"]), wggesucht_matching.ROOMS_KEY, value)


def _price(criteria: Dict, lang: str) -> str:
    warm, cold = criteria.get("max_price_warm_eur"), criteria.get("max_price_eur")
    if warm is not None:
        return _t("price_warm", lang, value=f"{float(warm):.0f}")
    if cold is not None:
        return _t("price_cold", lang, value=f"{float(cold):.0f}")
    return _t("price_any", lang)


def details(searches: Iterable[Tuple[int, Dict]], lang: str) -> List[str]:
    """Чесні примітки до ввімкнених фільтрів: ціна, площа, Берлін."""
    searches = list(searches)
    notes = ["\n".join(
        _t("line", lang, n=number, place=html.escape(housing_area.label(search["criteria"].get("area"), lang)),
           price=_price(search["criteria"], lang))
        for number, search in searches
    )]
    if any(search["criteria"].get("min_area_m2") for _number, search in searches):
        notes.append(_t("area_note", lang))
    if any(housing_area.touches_berlin(search["criteria"].get("area")) for _number, search in searches):
        notes.append(_t("berlin_note", lang))
    return notes


def _button(key: str, lang: str, data: str) -> list:
    return [InlineKeyboardButton(_t(key, lang), callback_data=data)]


def _off_data(searches: Iterable[Dict]) -> str:
    data = f"{PREFIX}{OFF}:" + ".".join(str(search["search_id"]) for search in searches)
    return data if len(data) <= MAX_CALLBACK else f"{PREFIX}{OFF}"


def turn_on(user_id: int, lang: str) -> Tuple[str, InlineKeyboardMarkup]:
    menu = [InlineKeyboardButton(_t("btn_filters", lang), callback_data="housing:self_manage")]
    if not housing_wg_link.source_enabled(user_id):
        return _t("no_access", lang), InlineKeyboardMarkup([_button("btn_pay", lang, "housing:pay:start")])
    shown = {int(item["search_id"]): (number, item) for number, item in enumerate(hm.user_searches(int(user_id)), 1)}
    if not shown:
        if housing_search_store.list_for_user(int(user_id)):
            # Приймач Immowelt мовчить, і стан фільтра зараз невідомий: не вгадуємо.
            return _t("later", lang), InlineKeyboardMarkup([_button("btn_on", lang, f"{PREFIX}{ON}")])
        return _t("no_filter", lang), InlineKeyboardMarkup([_button("btn_create", lang, "housing:self_add")])
    active = [(number, item) for number, item in shown.values() if not hm._search_paused(item)]
    paused = [number for number, item in shown.values() if hm._search_paused(item)]
    if not active:
        return _t("all_paused", lang), InlineKeyboardMarkup([menu])
    fitting = [(number, item) for number, item in active if covered(item["criteria"])]
    if not fitting:
        return _t("outside", lang), InlineKeyboardMarkup([menu])
    for _number, item in fitting:
        set_rooms(item, True)
    parts = [_t("on", lang)] + details(fitting, lang)
    if paused:
        parts.append(_t("paused_note", lang, numbers=", ".join(map(str, paused))))
    return "\n\n".join(parts), InlineKeyboardMarkup([
        _button("btn_off", lang, _off_data(item for _number, item in fitting)), menu])


def turn_off(user_id: int, lang: str, raw_ids: str = "") -> Tuple[str, InlineKeyboardMarkup]:
    """Лише пошуки цієї людини: чужий номер у кнопці просто не знайдеться."""
    wanted = {int(part) for part in str(raw_ids or "").split(".") if part.isdigit()}
    for search in housing_search_store.list_for_user(int(user_id)):
        if (not wanted or int(search["search_id"]) in wanted) and wggesucht_matching.rooms_on(search["criteria"]):
            set_rooms(search, False)
    return _t("off", lang), InlineKeyboardMarkup([_button("btn_on", lang, f"{PREFIX}{ON}")])


def handle(update, context, action: str, arg: Optional[str] = "") -> None:
    """Кнопки, що діють без відкритої картки."""
    query = update.callback_query
    user_id = int(update.effective_user.id)
    lang = i18n.get_lang(user_id)
    query.answer()
    from_news = action == DISMISS or arg == FROM_NEWS
    if from_news:       # текст новини лишається, кнопки прибираємо
        try:
            query.edit_message_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001 — друге натискання: кнопок уже немає
            pass
    if action == DISMISS:
        return
    text, markup = turn_off(user_id, lang, arg) if action == OFF else turn_on(user_id, lang)
    hm._edit_or_reply(update, text, markup, not from_news)


# --- картка фільтра ---------------------------------------------------------------------------------

def card_row(search: Dict, lang: str) -> list:
    criteria = search["criteria"]
    if not housing_wg_link.source_enabled(search.get("user_id")) or not covered(criteria):
        return []
    on = wggesucht_matching.rooms_on(criteria)
    return [_button("btn_off" if on else "btn_on", lang, f"{PREFIX}{CARD_OFF if on else CARD_ON}")]


def card_press(number: int, search: Dict, on: bool, lang: str) -> str:
    """Перемикає відкритий фільтр і повертає примітку під карткою."""
    if not housing_wg_link.source_enabled(search.get("user_id")) or not covered(search["criteria"]):
        return ""
    set_rooms(search, on)
    if not on:
        return _t("off", lang)
    parts = [_t("on", lang)] + details([(number, search)], lang)
    if hm._search_paused(search):
        parts.append(_t("card_paused", lang))
    return "\n\n".join(parts)
