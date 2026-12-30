"""«Кімнати на WG-Gesucht»: кнопка на готовий пошук площадки (30.12.2026).

Бот WG-Gesucht НЕ читає і жодного запиту туди не робить: умови площадки (п. 7) дозволяють дублювати
її сервіси лише за попередньою згодою, а сторінки оголошень закриває перевірка «ви людина».
Тож людині, яка шукає кімнату, даємо звичайне посилання на пошук у її місті й три кроки,
як увімкнути там Suchauftrag: листи про нові оголошення надсилає сама площадка.

Посилання — лише для міст, чий номер на площадці перевірено (Потсдам, Берлін). Для решти номер
вгадувати не можна (інше число = інше місто), тому там головна сторінка.

Вимикач: housing_wg_link у /app/config/bot_switches.json (діє без перезапуску) або HOUSING_WG_LINK:
true/1 — усім, [id, id] чи "id,id" — лише цим людям; немає ключа чи false/0 — нікому (за замовчуванням).
"""

from typing import Any, Dict, Optional

import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import i18n
from user_handlers import switches
from user_jobs import housing_area

ENV_NAME = "HOUSING_WG_LINK"
SWITCH_KEY = "housing_wg_link"
HOME_URL = "https://www.wg-gesucht.de/"
CITY_URLS = {
    housing_area.POTSDAM_CODE: "https://www.wg-gesucht.de/wg-zimmer-in-Potsdam.107.0.1.0.html",
    housing_area.BERLIN_CODE: "https://www.wg-gesucht.de/wg-zimmer-in-Berlin.8.0.1.0.html",
}
_ON = ("1", "true", "on", "yes")


def enabled(user_id: Any) -> bool:
    raw = os.environ.get(ENV_NAME, "").strip() or switches._file_cfg().get(SWITCH_KEY)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (list, tuple)):
        ids = raw
    else:
        text = str(raw or "").strip().lower()
        if text in _ON:
            return True
        ids = text.split(",")
    try:
        user = int(user_id)
    except (TypeError, ValueError):
        return False
    return user > 0 and str(user) in {str(item).strip() for item in ids}


def wants_room(criteria: Optional[Dict]) -> bool:
    """Лише явний вибір «Кімнати в WG»: усі три позначки (порожній список) кімнатою не вважаються."""
    return "room" in ((criteria or {}).get("property_types") or [])


def search_url(area: Optional[Dict]) -> str:
    """Місце фільтра → готовий пошук кімнат. Порожнє місце — Потсдам, як скрізь у боті."""
    code = str(area.get("code") or "") if area else housing_area.POTSDAM_CODE
    return CITY_URLS.get(code, HOME_URL)


def card_row(criteria: Dict, viewer_id: int, lang: str, callback_data: str) -> list:
    """Рядок кнопок для картки фільтра; порожньо — кнопки немає."""
    if not wants_room(criteria) or not enabled(viewer_id):
        return []
    return [[InlineKeyboardButton(i18n.t("housing.wg.btn", lang), callback_data=callback_data)]]


def hint(user_id: int, lang: str) -> str:
    """Підказка там, де обирають тип житла; порожньо — вимкнено."""
    return "\n\n" + i18n.t("housing.wg.hint", lang) if enabled(user_id) else ""


def screen(area: Optional[Dict], lang: str, back_callback: str):
    url = search_url(area)
    if url == HOME_URL:
        first = i18n.t("housing.wg.step1_home", lang)
    else:
        code = str(area.get("code") or "") if area else housing_area.POTSDAM_CODE
        city = housing_area.POTSDAM if code == housing_area.POTSDAM_CODE else housing_area.BERLIN
        first = i18n.t("housing.wg.step1", lang, city=city)
    text = i18n.t("housing.wg.screen", lang, step1=first)
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.wg.open", lang), url=url)],
        [InlineKeyboardButton(i18n.t("housing.card.btn.back", lang), callback_data=back_callback)],
    ])
