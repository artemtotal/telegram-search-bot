"""«Кімнати на WG-Gesucht»: кнопка на готовий пошук площадки (30.12.2026).

Сама кнопка жодного запиту до площадки не робить: це звичайне посилання на пошук у місті людини й три
кроки, як увімкнути там Suchauftrag (листи про нові оголошення надсилає сама площадка).

Окремо, за другим вимикачем housing_wg_source (HOUSING_WG_SOURCE), працює джерело: бот рідко читає
сторінку списку (user_jobs/wggesucht_monitor.py). Кому воно ввімкнене, тому кнопка лишається запасною,
а тексти кажуть, що бот сам надсилає оголошення звідти.

Посилання — лише для міст, чий номер на площадці перевірено (Потсдам, Берлін). Для решти номер
вгадувати не можна (інше число = інше місто), тому там головна сторінка.

Вимикачі: housing_wg_link і housing_wg_source у /app/config/bot_switches.json (діє без перезапуску) або змінні оточення:
true/1 — усім, "paid" — усім, у кого зараз діє підписка (housing_tier.premium_user_ids), [id, id] чи "id,id" — лише цим людям; немає ключа чи false/0 — нікому (за замовчуванням).
"""

import logging
import os
import time
from typing import Any, Dict, FrozenSet, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import i18n
from user_handlers import switches
from user_jobs import housing_area, housing_tier, wggesucht_matching

ENV_NAME = "HOUSING_WG_LINK"
SWITCH_KEY = "housing_wg_link"
SOURCE_ENV_NAME = "HOUSING_WG_SOURCE"
SOURCE_SWITCH_KEY = "housing_wg_source"
HOME_URL = "https://www.wg-gesucht.de/"
CITY_URLS = {
    housing_area.POTSDAM_CODE: "https://www.wg-gesucht.de/wg-zimmer-in-Potsdam.107.0.1.0.html",
    housing_area.BERLIN_CODE: "https://www.wg-gesucht.de/wg-zimmer-in-Berlin.8.0.1.0.html",
}
_ON = ("1", "true", "on", "yes")
PAID = "paid"
PAID_TTL_SECONDS = 60
_paid: Dict[str, Any] = {"at": None, "ids": frozenset()}
logger = logging.getLogger(__name__)


def enabled(user_id: Any) -> bool:
    return _listed(ENV_NAME, SWITCH_KEY, user_id)


def source_enabled(user_id: Any) -> bool:
    return _listed(SOURCE_ENV_NAME, SOURCE_SWITCH_KEY, user_id)


def _paid_ids() -> FrozenSet[int]:
    """Платні зараз. Список питаємо щонайбільше раз на хвилину, а не на кожне оголошення."""
    now = time.monotonic()
    if _paid["at"] is None or now - _paid["at"] >= PAID_TTL_SECONDS:
        try:
            _paid["ids"] = frozenset(housing_tier.premium_user_ids())
        except Exception:
            logger.exception("Could not read the paid users, keeping the previous list")
        _paid["at"] = now
    return _paid["ids"]


def _listed(env_name: str, key: str, user_id: Any) -> bool:
    raw = os.environ.get(env_name, "").strip() or switches._file_cfg().get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (list, tuple)):
        ids = raw
    else:
        text = str(raw or "").strip().lower()
        if text in _ON:
            return True
        if text == PAID:
            return str(user_id).isdigit() and int(user_id) > 0 and int(user_id) in _paid_ids()
        ids = text.split(",")
    try:
        user = int(user_id)
    except (TypeError, ValueError):
        return False
    return user > 0 and str(user) in {str(item).strip() for item in ids}


def wants_room(criteria: Optional[Dict]) -> bool:
    """Лише явний вибір «Кімнати в WG» або кнопка «показувати кімнати»: усі три позначки (порожній список)
    кімнатою не вважаються."""
    return wggesucht_matching.rooms_on(criteria or {})


def search_url(area: Optional[Dict]) -> str:
    """Місце фільтра → готовий пошук кімнат. Порожнє місце — Потсдам, як скрізь у боті."""
    code = str(area.get("code") or "") if area else housing_area.POTSDAM_CODE
    return CITY_URLS.get(code, HOME_URL)


def card_row(criteria: Dict, viewer_id: int, lang: str, callback_data: str) -> list:
    """Рядок кнопок для картки фільтра; порожньо — кнопки немає."""
    if not wants_room(criteria) or not (enabled(viewer_id) or source_enabled(viewer_id)):
        return []
    return [[InlineKeyboardButton(i18n.t("housing.wg.btn", lang), callback_data=callback_data)]]


def hint(user_id: int, lang: str) -> str:
    """Підказка там, де обирають тип житла; порожньо — вимкнено. «Бот цей майданчик не читає» —
    лише поки джерело для людини вимкнене."""
    if source_enabled(user_id):
        return "\n\n" + i18n.t("housing.wg.hint_source", lang)
    return "\n\n" + i18n.t("housing.wg.hint", lang) if enabled(user_id) else ""


def type_question(user_id: int, lang: str) -> str:
    """Питання майстра «Що шукаєте?»: зі словами «лише Immowelt» — поки джерело вимкнене."""
    if source_enabled(user_id):
        return i18n.t("housing.wg.type_question", lang) + hint(user_id, lang)
    return i18n.t("housing.ptype.question", lang) + hint(user_id, lang)


def screen(area: Optional[Dict], lang: str, back_callback: str, source_on: bool = False):
    url = search_url(area)
    if url == HOME_URL:
        first = i18n.t("housing.wg.step1_home", lang)
    else:
        code = str(area.get("code") or "") if area else housing_area.POTSDAM_CODE
        city = housing_area.POTSDAM if code == housing_area.POTSDAM_CODE else housing_area.BERLIN
        first = i18n.t("housing.wg.step1", lang, city=city)
    intro = i18n.t("housing.wg.intro_source" if source_on else "housing.wg.intro", lang)
    text = i18n.t("housing.wg.screen", lang, intro=intro, step1=first)
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.wg.open", lang), url=url)],
        [InlineKeyboardButton(i18n.t("housing.card.btn.back", lang), callback_data=back_callback)],
    ])
