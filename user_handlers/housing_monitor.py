"""Private housing monitoring menu backed by local housing receivers."""

import calendar
import html
import logging
import os
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Dict, Iterable, Optional
from zoneinfo import ZoneInfo

import pytz
import re
import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackContext, CallbackQueryHandler, CommandHandler, Filters
from telegram.error import BadRequest

import i18n
from user_handlers import housing_letter
from user_handlers import housing_tracker
from user_handlers import housing_mappe
from user_handlers import housing_max
from user_handlers import housing_payment
from user_handlers import housing_leave
from user_handlers import housing_wg_link
from user_handlers import housing_found, housing_pay_report, housing_pay_survey, housing_referral, housing_winback
from user_jobs import admin_digest, housing_packages, housing_pay_store, housing_tiers
from user_jobs import housing_resume_guard  # noqa: F401  (таблиця housing_filter_pause - при старті)
from user_jobs import housing_free_hints  # noqa: F401  (таблиця housing_free_hint_state - при старті)
from database import (
    DBSession,
    HousingFilterEvent,
    ImmoscoutListing,
    KarlmarxListing,
    KleinanzeigenListing,
    LocalsListing,
    ProPotsdamListing,
    RegiomaklerListing,
    SchobaListing,
    SemmelhaackListing,
    User,
    VonoviaListing,
    InberlinListing,
    OhnemaklerListing,
)
from sqlalchemy import func
from user_jobs import (
    coop_watchdog,
    coop_watchdog_store,
    housing_access_store,
    housing_area,
    housing_journey_store,
    housing_search_grouping,
    housing_search_store,
    housing_tier,
    immoscout_matching,
    immoscout_store,
    inberlin_matching,
    inberlin_store,
    ohnemakler_matching,
    ohnemakler_store,
    karlmarx_matching,
    karlmarx_store,
    kleinanzeigen_block,
    kleinanzeigen_matching,
    kleinanzeigen_store,
    locals_matching,
    locals_store,
    propotsdam_matching,
    propotsdam_parser,
    propotsdam_store,
    housing_stats_chart,
    housing_stats_store,
    regiomakler_matching,
    regiomakler_store,
    schoba_matching,
    schoba_store,
    semmelhaack_matching,
    semmelhaack_store,
    user_settings_store,
    vonovia_matching,
    vonovia_store,
)

logger = logging.getLogger(__name__)

ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
ALLOWED_USER_IDS = {
    int(value.strip())
    for value in os.getenv("HOUSING_ALLOWED_USER_IDS", "").split(",")
    if value.strip().lstrip("-").isdigit()
}
CHECK_WOHNUNG_BASE_URL = os.getenv(
    "CHECK_WOHNUNG_BASE_URL",
    "http://host.docker.internal:18765",
).rstrip("/")
TIMEOUT = int(os.getenv("HOUSING_MONITOR_TIMEOUT", "20") or 20)
# Перевірка доступу стоїть на шляху промальовування меню, тож чекати на приймач
# стільки ж, скільки на збереження фільтра, там не можна.
ALLOW_CHECK_TIMEOUT = int(os.getenv("HOUSING_ALLOW_CHECK_TIMEOUT", "3") or 3)
# З 27.09.2026 моніторинг відкритий усім: безкоштовно — із затримкою
# (housing_tier.FREE_DELAY), за підпискою — одразу. Тріалу більше немає.
# 0 повертає старий закритий режим «доступ лише за запитом».
OPEN_TO_ALL = os.getenv("HOUSING_OPEN_TO_ALL", "1") == "1"
BTN_ADMIN_ADD = "➕ Додати користувача"
BTN_ADMIN_ACCESS_ADD = "👤 Додати доступ користувачу"
BTN_ADMIN_ACCESS_LIST = "👥 Доступ до моніторингу"
BTN_ADMIN_BROADCAST = "📢 Розсилка новин"
BTN_CANCEL = "✖ Скасувати"
BTN_SELF_ADD = "➕ Додати фільтр"
BTN_SELF_MANAGE = "⚙️ Мої фільтри"
BTN_CURRENT_MATCHES = "🔍 Квартири, що підходять зараз"
BTN_COOPS = "🏘 Кооперативи (Gewoba/WBG)"
ACCESS_MONTH_OPTIONS = [1, 3, 6, 12]
EXPIRY_WARNING_DAYS = 3
# The 7-day trial was retired on 27.09.2026 (monitoring is free for everyone,
# see OPEN_TO_ALL); these only serve the trials still running at that point.
# When a trial or a paid period runs out the person drops to the free tier
# (`_downgrade_to_free`) - filters keep working, nothing is deleted.
TRIAL_DAYS = 7
TRIAL_WARNING_DAYS = 1
# How many people on the free tier (inactive access rows) the admin's access
# list spells out by name. Those rows are never deleted, so without a cap the
# list would outgrow one Telegram message.
ACCESS_LIST_PAUSED_SHOWN = 15
BERLIN_TZ = ZoneInfo("Europe/Berlin")
IMMOWELT_STALE_AFTER = timedelta(minutes=30)
# propotsdam/semmelhaack/schoba/regiomakler/locals/karlmarx all scan every 15
# minutes now (2026-08-21, was 30) — 20 minutes keeps the same ~1.5x margin
# so a normal successful check still reads green/yellow, not red.
PROPOTSDAM_STALE_AFTER = timedelta(minutes=20)
# Kleinanzeigen опитується раз на 30 хв, а не раз на 15, як решта джерел —
# з тим самим порогом свіжості він завжди показував би 🔴 одразу після успіху.
KLEINANZEIGEN_STALE_AFTER = timedelta(minutes=45)
# coop_watchdog.CHECK_INTERVAL_SECONDS is 30 minutes - same ~1.5x margin.
COOP_STALE_AFTER = timedelta(minutes=45)
PROPOT_DISTRICTS = [
    "Babelsberg",
    "Babelsberg Nord",
    "Babelsberg Süd",
    "Berliner Vorstadt",
    "Bornim",
    "Bornstedt",
    "Brandenburger Vorstadt",
    "Drewitz",
    "Eiche",
    "Fahrland",
    "Golm",
    "Groß Glienicke",
    "Innenstadt",
    "Jägervorstadt",
    "Kirchsteigfeld",
    "Nauener Vorstadt",
    "Potsdam West",
    "Schlaatz",
    "Stern",
    "Teltower Vorstadt",
    "Waldstadt 1",
    "Waldstadt 2",
]
# Райони пишемо так, як вони стоять в адресах Immowelt: збіг там пошуком
# підрядка, тож «Waldstadt 2» з переліку ProPotsdam не знайшов би жодної адреси.
IMMOWELT_DISTRICTS = [
    "Babelsberg",
    "Berliner Vorstadt",
    "Bornim",
    "Bornstedt",
    "Brandenburger Vorstadt",
    "Drewitz",
    "Eiche",
    "Fahrland",
    "Golm",
    "Groß Glienicke",
    "Innenstadt",
    "Jägervorstadt",
    "Kirchsteigfeld",
    "Nauener Vorstadt",
    "Potsdam West",
    "Schlaatz",
    "Stern",
    "Teltower Vorstadt",
    "Waldstadt I",
    "Waldstadt II",
]
# Тільки Waldstadt пишеться по-різному між джерелами — решта райони збігаються
# рядок-в-рядок. У ProPotsdam ще є «Babelsberg Nord»/«Süd» без відповідника в
# Immowelt; такі райони при клонуванні фільтра просто відкидаються.
IMMOWELT_TO_PROPOT_DISTRICT = {"Waldstadt I": "Waldstadt 1", "Waldstadt II": "Waldstadt 2"}
PROPOT_TO_IMMOWELT_DISTRICT = {value: key for key, value in IMMOWELT_TO_PROPOT_DISTRICT.items()}


def _translate_districts(districts, mapping: Dict[str, str], valid_targets) -> list:
    translated = [mapping.get(d, d) for d in districts]
    return [d for d in translated if d in valid_targets]


# Галочками людина каже, ЩО саме хоче задати, а потім майстер веде її по
# цьому самому списку й питає кожну умову окремим числом. Довгий майстер із
# шести запитань поспіль люди кидають на середині — але тут ніхто не бачить
# запитань про те, що сам не обрав, тож зайвих кроків просто немає.
def _numeric_prompt(question: str, example: str) -> str:
    """Formats a wizard numeric question in a consistent, hand-holding way —
    people were skimming past the terse one-liner ("Мінімальна кількість
    кімнат: Або «-», щоб пропустити.") and not noticing they could just type
    a number and hit send, or skip with a dash."""
    return (
        f"🔢 <b>{question}</b>\n\n"
        f"Напишіть <b>одну цифру</b> внизу в чаті й натисніть «Надіслати» "
        f"(наприклад, <code>{example}</code>).\n\n"
        "Не хочете обмежувати цей показник — просто надішліть «-»."
    )


IMMOWELT_CRITERIA_FIELDS = [
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Kaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.kaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Kaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.kaltmiete_max", "example": "1200"},
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
]
IMMOWELT_CRITERIA_KEYS = [spec["key"] for spec in IMMOWELT_CRITERIA_FIELDS]
IMMOWELT_CRITERIA_BY_KEY = {spec["key"]: spec for spec in IMMOWELT_CRITERIA_FIELDS}
# Що ще приймач враховує при збігу, хоч старий майстер Immowelt цього не питає:
# межа повної оренди (для оголошень із ціною Warmmiete) і тип житла.
IMMOWELT_EXTRA_MATCH_KEYS = ("min_price_warm_eur", "max_price_warm_eur", "property_types")


def _immowelt_match_criteria(filt: Dict[str, object]) -> Dict[str, object]:
    """Умови збереженого фільтра Immowelt у вигляді, який розуміє preview
    приймача, — щоб підрахунки «підійшло б N» збігались із тим, що реально
    надійде людині."""
    criteria = {"districts": list(filt.get("districts") or [])}
    for key in IMMOWELT_CRITERIA_KEYS:
        criteria[key] = filt.get(key)
    # Місце (етап 3): інакше «підійшло б N» рахувало б Потсдам для берлінського фільтра.
    if filt.get("area"):
        criteria["area"] = filt["area"]
    for key in IMMOWELT_EXTRA_MATCH_KEYS:
        if filt.get(key):
            criteria[key] = list(filt[key]) if key == "property_types" else filt[key]
    return criteria


ADMIN_PAGE_SIZE = 20
PROPOT_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_total_rent_eur", "label": "Оренда: мінімум (від)", "prompt": _numeric_prompt("Мінімальна загальна оренда (Gesamtmiete), €", "700"), "label_key": "housing.field.label.rent_min", "question_key": "housing.field.q.gesamtmiete_min", "example": "700"},
    {"key": "max_total_rent_eur", "label": "Оренда: максимум (до)", "prompt": _numeric_prompt("Максимальна загальна оренда (Gesamtmiete), €", "1400"), "label_key": "housing.field.label.rent_max", "question_key": "housing.field.q.gesamtmiete_max", "example": "1400"},
]
PROPOT_CRITERIA_KEYS = [spec["key"] for spec in PROPOT_CRITERIA_FIELDS]
PROPOT_CRITERIA_BY_KEY = {spec["key"]: spec for spec in PROPOT_CRITERIA_FIELDS}
# SEMMELHAACK не показує райони взагалі — фільтр тут лише кімнати/площа/ціна,
# і ціна там теж холодна оренда (Kaltmiete), як у Immowelt.
SEMM_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Kaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.kaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Kaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.kaltmiete_max", "example": "1200"},
]
SEMM_CRITERIA_KEYS = [spec["key"] for spec in SEMM_CRITERIA_FIELDS]
SEMM_CRITERIA_BY_KEY = {spec["key"]: spec for spec in SEMM_CRITERIA_FIELDS}
# SCHOBA теж не показує райони надійно — фільтр лише кімнати/площа/ціна.
# Nettokaltmiete — та сама холодна оренда, що й у Immowelt/SEMMELHAACK.
SCHOBA_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Nettokaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.nettokaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Nettokaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.nettokaltmiete_max", "example": "1200"},
]
SCHOBA_CRITERIA_KEYS = [spec["key"] for spec in SCHOBA_CRITERIA_FIELDS]
SCHOBA_CRITERIA_BY_KEY = {spec["key"]: spec for spec in SCHOBA_CRITERIA_FIELDS}
# ImmoTeam Potsdam і alpha Immobilien публікують одну спільну стрічку (плагін
# immomakler) — теж без надійного словника районів, теж Kaltmiete.
REGIOMAKLER_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Kaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.kaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Kaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.kaltmiete_max", "example": "1200"},
]
REGIOMAKLER_CRITERIA_KEYS = [spec["key"] for spec in REGIOMAKLER_CRITERIA_FIELDS]
REGIOMAKLER_CRITERIA_BY_KEY = {spec["key"]: spec for spec in REGIOMAKLER_CRITERIA_FIELDS}
# Kleinanzeigen — оголошення від приватних осіб і дрібних агентств упереміш,
# без надійної мітки Kalt/Warm на ціні, тож у спільне запитання Kaltmiete не
# приєднується — питає ціну окремо, як ProPotsdam.
KLEINANZEIGEN_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна ціна, €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.price_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна ціна, €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.price_max", "example": "1200"},
]
KLEINANZEIGEN_CRITERIA_KEYS = [spec["key"] for spec in KLEINANZEIGEN_CRITERIA_FIELDS]
KLEINANZEIGEN_CRITERIA_BY_KEY = {spec["key"]: spec for spec in KLEINANZEIGEN_CRITERIA_FIELDS}
# locals® теж без районів; ціна — Kaltmiete, як у Immowelt/SEMMELHAACK/SCHOBA/regiomakler.
LOCALS_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Kaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.kaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Kaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.kaltmiete_max", "example": "1200"},
]
LOCALS_CRITERIA_KEYS = [spec["key"] for spec in LOCALS_CRITERIA_FIELDS]
LOCALS_CRITERIA_BY_KEY = {spec["key"]: spec for spec in LOCALS_CRITERIA_FIELDS}
# Karl Marx теж без районів; ціна — Warmmiete (тепла оренда), не Kaltmiete,
# тож у спільне запитання Kaltmiete не приєднується — питає ціну окремо, як
# Kleinanzeigen/ProPotsdam.
KARLMARX_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна тепла оренда (Warmmiete), €", "700"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.warmmiete_min", "example": "700"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна тепла оренда (Warmmiete), €", "1400"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.warmmiete_max", "example": "1400"},
]
KARLMARX_CRITERIA_KEYS = [spec["key"] for spec in KARLMARX_CRITERIA_FIELDS]
KARLMARX_CRITERIA_BY_KEY = {spec["key"]: spec for spec in KARLMARX_CRITERIA_FIELDS}
# Vonovia теж без районів. Особливість — джерело знає обидві ціни: холодна
# стоїть у каталозі, повна на сторінці оголошення, тож редагування питає обидві
# межі, а не одну, як у сусідів вище.
VONOVIA_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
    {"key": "min_price_eur", "label": "Ціна: мінімум (від)", "prompt": _numeric_prompt("Мінімальна холодна оренда (Kaltmiete), €", "600"), "label_key": "housing.field.label.price_min", "question_key": "housing.field.q.kaltmiete_min", "example": "600"},
    {"key": "max_price_eur", "label": "Ціна: максимум (до)", "prompt": _numeric_prompt("Максимальна холодна оренда (Kaltmiete), €", "1200"), "label_key": "housing.field.label.price_max", "question_key": "housing.field.q.kaltmiete_max", "example": "1200"},
    {"key": "min_price_warm_eur", "label": "Повна оренда: мінімум (від)", "prompt": _numeric_prompt("Мінімальна повна оренда з комунальними (Warmmiete), €", "700"), "label_key": "housing.field.label.warm_min", "question_key": "housing.field.q.warmmiete_min", "example": "700"},
    {"key": "max_price_warm_eur", "label": "Повна оренда: максимум (до)", "prompt": _numeric_prompt("Максимальна повна оренда з комунальними (Warmmiete), €", "1400"), "label_key": "housing.field.label.warm_max", "question_key": "housing.field.q.warmmiete_max", "example": "1400"},
]
VONOVIA_CRITERIA_KEYS = [spec["key"] for spec in VONOVIA_CRITERIA_FIELDS]
VONOVIA_CRITERIA_BY_KEY = {spec["key"]: spec for spec in VONOVIA_CRITERIA_FIELDS}

# Портали, серед яких можна обирати одразу при створенні фільтра. Список коротко —
# додавати нове джерело буде такий самий однорядковий запис, а не окремий майстер.
AVAILABLE_SOURCES = [
    {"key": "immowelt", "icon": "🏠", "label": "Immowelt"},
    {"key": "immoscout", "icon": "🔵", "label": "ImmoScout24"},
    # Міські компанії Берліна — лише для пошуку з місцем у Берліні (етап 8).
    {"key": "inberlin", "icon": "🏛", "label": "inberlinwohnen"},
    # Приватні власники без комісії, Берлін і Бранденбург (етап 6).
    {"key": "ohnemakler", "icon": "🔑", "label": "ohne-makler.net"},
    {"key": "propotsdam", "icon": "🏢", "label": "ProPotsdam"},
    {"key": "semmelhaack", "icon": "🏘", "label": "SEMMELHAACK"},
    {"key": "schoba", "icon": "🏡", "label": "SCHOBA"},
    {"key": "regiomakler", "icon": "🤝", "label": "ImmoTeam/alpha"},
    {"key": "kleinanzeigen", "icon": "📋", "label": "Kleinanzeigen"},
    {"key": "locals", "icon": "🔑", "label": "locals®"},
    {"key": "karlmarx", "icon": "🧱", "label": "Karl Marx"},
    {"key": "vonovia", "icon": "🏬", "label": "Vonovia"},
]
AVAILABLE_SOURCE_KEYS = [spec["key"] for spec in AVAILABLE_SOURCES]
# Immowelt і ProPotsdam мають райони (Stadtteil); SEMMELHAACK — ні. Спільний крок
# вибору району в майстрі показуємо, лише якщо серед обраних джерел є хоч одне звідси.
DISTRICT_AWARE_SOURCES = {"immowelt", "propotsdam", "immoscout"}

# Район, кімнати й площу той самий фільтр питає лише раз — і Immowelt, і ProPotsdam
# розуміють ці умови однаково. Ціну натомість питає окремо для кожного обраного
# джерела: Immowelt рахує холодну оренду (Kaltmiete), ProPotsdam — повну (Gesamtmiete).
SHARED_CRITERIA_FIELDS = [
    {"key": "min_rooms", "label": "Кімнати: мінімум (від)", "prompt": _numeric_prompt("Мінімальна кількість кімнат", "2"), "label_key": "housing.field.label.rooms_min", "question_key": "housing.field.q.rooms_min", "example": "2"},
    {"key": "max_rooms", "label": "Кімнати: максимум (до)", "prompt": _numeric_prompt("Максимальна кількість кімнат", "4"), "label_key": "housing.field.label.rooms_max", "question_key": "housing.field.q.rooms_max", "example": "4"},
    {"key": "min_area_m2", "label": "Площа: мінімум (від)", "prompt": _numeric_prompt("Мінімальна площа, м²", "50"), "label_key": "housing.field.label.area_min", "question_key": "housing.field.q.area_min", "example": "50"},
    {"key": "max_area_m2", "label": "Площа: максимум (до)", "prompt": _numeric_prompt("Максимальна площа, м²", "90"), "label_key": "housing.field.label.area_max", "question_key": "housing.field.q.area_max", "example": "90"},
]
SHARED_CRITERIA_KEYS = [spec["key"] for spec in SHARED_CRITERIA_FIELDS]
SHARED_CRITERIA_BY_KEY = {spec["key"]: spec for spec in SHARED_CRITERIA_FIELDS}
PRICE_STEP_FIELDS = {
    "min_price_eur": IMMOWELT_CRITERIA_BY_KEY["min_price_eur"],
    "max_price_eur": IMMOWELT_CRITERIA_BY_KEY["max_price_eur"],
    # Друге питання про ціну — повна оренда з комуналкою. Портали називають
    # її по-різному (Warmmiete, Gesamtmiete, Bruttowarmmiete), але величина
    # одна, тож і питання одне на всіх, а не окреме під кожен портал.
    "min_price_warm_eur": {
        "key": "min_price_warm_eur", "label": "Повна оренда: мінімум (від)",
        "prompt": _numeric_prompt("Мінімальна повна оренда з комунальними (Warmmiete), €", "700"),
        "label_key": "housing.field.label.warm_min", "question_key": "housing.field.q.warmmiete_min", "example": "700",
    },
    "max_price_warm_eur": {
        "key": "max_price_warm_eur", "label": "Повна оренда: максимум (до)",
        "prompt": _numeric_prompt("Максимальна повна оренда з комунальними (Warmmiete), €", "1400"),
        "label_key": "housing.field.label.warm_max", "question_key": "housing.field.q.warmmiete_max", "example": "1400",
    },
}
PRICE_STEP_PROMPTS = {key: spec["prompt"] for key, spec in PRICE_STEP_FIELDS.items()}

# Опційний екран-чекліст перед «Кімнати/площа/ціна»: користувач може зняти
# позначку з тих меж, які його не цікавлять, і майстер просто не питатиме
# про них — відсутній ключ у стані означає «без обмеження», як і завжди.
# Лише для майстра СТВОРЕННЯ фільтра (mode="multi"); окремі майстри
# редагування одного джерела цей екран не показують.
CRITERIA_PICKER_OPTIONS = [
    {"key": "min_rooms", "label_key": "housing.field.label.rooms_min"},
    {"key": "max_rooms", "label_key": "housing.field.label.rooms_max"},
    {"key": "min_area_m2", "label_key": "housing.field.label.area_min"},
    {"key": "max_area_m2", "label_key": "housing.field.label.area_max"},
    # Нижньої межі ціни тут нема: вона лише відсікала дешеві квартири, яких
    # ніхто не просив прибирати («від 400 €», «від 600 € тепла»), і плутала
    # людей. Старі фільтри з нею пропонуємо послабити в housing_relax.
    {"key": "max_price", "label_key": "housing.field.label.price_max"},
]
CRITERIA_PICKER_KEYS = [opt["key"] for opt in CRITERIA_PICKER_OPTIONS]
# Типовий вибір на екрані: людей найчастіше цікавить "від скількох кімнат",
# "від якої площі" і "до якої ціни" — решта межі рідше важливі й лише
# звужують пошук, тож стартують знятими, а не позначеними.
CRITERIA_PICKER_DEFAULT_SELECTED = {"min_rooms", "min_area_m2", "max_price"}
# Ціну майстер питає під різними ключами стану залежно від джерела
# (Kaltmiete/Gesamtmiete/Warmmiete/Kleinanzeigen) — чекбокс "Ціна" в пікері
# один на всіх, тож звіряємо кожен реальний крок ціни з цими двома групами.
MIN_PRICE_STEP_KEYS = {"min_price_eur", "min_price_warm_eur"}
MAX_PRICE_STEP_KEYS = {"max_price_eur", "max_price_warm_eur"}


def _dialog_lang(state: dict) -> str:
    """Мова того, хто веде діалог майстра, а не того, кому належатиме фільтр.

    Збігаються вони майже завжди — крім адмінського додавання фільтра іншій
    людині, де підсумкові повідомлення йдуть у чат адміна, а не власника.
    Якщо крок дійшов сюди в обхід `handle_private_text` (наприклад, одразу з
    кнопки), лишається давня поведінка — мова власника.
    """
    lang = state.get("dialog_lang")
    if lang in i18n.SUPPORTED_LANGS:
        return lang
    return i18n.get_lang(int(state["user_id"]))


def _price_step_picker_key(step_key: str) -> Optional[str]:
    if step_key in MIN_PRICE_STEP_KEYS:
        return "min_price"
    if step_key in MAX_PRICE_STEP_KEYS:
        return "max_price"
    return None


def _selected_criteria(state: dict) -> set:
    """`criteria_selected` absent (picker never visited yet) means the default
    preset (CRITERIA_PICKER_DEFAULT_SELECTED) — but once present, an EMPTY
    list is a deliberate "user unchecked every box", not the same thing.
    `[] or ...` would wrongly collapse those two cases (empty list is
    falsy), so check for None instead."""
    raw = state.get("criteria_selected")
    return set(raw) if raw is not None else set(CRITERIA_PICKER_DEFAULT_SELECTED)


def _visible_multi_keys(state: dict) -> list:
    """Впорядкований список реальних кроків майстра mode="multi" після
    врахування пікера: спільні поля (кімнати/площа), потім ціна — лише ті,
    що лишились позначені в state["criteria_selected"]."""
    selected = _selected_criteria(state)
    keys = [key for key in SHARED_CRITERIA_KEYS if key in selected]
    for step in _price_steps_for(state.get("sources_selected") or []):
        if _price_step_picker_key(step) in selected:
            keys.append(step)
    return keys


def _next_multi_key(state: dict, current_key: str) -> Optional[str]:
    keys = _visible_multi_keys(state)
    if current_key == "criteria_picker":
        return keys[0] if keys else None
    if current_key not in keys:
        return None
    idx = keys.index(current_key)
    return keys[idx + 1] if idx + 1 < len(keys) else None


def _prev_multi_key(state: dict, current_key: str) -> Optional[str]:
    keys = _visible_multi_keys(state)
    if current_key not in keys:
        return None
    idx = keys.index(current_key)
    return keys[idx - 1] if idx > 0 else None


def _multi_key_fields(state: dict, step_key: str) -> list:
    """Fields shown in the recap above a question. For a price step this
    includes every price step visible in this session (not just the current
    one), so answers to earlier price questions keep showing as you move
    through several price groups (e.g. Kaltmiete then Kleinanzeigen)."""
    if step_key in PRICE_STEP_FIELDS:
        price_keys = [key for key in _visible_multi_keys(state) if key in PRICE_STEP_FIELDS]
        return SHARED_CRITERIA_FIELDS + [PRICE_STEP_FIELDS[key] for key in price_keys]
    return SHARED_CRITERIA_FIELDS


def _criteria_picker_text(state: dict, lang: str = "uk") -> str:
    selected = _selected_criteria(state)
    lines = []
    for opt in CRITERIA_PICKER_OPTIONS:
        mark = "✅" if opt["key"] in selected else "☐"
        lines.append(f"{mark} {i18n.t(opt['label_key'], lang)}")
    text = i18n.t("housing.criteria_picker.text", lang, body="\n".join(lines))
    persons = state.get("jobcenter_household")
    if persons:
        area, price, warm = jobcenter_limits(persons)
        text = i18n.t(
            "housing.jobcenter.applied", lang, n=persons, area=area,
            price=_format_eur(price), warm=_format_eur(warm),
        ) + "\n\n" + text
    return text


def _criteria_picker_keyboard(state: dict, lang: str = "uk") -> InlineKeyboardMarkup:
    selected = _selected_criteria(state)
    rows = []
    for opt in CRITERIA_PICKER_OPTIONS:
        mark = "✅" if opt["key"] in selected else "☐"
        rows.append([InlineKeyboardButton(f"{mark} {i18n.t(opt['label_key'], lang)}", callback_data=f"housing:crit_toggle:{opt['key']}")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.done", lang), callback_data="housing:crit_done")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:multi_cancel")])
    return InlineKeyboardMarkup(rows)


# Одна кнопка на всі майстри: куди саме веде «Назад» вирішує сам обробник,
# дивлячись на `mode`/`step` у стані — окремий callback на кожен крок був би
# зайвим, бо крок завжди один: попереднє поле того самого списку.
BACK_CALLBACK = "housing:field_back"

# Jobcenter "Angemessenheitsgrenzen der Bruttokaltmieten" (Потсдам), чинні з
# 01.07.2026 (до того були 550/550/640/720/829 € — старі цифри досі стоять у
# фільтрах людей, що заводили їх раніше). Bruttokaltmiete = Nettokaltmiete +
# холодні Betriebskosten, опалення НЕ входить. {осіб: (м², €)}; за кожну
# наступну особу понад п'ять — ще JOBCENTER_EXTRA_PERSON.
#
# Це ВЕРХНІ межі: Jobcenter платить до них. Тому кнопки з цими числами стоять
# лише на питаннях про максимум. Раніше вони були й на мінімумі, і люди, що
# мають ліміт «до 65 м²», тиснули 65 уже на питанні «від скількох м²» — і
# отримували фільтр, який відсікав саме доступні їм квартири (вересень 2026:
# «від 65 м² і до 640 €», «рівно 80 м²», «рівно 720 €»).
JOBCENTER_LIMITS = {
    1: (50, 562.10),
    2: (65, 680.90),
    3: (80, 810.70),
    4: (90, 943.80),
    5: (100, 1080.20),
}
JOBCENTER_EXTRA_PERSON = (10, 130.90)
JOBCENTER_AREA_PRESETS_M2 = tuple(area for area, _price in JOBCENTER_LIMITS.values())
JOBCENTER_PRICE_PRESETS_EUR = tuple(price for _area, price in JOBCENTER_LIMITS.values())
# Кімнати — не з таблиці Jobcenter, просто найпоширеніші варіанти, щоб не
# набирати вручну кожен раз.
ROOM_PRESETS = (1, 2, 3, 4)
ROOM_PRESET_FIELD_KEYS = {"min_rooms", "max_rooms"}
AREA_PRESET_FIELD_KEYS = {"min_area_m2", "max_area_m2"}
# Ціна: та сама Jobcenter-таблиця пропонується під усіма варіантами оренди,
# що їх питає майстер — але підпис під кнопками (_jobcenter_preset_note)
# розрізняє їх, бо Kaltmiete/Warmmiete/довільна ціна Kleinanzeigen
# співвідносяться з Bruttokaltmiete по-різному.
KALTMIETE_PRICE_PRESET_KEYS = {"min_price_eur", "max_price_eur"}
WARMMIETE_PRICE_PRESET_KEYS = {"min_price_warm_eur", "max_price_warm_eur"}
PRICE_PRESET_FIELD_KEYS = KALTMIETE_PRICE_PRESET_KEYS | WARMMIETE_PRICE_PRESET_KEYS
# Лише на цих полях — числа Jobcenter; на мінімумах площі й ціни лишається
# тільки «Пропустити».
JOBCENTER_PRESET_FIELD_KEYS = {"max_area_m2", "max_price_eur", "max_price_warm_eur"}
PRESET_CALLBACK_PREFIX = "housing:preset:"
SKIP_PRESET_VALUE = "-"


def _preset_values_for(field_key: Optional[str]):
    """Числа-кнопки під питанням; порожній кортеж — лише «Пропустити»,
    None — поле без кнопок узагалі."""
    if field_key in ROOM_PRESET_FIELD_KEYS:
        return ROOM_PRESETS
    if field_key not in AREA_PRESET_FIELD_KEYS | PRICE_PRESET_FIELD_KEYS:
        return None
    if field_key not in JOBCENTER_PRESET_FIELD_KEYS:
        return ()
    if field_key in AREA_PRESET_FIELD_KEYS:
        return JOBCENTER_AREA_PRESETS_M2
    return JOBCENTER_PRICE_PRESETS_EUR


def _preset_label(value, unit: str) -> str:
    """562.1 -> «562,10 €», як у таблиці Jobcenter; цілі — без копійок."""
    if isinstance(value, float) and not value.is_integer():
        number = f"{value:.2f}".replace(".", ",")
    else:
        number = f"{value:g}"
    return f"{number} {unit}".strip()


def _preset_unit_for(field_key: Optional[str]) -> str:
    if field_key in AREA_PRESET_FIELD_KEYS:
        return "м²"
    if field_key in PRICE_PRESET_FIELD_KEYS:
        return "€"
    return ""


def _field_keyboard(lang: str = "uk", field_key: Optional[str] = None) -> InlineKeyboardMarkup:
    # Просто «⬅ Назад» губилося серед тексту питання — люди не помічали, що
    # можна виправити попередню відповідь, і кидали майстер на середині.
    rows = []
    values = _preset_values_for(field_key)
    if values is not None:
        unit = _preset_unit_for(field_key)
        buttons = [
            InlineKeyboardButton(_preset_label(value, unit), callback_data=f"{PRESET_CALLBACK_PREFIX}{field_key}:{value}")
            for value in values
        ]
        rows.extend(buttons[i:i + 3] for i in range(0, len(buttons), 3))
        # Кнопка-пропуск шле те саме "-", що людина могла б набрати вручну —
        # той самий шлях через _PresetTextMessage, жодної окремої логіки.
        rows.append([InlineKeyboardButton(
            i18n.t("housing.btn.skip_field", lang), callback_data=f"{PRESET_CALLBACK_PREFIX}{field_key}:{SKIP_PRESET_VALUE}",
        )])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.field_back", lang), callback_data=BACK_CALLBACK)])
    return InlineKeyboardMarkup(rows)


def _reply_field_prompt(message, text: str, lang: str = "uk", field_key: Optional[str] = None) -> None:
    """All wizard field prompts go through here — otherwise the bold/code
    formatting in `_numeric_prompt` shows up as literal `<b>` tags instead of
    rendering, since `reply_text` defaults to no parse mode."""
    message.reply_text(text, parse_mode="HTML", reply_markup=_field_keyboard(lang, field_key))


def _edit_field_prompt(query, text: str, lang: str = "uk", field_key: Optional[str] = None) -> None:
    query.edit_message_text(text, parse_mode="HTML", reply_markup=_field_keyboard(lang, field_key))


def _format_answer(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


def _fields_recap(state: dict, fields: list, exclude_key: Optional[str] = None) -> str:
    """Показує вже введені відповіді над наступним запитанням.

    Люди намагалися виправити помилку, редагуючи своє старе повідомлення в
    Telegram — бот такі редагування не бачить, тож правка тихо нікуди не
    діла. Коли перед очима видно «Мінімум кімнат: 3», людина хоча б розуміє,
    що саме вже зафіксовано, і може виправити це кнопкою «Назад» замість
    марної спроби відредагувати старий текст.
    """
    lines = []
    for spec in fields:
        key = spec["key"]
        if key == exclude_key or key not in state:
            continue
        lines.append(f"✅ {spec.get('label', key)}: {_format_answer(state[key])}")
    return "\n".join(lines)


def _localized_field(spec: dict, lang: str = "uk") -> dict:
    """spec["label"]/["prompt"] are frozen Ukrainian at import time (see
    _numeric_prompt) - kept as-is for uk so every existing call site that
    still reads them directly needs no changes. For ru/de, resolves the
    translated variant per-request from label_key/question_key."""
    if lang == "uk" or "question_key" not in spec:
        return spec
    question = i18n.t(spec["question_key"], lang)
    return {
        **spec,
        "label": i18n.t(spec["label_key"], lang),
        "prompt": i18n.t("housing.field.numeric_prompt", lang, question=question, example=spec["example"]),
    }


def _jobcenter_preset_note(next_key: str, lang: str = "uk") -> str:
    if next_key not in JOBCENTER_PRESET_FIELD_KEYS:
        return ""
    if next_key in AREA_PRESET_FIELD_KEYS:
        return i18n.t("housing.jobcenter_note.area", lang)
    if next_key in KALTMIETE_PRICE_PRESET_KEYS:
        return i18n.t("housing.jobcenter_note.kaltmiete", lang)
    if next_key in WARMMIETE_PRICE_PRESET_KEYS:
        return i18n.t("housing.jobcenter_note.warmmiete", lang)
    return ""


def _field_prompt(state: dict, fields: list, next_key: str, lang: str = "uk") -> str:
    resolved = [_localized_field(spec, lang) for spec in fields]
    recap = _fields_recap(state, resolved, exclude_key=next_key)
    prompt = next(spec["prompt"] for spec in resolved if spec["key"] == next_key) + _jobcenter_preset_note(next_key, lang)
    return f"{recap}\n\n{prompt}" if recap else prompt


def _show_cancelled(query, lang: str = "uk") -> None:
    query.answer()
    query.edit_message_text(
        i18n.t("housing.cancel.msg", lang),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")]]
        ),
    )


def _invalid_number_text(spec: dict, lang: str = "uk") -> str:
    return i18n.t("housing.validation.invalid_number", lang, prompt=_localized_field(spec, lang)["prompt"])


def _min_over_max_text(spec: dict, lang: str = "uk") -> str:
    return i18n.t("housing.validation.min_over_max", lang, prompt=_localized_field(spec, lang)["prompt"])


# ProPotsdam теж сюди: його список друкує лише Gesamtmiete, але холодна
# оренда стоїть усередині картки оголошення, і колектор її забирає.
KALTMIETE_SOURCES = {"immowelt", "semmelhaack", "schoba", "regiomakler", "locals",
                     "kleinanzeigen", "propotsdam", "vonovia", "immoscout", "inberlin", "ohnemakler"}
# Повну оренду (з комуналкою) сьогодні публікують ці джерела: ProPotsdam —
# як Gesamtmiete, Karl Marx — як Warmmiete, SEMMELHAACK, ImmoTeam/alpha і
# Vonovia — поруч із холодною (у Vonovia — на сторінці оголошення).
# ImmoScout24 — Warmmiete з картки оголошення.
WARMMIETE_SOURCES = {"propotsdam", "karlmarx", "semmelhaack", "regiomakler", "vonovia", "immoscout", "inberlin"}


def _price_steps_for(sources_selected) -> list:
    """Дві межі ціни: холодна оренда і повна з комуналкою.

    Раніше питань про ціну було до чотирьох — окреме під Kaltmiete, під
    Gesamtmiete ProPotsdam, під ціну Kleinanzeigen і під Warmmiete Karl Marx,
    бо кожен портал називає свою величину. Насправді величин дві, і кожен
    портал вміє щонайменше одну з них, тож питаємо їх, а не портали.
    Питання показується лише тоді, коли хоч одне з обраних джерел справді
    публікує цю величину — інакше воно нічого б не фільтрувало.
    """
    steps = []
    if any(source in KALTMIETE_SOURCES for source in sources_selected):
        steps += ["min_price_eur", "max_price_eur"]
    if any(source in WARMMIETE_SOURCES for source in sources_selected):
        steps += ["min_price_warm_eur", "max_price_warm_eur"]
    return steps


def _canonical_districts(sources_selected) -> list:
    """Список районів для спільного кроку вибору: словник Immowelt, якщо він
    серед обраних джерел (є переклад в ProPotsdam), інакше — власний ProPotsdam."""
    return IMMOWELT_DISTRICTS if "immowelt" in (sources_selected or []) else PROPOT_DISTRICTS


def _request(method: str, path: str, timeout: Optional[int] = None, **kwargs) -> Dict[str, object]:
    url = f"{CHECK_WOHNUNG_BASE_URL}{path}"
    response = requests.request(method, url, timeout=timeout or TIMEOUT, **kwargs)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise RuntimeError(str(payload.get("error") if isinstance(payload, dict) else payload))
    return payload


def _tasks() -> list:
    """Завдання для браузера, а не список фільтрів користувачів.

    Приймач обходить Immowelt одним широким проходом на всіх, тому віддає тут
    одне зведене завдання без `filter_id`, `user_id` і `last_checked_at`.
    Для всього, що показуємо людині, треба `_all_immowelt_filters()`.
    """
    try:
        payload = _request("GET", "/api/housing/tasks")
    except Exception:
        logger.exception("Could not load housing tasks")
        return []
    tasks = payload.get("tasks")
    return tasks if isinstance(tasks, list) else []


def _all_immowelt_filters(timeout: Optional[int] = None) -> list:
    try:
        payload = _request("GET", "/api/housing/filters", timeout=timeout)
    except Exception:
        logger.exception("Could not load all housing filters")
        return []
    filters = payload.get("filters")
    return filters if isinstance(filters, list) else []


def _receiver_status() -> Dict[str, object]:
    try:
        return _request("GET", "/api/status")
    except Exception:
        logger.exception("Could not load receiver status")
        return {}


def _filter_id(item: Dict[str, object]) -> Optional[int]:
    try:
        return int(item.get("filter_id"))
    except (TypeError, ValueError):
        return None


def _preview_criteria(criteria: Dict[str, object]) -> Dict[str, object]:
    """Питає приймач, що підійшло б фільтру просто зараз.

    Перший обхід лише запамʼятовує базову лінію й нікому нічого не шле, тож без
    цього нова людина годинами не знає, чи взагалі працює її фільтр.
    """
    try:
        return _request("POST", "/api/housing/preview", json=criteria)
    except Exception:
        logger.exception("Could not preview housing filter")
        return {}


_INVALID_NUMBER = object()


def _parse_single_number(text: str):
    """Розбирає одне число або «-» (без обмежень).

    Повертає число, `None` для порожнього/«-», або сентинел `_INVALID_NUMBER`,
    якщо текст не розпізнано — саме `None` тут не годиться як ознака помилки,
    бо `None` це водночас і легальне значення «немає обмеження».
    """
    raw = (text or "").strip()
    if not raw or raw in {"-", "—", "–"}:
        return None
    value = propotsdam_store.parse_optional_number(raw)
    return value if value is not None else _INVALID_NUMBER


def _sibling_field(key: str) -> Optional[str]:
    """Друга половина пари: max_rooms <-> min_rooms і так далі."""
    if key.startswith("min_"):
        return "max_" + key[4:]
    if key.startswith("max_"):
        return "min_" + key[4:]
    return None


def _violates_sibling_bound(state: Dict[str, object], key: str, value) -> bool:
    if value is None:
        return False
    sibling = _sibling_field(key)
    sibling_value = state.get(sibling) if sibling else None
    if sibling_value is None:
        return False
    lo, hi = (value, sibling_value) if key.startswith("min_") else (sibling_value, value)
    # «2–2 кімнати» — нормальний запит, а от «рівно 80 м²» чи «рівно 720 €»
    # не знайде майже нічого: так фільтр майже завжди виходить випадково,
    # коли те саме число тиснуть і на мінімумі, і на максимумі.
    if lo == hi and not key.endswith("_rooms"):
        return True
    return lo > hi


def _criteria_from_state(state: Dict[str, object]) -> Dict[str, object]:
    criteria = {"districts": list(state.get("districts_selected") or [])}
    for key in IMMOWELT_CRITERIA_KEYS:
        criteria[key] = state.get(key)
    return criteria


def _describe_range(min_val, max_val, *, unit: str, is_int: bool = False, lang: str = "uk") -> Optional[str]:
    if min_val is None and max_val is None:
        return None
    fmt = (lambda v: str(int(round(v)))) if is_int else (lambda v: f"{v:g}")
    if min_val is not None and max_val is not None:
        return f"{fmt(min_val)}–{fmt(max_val)}{unit}"
    if min_val is not None:
        return i18n.t("housing.describe.from", lang, value=f"{fmt(min_val)}{unit}")
    return i18n.t("housing.describe.to", lang, value=f"{fmt(max_val)}{unit}")


def _describe_criteria(criteria: Dict[str, object], lang: str = "uk") -> str:
    districts = criteria.get("districts") or []
    parts = [
        ", ".join(str(item) for item in districts) if districts
        else i18n.t("housing.describe.all_districts", lang)
    ]
    place = criteria.get("area")
    if isinstance(place, dict) and not housing_area.is_default(place):
        # Не Потсдам (чи Потсдам з радіусом): районів там немає, є місце.
        parts = ["📍 " + housing_area.label(place, lang)]
    # Дві ціни поруч — холодна й повна. Позначаємо обидві навіть коли задано
    # лише одну: уся ця плутанина й почалась із того, що «800 €» у різних
    # порталах означало різні величини, а в описі фільтра було не видно, яку.
    price = _describe_range(
        criteria.get("min_price_eur"), criteria.get("max_price_eur"),
        unit=i18n.t("housing.unit.eur", lang), is_int=True, lang=lang,
    )
    if price:
        parts.append(f'{price} {i18n.t("housing.describe.price_cold", lang)}')
    price_warm = _describe_range(
        criteria.get("min_price_warm_eur"), criteria.get("max_price_warm_eur"),
        unit=i18n.t("housing.unit.eur", lang), is_int=True, lang=lang,
    )
    if price_warm:
        parts.append(f'{price_warm} {i18n.t("housing.describe.price_warm", lang)}')
    rooms = _describe_range(
        criteria.get("min_rooms"), criteria.get("max_rooms"), unit=i18n.t("housing.unit.rooms", lang), lang=lang,
    )
    if rooms:
        parts.append(rooms)
    area = _describe_range(
        criteria.get("min_area_m2"), criteria.get("max_area_m2"), unit=i18n.t("housing.unit.m2", lang), lang=lang,
    )
    if area:
        parts.append(area)
    return html.escape(" · ".join(parts))


# Опис умов перелічує лише ті межі, які задані — відсутніх він просто не
# згадує. Через це «шукаю від 3 кімнат» і «шукаю будь-що» виглядають у боті
# майже однаково, і людина дізнається про різницю аж коли їй прилетить
# однокімнатна. Ці ключі проговорюють відсутні межі вголос там, де фільтр
# щойно створено або відкритий на керування.
_UNBOUNDED_FIELDS = (
    (("min_rooms",), "housing.unbounded.rooms"),
    (("min_area_m2",), "housing.unbounded.area"),
    # Ціну кожне джерело зберігає під своєю назвою (холодна/повна/Gesamtmiete) —
    # межа вважається відсутньою, лише якщо порожні всі варіанти одразу.
    (("max_price_eur", "max_price_warm_eur", "max_total_rent_eur"), "housing.unbounded.price"),
)


def _unbounded_fields(criteria: Dict[str, object], lang: str = "uk") -> list:
    return [
        i18n.t(key, lang) for fields, key in _UNBOUNDED_FIELDS
        if all(criteria.get(field) in (None, "") for field in fields)
    ]


def _unbounded_note(criteria: Dict[str, object], lang: str = "uk") -> str:
    missing = _unbounded_fields(criteria, lang)
    if not missing:
        return ""
    if not _has_room_bound(criteria):
        return i18n.t("housing.unbounded.note", lang, fields=", ".join(missing))
    # Кімнати обмежені — однокімнатних не буде, тож лякати ними не можна:
    # кажемо лише, що саме не відсіюється (площа й/або ціна).
    any_values = [
        i18n.t(key.replace("housing.unbounded.", "housing.unbounded.any."), lang)
        for fields, key in _UNBOUNDED_FIELDS
        if fields != ("min_rooms",) and all(criteria.get(field) in (None, "") for field in fields)
    ]
    return i18n.t(
        "housing.unbounded.note_any", lang,
        fields=", ".join(missing), any=i18n.t("housing.unbounded.any.joiner", lang).join(any_values),
    )


def _summary_suffix(criteria: Dict[str, object], lang: str = "uk") -> str:
    """Готовий хвіст до підсумкового повідомлення майстра: порожній рядок,
    якщо всі межі на місці."""
    note = _unbounded_note(criteria, lang)
    return f"\n\n{note}" if note else ""


def _has_room_bound(item: Dict[str, object]) -> bool:
    return item.get("min_rooms") not in (None, "")


# Позначка на кнопці фільтра без нижньої межі кімнат. Сам опис умов про
# відсутню межу мовчить (нема чого показувати), а в кнопку 40 символів і так
# ледве влазять — тож попередження несе саме значок, а розшифровку до нього
# додає легенда над списком (див. show_self_manage).
UNBOUNDED_MARK = "⚠️"


def _auto_title(source: str, criteria: Dict[str, object]) -> str:
    """Назва фільтра тепер сама — умови й так видно всюди в списку, тож окреме
    питання «як назвати фільтр» було зайвим кроком майстра."""
    summary = html.unescape(_describe_criteria(criteria))
    label = SOURCE_LABEL.get(source, source)
    return (f"{label}: {summary}" if summary else label)[:120]


def _sync_propot_filters() -> None:
    try:
        _request("POST", "/api/propotsdam/filters", json={"filters": propotsdam_store.list_filters()})
    except Exception:
        logger.exception("Could not sync ProPotsdam filters to shared browser receiver")


# Джерела з власним сховищем у цьому боті — Immowelt керується окремим
# check-Wohnung приймачем без API для «нещодавніх» вибірок, тож пропозиція
# «показати за годину/добу» після створення фільтра охоплює лише ці вісім.
_LOCAL_SOURCE_MODULES = {
    "propotsdam": (propotsdam_store, propotsdam_matching),
    "semmelhaack": (semmelhaack_store, semmelhaack_matching),
    "schoba": (schoba_store, schoba_matching),
    "regiomakler": (regiomakler_store, regiomakler_matching),
    "kleinanzeigen": (kleinanzeigen_store, kleinanzeigen_matching),
    "locals": (locals_store, locals_matching),
    "karlmarx": (karlmarx_store, karlmarx_matching),
    "vonovia": (vonovia_store, vonovia_matching),
    "immoscout": (immoscout_store, immoscout_matching),
    "inberlin": (inberlin_store, inberlin_matching),
    "ohnemakler": (ohnemakler_store, ohnemakler_matching),
}
RECENT_WINDOWS = [("housing.recent.last_hour", 1), ("housing.recent.last_day", 24)]


def _recent_offer_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            i18n.t("housing.recent.show_btn", lang, label=i18n.t(label_key, lang)),
            callback_data=f"housing:recent:{hours}",
        )]
        for label_key, hours in RECENT_WINDOWS
    ]
    rows.append([InlineKeyboardButton(i18n.t("housing.recent.skip_btn", lang), callback_data="housing:recent_skip")])
    return InlineKeyboardMarkup(rows)


def _offer_recent_matches(context: CallbackContext, created) -> None:
    """Stashes just-created (source, filter_id) pairs for the two follow-up
    buttons ('за годину'/'за добу') to search, instead of embedding them in
    callback_data — Telegram's 64-byte limit makes that unsafe once more than
    a couple of sources are created together in the multi-source wizard."""
    context.user_data["recent_offer_filters"] = list(created)


def _maybe_send_first_filter_congrats(context: CallbackContext, user_id: Optional[int]) -> None:
    """One-time encouragement the first time someone creates a filter.

    Tracked in bot_data rather than by asking "how many filters does this
    person already have" (user_filters(), which goes through
    _all_immowelt_filters()/_request()) - that extra call on every single
    creation would collide with the exact call-count assertions the
    filter-creation tests already make on those same mocks. bot_data
    resets on a container restart, so in theory someone could see this
    message again if they add a new filter shortly after one - a harmless
    repeat for an encouraging one-liner, not worth that collision.
    """
    if not user_id:
        return
    bot_data = getattr(context, "bot_data", None)
    if bot_data is None:
        return
    uid = int(user_id)
    seen = bot_data.setdefault("housing_first_filter_congratulated", set())
    if uid in seen:
        return
    seen.add(uid)
    bot = getattr(context, "bot", None)
    if bot is None:
        return
    try:
        bot.send_message(chat_id=uid, text=i18n.t("housing.first_filter_congrats", i18n.get_lang(uid)))
    except Exception:
        logger.exception("Could not send the first-filter congrats message to user %s", user_id)


_LISTING_MODELS = {
    "propotsdam": ProPotsdamListing,
    "semmelhaack": SemmelhaackListing,
    "schoba": SchobaListing,
    "regiomakler": RegiomaklerListing,
    "kleinanzeigen": KleinanzeigenListing,
    "locals": LocalsListing,
    "karlmarx": KarlmarxListing,
    "vonovia": VonoviaListing,
    "immoscout": ImmoscoutListing,
    "inberlin": InberlinListing,
    "ohnemakler": OhnemaklerListing,
}
# How far back "this filter would have caught N flats" looks, and at how
# many hits a filter counts as too narrow to be worth waiting on.
FILTER_REPORT_DAYS = 30
THIN_FILTER_MAX_HITS = 2


def _local_hits_since(source: str, filter_id, cutoff: datetime) -> Optional[int]:
    """Flats first seen since `cutoff` that this saved filter matches -
    including ones already taken down, since the point is how often such a
    flat turns up at all, not what is on the market this minute."""
    modules = _LOCAL_SOURCE_MODULES.get(source)
    model = _LISTING_MODELS.get(source)
    if not modules or model is None or filter_id is None:
        return None
    store, matching = modules
    filt = next((f for f in store.list_filters() if int(f["filter_id"]) == int(filter_id)), None)
    if filt is None:
        return None
    session = DBSession()
    try:
        rows = session.query(model).filter(model.first_seen_at >= cutoff).all()
        listings = [store.listing_to_dict(row) for row in rows]
    finally:
        session.close()
    return sum(1 for listing in listings if matching.matches_filter(listing, filt))


def _immowelt_hits_since(criteria: Dict[str, object], days: int) -> Optional[int]:
    payload = _immowelt_match_criteria(criteria)
    preview = _preview_criteria({**payload, "since_days": days})
    count = preview.get("match_count") if isinstance(preview, dict) else None
    return int(count) if isinstance(count, (int, float)) else None


def _filter_hits(saved: list, days: int = FILTER_REPORT_DAYS) -> Dict[str, int]:
    """{source: flats this filter would have caught over the last `days`}
    for each saved (source, filter_id, criteria); sources that couldn't be
    counted are left out rather than shown as zero."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    hits = {}
    for source, filter_id, criteria in saved:
        try:
            if source == "immowelt":
                count = _immowelt_hits_since(criteria or {}, days)
            else:
                count = _local_hits_since(source, filter_id, cutoff)
        except Exception:
            logger.exception("Could not count %s hits for filter %s", source, filter_id)
            count = None
        if count is not None:
            hits[source] = count
    return hits


def _after_filter_saved(context: CallbackContext, user_id, saved: list, edited: bool = False,
                        search_id: Optional[int] = None) -> None:
    """Called by every wizard once a filter is stored (or edited).

    `search_id` - the whole filter from the multi-source wizard: the person
    then also gets "loosen it a little and you'd get N more" (housing_relax),
    after editing too.

    Counting runs on the job queue rather than here: it reads every listing
    of the last month per source and asks the Immowelt receiver over HTTP,
    and the person shouldn't wait on that before seeing their summary.
    """
    if not user_id or not saved:
        return
    if not edited:
        try:
            housing_journey_store.mark_first_filter(int(user_id))
        except Exception:
            logger.exception("Could not record the first filter of %s", user_id)
    job_queue = getattr(context, "job_queue", None)
    if job_queue is None:
        return
    try:
        job_queue.run_once(
            _filter_report_job, 0,
            context={"user_id": int(user_id), "saved": list(saved), "edited": bool(edited), "search_id": search_id},
        )
    except Exception:
        logger.exception("Could not schedule the filter report for %s", user_id)


def _filter_report_job(context: CallbackContext) -> None:
    data = context.job.context or {}
    user_id = int(data["user_id"])
    saved = data.get("saved") or []
    edited = bool(data.get("edited"))
    hits = _filter_hits(saved)
    total = sum(hits.values())
    thin = bool(hits) and total <= THIN_FILTER_MAX_HITS
    bot = context.bot
    search_id = data.get("search_id")
    # Завузький фільтр - підказка розширити йде самій людині, і після правки теж.
    if hits and (not edited or search_id or thin):
        lang = i18n.get_lang(user_id)
        relax_report = None
        if search_id:
            from user_handlers import housing_relax
            try:
                relax_report = housing_relax.report_for_search(user_id, int(search_id))
            except Exception:
                logger.exception("Could not count relaxations for search %s", search_id)
        shown_total = relax_report[1] if relax_report and relax_report[1] is not None else total
        text = i18n.t("housing.report.user", lang, days=FILTER_REPORT_DAYS, total=shown_total)
        keyboard = None
        if relax_report and relax_report[2]:
            search, base, found = relax_report
            text += "\n\n" + housing_relax.offers_block(search["criteria"], base, found, lang)
            keyboard = InlineKeyboardMarkup(
                housing_relax.offer_rows(search["search_id"], search["criteria"], base, found, lang)
            )
        elif thin:
            text += "\n\n" + i18n.t("housing.report.user_thin", lang)
        try:
            bot.send_message(chat_id=user_id, text=text, parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            logger.exception("Could not send the filter report to %s", user_id)
    if ADMIN_ID and user_id != ADMIN_ID:
        # Адміну одразу нічого: 01.11.2026 прибрали й окремі повідомлення про
        # завузькі фільтри - людині бот підказує сам (вище), а адмін бачить
        # усе у вечірньому зведенні (daily_filter_summary_job).
        _record_filter_event(user_id, saved, hits, edited, thin)


def _record_filter_event(user_id: int, saved: list, hits: Dict[str, int], edited: bool, thin: bool) -> None:
    session = DBSession()
    try:
        session.add(HousingFilterEvent(
            user_id=int(user_id),
            edited=bool(edited),
            sources=",".join(sorted({str(source) for source, _f, _c in saved})),
            total_hits=sum(hits.values()) if hits else None,
            thin=bool(thin),
            created_at=datetime.utcnow(),
        ))
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not record the filter event of %s", user_id)
    finally:
        session.close()


# Вечірнє зведення по фільтрах за останню добу - замість повідомлення адміну
# на кожен новий чи змінений фільтр.
# pytz, а не ZoneInfo: APScheduler 3 під PTB 13 приймає лише pytz-зони.
FILTER_SUMMARY_TIME = dtime(21, 0, tzinfo=pytz.timezone("Europe/Berlin"))
# 25.11.2026: щоденна перевірка кінця доступу (попередження з особистим звітом,
# кінець підписки, кінець подарунка) - о 10:00 за Берліном. Раніше вона йшла через
# 6 хвилин після кожного старту й далі щодоби - після нічної викладки писала б людям уночі.
ACCESS_EXPIRY_TIME = dtime(10, 0, tzinfo=pytz.timezone("Europe/Berlin"))
FILTER_SUMMARY_PEOPLE_SHOWN = 15
KLEINANZEIGEN_BASE_INTERVAL = 20 * 60   # = kleinanzeigen_monitor.CHECK_INTERVAL_SECONDS (не імпортуємо монітор сюди)


def filter_summary_text(bot, since: datetime, until: datetime) -> Optional[str]:
    session = DBSession()
    try:
        events = (
            session.query(HousingFilterEvent)
            .filter(HousingFilterEvent.created_at >= since, HousingFilterEvent.created_at < until)
            .order_by(HousingFilterEvent.created_at)
            .all()
        )
        events = [
            {"user_id": e.user_id, "edited": bool(e.edited), "thin": bool(e.thin), "hits": e.total_hits}
            for e in events
        ]
    finally:
        session.close()
    # 07.11.2026: хто заблокував бота / вимкнув моніторинг - навіть у день без змін фільтрів
    leave = housing_leave.summary_lines(bot, since, until, _display_name)
    # 08.11.2026: відмови Kleinanzeigen (403/429) — тут, а не миттєвою тривогою
    leave += kleinanzeigen_block.summary_lines(since, until, KLEINANZEIGEN_BASE_INTERVAL)
    if not events:
        if not leave:
            return None
        return "\n".join([f"📊 <b>Фільтри житла за добу</b> ({_format_time(since)} – {_format_time(until)})", "",
                          "🆕 Нових: <b>0</b> · ✏️ Змінено: <b>0</b>", ""] + leave)
    created = [e for e in events if not e["edited"]]
    edited = [e for e in events if e["edited"]]
    people: Dict[int, Dict[str, object]] = {}
    for event in events:
        person = people.setdefault(event["user_id"], {"new": 0, "edited": 0, "thin": False, "hits": None})
        person["edited" if event["edited"] else "new"] += 1
        person["thin"] = event["thin"]
        person["hits"] = event["hits"]
    lines = [
        f"📊 <b>Фільтри житла за добу</b> ({_format_time(since)} – {_format_time(until)})",
        "",
        f"🆕 Нових: <b>{len(created)}</b> (людей: {len({e['user_id'] for e in created})})",
        f"✏️ Змінено: <b>{len(edited)}</b> (людей: {len({e['user_id'] for e in edited})})",
    ]
    thin_people = [user_id for user_id, person in people.items() if person["thin"]]
    if thin_people:
        lines.append(f"⚠️ Завузьких зараз: <b>{len(thin_people)}</b> (бот сам підказав людям розширити)")
    lines.append("")
    for user_id, person in list(people.items())[:FILTER_SUMMARY_PEOPLE_SHOWN]:
        try:
            name = _display_name(bot.get_chat(user_id))
        except Exception:
            name = str(user_id)
        parts = []
        if person["new"]:
            parts.append(f"нових {person['new']}")
        if person["edited"]:
            parts.append(f"змін {person['edited']}")
        if person["hits"] is not None:
            parts.append(f"за {FILTER_REPORT_DAYS} днів підійшло б {person['hits']}")
        mark = "⚠️ " if person["thin"] else "• "
        lines.append(f"{mark}{html.escape(name)} · <code>{user_id}</code> — {', '.join(parts)}")
    if len(people) > FILTER_SUMMARY_PEOPLE_SHOWN:
        lines.append(f"…і ще людей: {len(people) - FILTER_SUMMARY_PEOPLE_SHOWN}")
    if leave:
        lines += [""] + leave
    return "\n".join(lines)


def daily_filter_summary_job(context: CallbackContext) -> None:
    if not ADMIN_ID:
        return
    from user_jobs import evening_quiet

    if evening_quiet.enabled():
        # 23.12.2026: правила тишины — только «Требует тебя» и «Сломано», остальное в журнал (QUIET_RULES=0 — как ниже)
        try:
            evening_quiet.daily_job(context)
            return
        except Exception:
            # 24.12.2026 (перевірка): збій нової збірки не глушить зведення — йде старе, як до 23.12
            logger.exception("Quiet evening digest failed, sending the old one")
    until = datetime.utcnow()
    since = until - timedelta(days=1)
    days = 1
    # 03.12.2026: если предыдущая вечерняя сводка не дошла, окно растёт до последней доставленной (не больше 3 суток).
    last_ok = admin_digest.last_ok_until()
    if last_ok:
        gap = until - datetime.utcfromtimestamp(last_ok)
        if gap > timedelta(days=1, hours=12):
            since = max(until - timedelta(days=3), datetime.utcfromtimestamp(last_ok))
            days = max(2, round((until - since).total_seconds() / 86400))
    text = filter_summary_text(context.bot, since, until)
    try:
        # 26.11.2026: один рядок про схожі на рекламу повідомлення повз оплату (тіньовий підрахунок, у чат нічого не пишемо).
        from user_handlers import ad_shadow

        shadow = ad_shadow.summary_text(since, until)
    except Exception:
        logger.exception("Could not build the ad shadow line")
        shadow = ""
    if shadow:
        text = f"{text}\n\n{shadow}" if text else shadow
    try:
        # 23.12.2026: автовідповіді довідника за добу: відповів / промовчав і чому / прибрали (kb_auto).
        from user_handlers import kb_auto

        answers = kb_auto.summary_text(since, until)
    except Exception:
        logger.exception("Could not build the auto answers line")
        answers = ""
    if answers:
        text = f"{text}\n\n{answers}" if text else answers
    # 02.12.2026: сюди же копятся ошибки и предупреждения служб за сутки (user_jobs/admin_digest).
    errors_count = len(admin_digest.pending())
    errors, errors_upto = admin_digest.build()
    parts = [text] if text else []
    if errors:
        if text and len(text) + len(errors) + 2 <= 4000:
            parts = [text + "\n\n" + errors]
        else:
            parts.append(errors)
    if not parts:
        # Тихий день - нема про що писати, окреме «нічого не сталося» теж спам.
        admin_digest.set_last_ok(until.replace(tzinfo=timezone.utc).timestamp())
        return
    if days > 1:
        words = {2: "два дня", 3: "три дня"}
        parts[0] = f"⚠️ <b>Сводка за {words.get(days, f'{days} дн.')}</b>: предыдущая вечерняя не дошла.\n\n{parts[0]}"
    errors_sent = not errors
    failures = []
    for part in parts:
        ok, reason = admin_digest.send_with_retry(context.bot, ADMIN_ID, part)
        if ok:
            if errors and part.endswith(errors):
                errors_sent = True
            logger.info("Вечерняя сводка ушла: %s знаков, ошибок в блоке %s", len(part), errors_count if part.endswith(errors) and errors else 0)
        else:
            failures.append(reason)
            logger.error("Вечерняя сводка НЕ ушла: %s (%s знаков)", reason, len(part))
    # Копилку чистим только после подтверждённой доставки блока ошибок; пометка «доставлено до» не даёт дублей.
    if errors_upto and errors_sent:
        admin_digest.mark_delivered(errors_upto)
        admin_digest.ack(errors_upto)
    if not failures:
        admin_digest.set_last_ok(until.replace(tzinfo=timezone.utc).timestamp())


def _clear_recent_offer_keyboard(query) -> None:
    try:
        query.edit_message_reply_markup(reply_markup=None)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise
    except Exception:
        pass


def _send_recent_matches(update: Update, context: CallbackContext, hours: int) -> None:
    """Searches the just-created filter(s) against listings first seen within
    the chosen window, bypassing the create-time baseline that otherwise
    hides everything already in the catalog at filter-creation time — this is
    an explicit one-off request, not the regular scheduled delivery path."""
    query = update.callback_query
    if not query:
        return
    created = context.user_data.pop("recent_offer_filters", None) or []
    query.answer()
    _clear_recent_offer_keyboard(query)
    if not created:
        return
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    sent_any = False
    for source, filter_id in created:
        modules = _LOCAL_SOURCE_MODULES.get(source)
        if not modules:
            continue
        store, matching = modules
        filt = next(
            (f for f in store.list_filters() if int(f["filter_id"]) == int(filter_id)), None,
        )
        if not filt:
            continue
        owner_id = int(filt["user_id"])
        # The free tier's delay holds here too - otherwise "the last hour"
        # would be a way round it.
        gate = housing_tier.DeliveryGate(source, _LISTING_MODELS.get(source), quiet_hours=False)
        for listing in store.list_active_listings_since(cutoff):
            # ImmoScout24 без прочитаної картки: ще невідомі повна оренда й
            # точний район — монітор такі теж не розсилає.
            if listing.get("detail_fetched") is False:
                continue
            if not matching.matches_filter(listing, filt):
                continue
            if not gate.due(owner_id, listing):
                continue
            text = gate.finish(matching.format_notification(listing), owner_id, str(listing["listing_key"]))
            from user_jobs import housing_site_buttons
            context.bot.send_message(
                chat_id=owner_id, text=text, parse_mode="HTML", disable_web_page_preview=False,
                **housing_site_buttons.kw(gate.keyboard(owner_id, str(listing["listing_key"]), listing.get("detail_url"))),
            )
            store.mark_delivered(int(filter_id), str(listing["listing_key"]))
            gate.sent(owner_id, str(listing["listing_key"]), int(filter_id))
            sent_any = True
    if not sent_any and update.effective_user:
        context.bot.send_message(
            chat_id=int(update.effective_user.id), text="За цей період підходящих оголошень немає.",
        )


def _current_matches(source: str, filt: Dict[str, object]) -> list:
    """Listings that satisfy this filter's criteria right now - a live
    check, not a delivery. Used by show_current_matches() so a person can
    see for themselves whether their filter is actually finding anything,
    instead of guessing from the crawl-freshness traffic lights."""
    if source == "immowelt":
        preview = _preview_criteria(_immowelt_match_criteria(filt))
        return list(preview.get("matches") or [])
    modules = _LOCAL_SOURCE_MODULES.get(source)
    if not modules:
        return []
    store, matching = modules
    try:
        listings = store.list_active_listings()
    except Exception:
        logger.exception("Could not load active listings for %s while checking current matches", source)
        return []
    return [listing for listing in listings if matching.matches_filter(listing, filt)]


def _match_line(source: str, listing: Dict[str, object], lang: str = "uk", user_id: Optional[int] = None) -> str:
    title = html.escape(str(listing.get("title") or "Wohnung"))
    bits = []
    district = listing.get("district")
    if district:
        bits.append(str(district))
    rooms = listing.get("rooms")
    if rooms:
        bits.append(f"{rooms:g}{i18n.t('housing.unit.rooms', lang)}")
    area = listing.get("area_m2")
    if area:
        bits.append(f"{area:g}{i18n.t('housing.unit.m2', lang)}")
    price = listing.get("price_eur")
    if price is None:
        price = listing.get("total_rent_eur")
    if price:
        bits.append(f"{price:g} €")
    suffix = f" · {' · '.join(bits)}" if bits else ""
    url = listing.get("url") or listing.get("detail_url")
    if not url and source == "propotsdam":
        url = propotsdam_parser.PORTAL_URL
    if url and user_id and listing.get("listing_key"):
        from user_jobs import housing_links

        url = housing_links.link_for(int(user_id), source, str(listing["listing_key"]), str(url))
    link = f' — <a href="{html.escape(str(url))}">{i18n.t("housing.matches.open_link", lang)}</a>' if url else ""
    return f"• {title}{suffix}{link}"


MAX_MATCHES_SHOWN_PER_FILTER = 15
COOP_SOURCE_KEYS = [coop["key"] for coop in coop_watchdog.COOPERATIVES]
# Explicit, not derived from the key - "wbg1903" and "wbg_daheim" would both
# collide on "W" if this were auto-generated from the first letter.
COOP_PREFIXES = {"gewoba": "G", "wbg1903": "W", "wbg_daheim": "D"}
ALL_HOUSING_SOURCES = [
    "immowelt", "propotsdam", "semmelhaack", "schoba",
    "regiomakler", "kleinanzeigen", "locals", "karlmarx", "vonovia", "immoscout", "inberlin", "ohnemakler",
    *COOP_SOURCE_KEYS,
]


def show_current_matches(update: Update, context: CallbackContext) -> None:
    """«🔍 Квартири, що підходять» — an on-demand, real check across every
    active filter, instead of the freshness traffic lights people kept
    misreading as "there's an apartment for you"."""
    query = update.callback_query
    user = update.effective_user
    if not user or not is_allowed(user.id):
        if query:
            query.answer()
        return
    if query:
        query.answer()
    lang = i18n.get_lang(user.id)
    chat_id = int(user.id)
    back_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")]])
    filters = user_filters(user.id)
    if not filters:
        context.bot.send_message(
            chat_id=chat_id,
            text=i18n.t("housing.matches.no_filters", lang, btn=i18n.t("housing.btn.self_add", lang)),
            reply_markup=back_keyboard,
        )
        return

    if not housing_tier.is_premium(chat_id):
        # Список - у підписці; безкоштовні бачать лише, скільки квартир є.
        seen = set()
        for item in filters:
            source = item.get("source") or "immowelt"
            for listing in _current_matches(source, item):
                seen.add((source, str(listing.get("listing_key") or listing.get("url") or listing.get("title"))))
        if seen:
            text = i18n.t(
                "housing.matches.free_count", lang, n=len(seen),
                price=housing_tier.PREMIUM_PRICE_EUR, hours=housing_tier.free_delay_hours(),
            )
        else:
            text = i18n.t("housing.matches.free_none", lang)
        context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(i18n.t("housing.matches.btn.subscribe_to_see", lang), callback_data="housing:access_request")],
                [InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")],
            ]),
        )
        return

    total = 0
    blocks = []
    for item in filters:
        source = item.get("source") or "immowelt"
        matches = _current_matches(source, item)
        total += len(matches)
        icon = SOURCE_ICON.get(source, "🏠")
        label = SOURCE_LABEL.get(source, source)
        filter_id = item.get("filter_id")
        lines = [f"{icon} <b>{html.escape(str(label))} #{filter_id}</b>: {html.escape(str(item.get('title') or ''))}"]
        if not matches:
            lines.append(i18n.t("housing.matches.none_for_filter", lang))
        else:
            for listing in matches[:MAX_MATCHES_SHOWN_PER_FILTER]:
                lines.append(_match_line(source, listing, lang, chat_id))
            if len(matches) > MAX_MATCHES_SHOWN_PER_FILTER:
                lines.append(i18n.t("housing.matches.more_count", lang, n=len(matches) - MAX_MATCHES_SHOWN_PER_FILTER))
        blocks.append("\n".join(lines))

    context.bot.send_message(
        chat_id=chat_id, text=i18n.t("housing.matches.total_header", lang, total=total), parse_mode="HTML",
    )
    for block in blocks:
        context.bot.send_message(chat_id=chat_id, text=block, parse_mode="HTML", disable_web_page_preview=True)

    # People kept reading "some sources listed, others silent" as a bug -
    # it was just that they'd never filtered those sources at all. Say so
    # explicitly instead of letting the report look selective/incomplete.
    covered = {item.get("source") or "immowelt" for item in filters}
    missing = [s for s in ALL_HOUSING_SOURCES if s not in covered]
    footer_lines = [i18n.t("housing.matches.footer_note", lang)]
    if missing:
        missing_labels = ", ".join(SOURCE_LABEL.get(s, s) for s in missing)
        footer_lines.append(i18n.t(
            "housing.matches.missing_sources", lang, sources=missing_labels, btn=i18n.t("housing.btn.self_add", lang),
        ))
    context.bot.send_message(
        chat_id=chat_id, text="\n".join(footer_lines), reply_markup=back_keyboard,
    )


def user_filters(user_id: Optional[int]) -> list:
    if not user_id:
        return []
    immowelt = [
        item
        for item in _all_immowelt_filters()
        if int(item.get("user_id") or 0) == int(user_id) and item.get("active")
    ]
    propot = propotsdam_store.list_filters(user_id=int(user_id), active_only=True)
    for item in propot:
        item.setdefault("source", "propotsdam")
    semm = semmelhaack_store.list_filters(user_id=int(user_id), active_only=True)
    for item in semm:
        item.setdefault("source", "semmelhaack")
    schoba = schoba_store.list_filters(user_id=int(user_id), active_only=True)
    for item in schoba:
        item.setdefault("source", "schoba")
    regio = regiomakler_store.list_filters(user_id=int(user_id), active_only=True)
    for item in regio:
        item.setdefault("source", "regiomakler")
    kanz = kleinanzeigen_store.list_filters(user_id=int(user_id), active_only=True)
    for item in kanz:
        item.setdefault("source", "kleinanzeigen")
    loc = locals_store.list_filters(user_id=int(user_id), active_only=True)
    for item in loc:
        item.setdefault("source", "locals")
    km = karlmarx_store.list_filters(user_id=int(user_id), active_only=True)
    for item in km:
        item.setdefault("source", "karlmarx")
    von = vonovia_store.list_filters(user_id=int(user_id), active_only=True)
    for item in von:
        item.setdefault("source", "vonovia")
    scout = immoscout_store.list_filters(user_id=int(user_id), active_only=True)
    for item in scout:
        item.setdefault("source", "immoscout")
    inb = inberlin_store.list_filters(user_id=int(user_id), active_only=True)
    for item in inb:
        item.setdefault("source", "inberlin")
    omk = ohnemakler_store.list_filters(user_id=int(user_id), active_only=True)
    for item in omk:
        item.setdefault("source", "ohnemakler")
    coops = coop_watchdog_store.list_filters(user_id=int(user_id), active_only=True)
    for item in coops:
        item["source"] = item["coop_key"]
    # ImmoScout24 з 12.10 рахувався, але не повертався: у «Квартири, що
    # підходять» і в меню його фільтри не потрапляли (знайдено 25.10.2026).
    return immowelt + propot + semm + schoba + regio + kanz + loc + km + von + scout + coops


def manageable_filters(user_id: Optional[int]) -> list:
    if not user_id:
        return []
    immowelt = [
        item for item in _all_immowelt_filters()
        if int(item.get("user_id") or 0) == int(user_id)
    ]
    propot = propotsdam_store.list_filters(user_id=int(user_id))
    for item in propot:
        item.setdefault("source", "propotsdam")
    semm = semmelhaack_store.list_filters(user_id=int(user_id))
    for item in semm:
        item.setdefault("source", "semmelhaack")
    schoba = schoba_store.list_filters(user_id=int(user_id))
    for item in schoba:
        item.setdefault("source", "schoba")
    regio = regiomakler_store.list_filters(user_id=int(user_id))
    for item in regio:
        item.setdefault("source", "regiomakler")
    kanz = kleinanzeigen_store.list_filters(user_id=int(user_id))
    for item in kanz:
        item.setdefault("source", "kleinanzeigen")
    loc = locals_store.list_filters(user_id=int(user_id))
    for item in loc:
        item.setdefault("source", "locals")
    km = karlmarx_store.list_filters(user_id=int(user_id))
    for item in km:
        item.setdefault("source", "karlmarx")
    von = vonovia_store.list_filters(user_id=int(user_id))
    for item in von:
        item.setdefault("source", "vonovia")
    scout = immoscout_store.list_filters(user_id=int(user_id))
    for item in scout:
        item.setdefault("source", "immoscout")
    inb = inberlin_store.list_filters(user_id=int(user_id))
    for item in inb:
        item.setdefault("source", "inberlin")
    omk = ohnemakler_store.list_filters(user_id=int(user_id))
    for item in omk:
        item.setdefault("source", "ohnemakler")
    return immowelt + propot + semm + schoba + regio + kanz + loc + km + von + scout + inb + omk


# Один прохід майстра заводить по запису в кожному обраному джерелі. Якщо
# людина пройшла той самий шлях удруге (а так буває: майстер довгий, і його
# перезапускають, коли не зрозуміли, чи зберігся фільтр), виходив другий
# повний комплект тих самих фільтрів — і кожне нове оголошення прилітало їй
# стільки разів, скільки копій вона встигла завести. Порівнюємо межі, які
# реально впливають на пошук, і не заводимо копію.
_DEDUP_NUMERIC_FIELDS = (
    "min_rooms", "max_rooms", "min_area_m2", "max_area_m2",
    "min_price_eur", "max_price_eur", "min_price_warm_eur", "max_price_warm_eur",
)


# Immowelt шукає квартири, будинки й кімнати в WG — інші сайти дають лише
# квартири, тож тип житла питаємо тільки коли обрано Immowelt.
PROPERTY_TYPE_KEYS = ("apartment", "house", "room")


def normalize_property_types(value) -> tuple:
    """Обрані типи житла; порожньо — «усі» (так само, як усі три позначені)."""
    if isinstance(value, str):
        value = value.split(",")
    chosen = {str(item).strip() for item in (value or []) if str(item).strip() in PROPERTY_TYPE_KEYS}
    if not chosen or chosen == set(PROPERTY_TYPE_KEYS):
        return ()
    return tuple(key for key in PROPERTY_TYPE_KEYS if key in chosen)


def _dedup_key(criteria: Dict[str, object]) -> tuple:
    def num(value):
        try:
            return round(float(value), 2)
        except (TypeError, ValueError):
            return None

    districts = criteria.get("districts")
    if isinstance(districts, str):
        districts = districts.split(",")
    names = tuple(sorted(
        str(name).strip().casefold() for name in (districts or []) if str(name).strip()
    ))
    return (names,) + tuple(num(criteria.get(field)) for field in _DEDUP_NUMERIC_FIELDS) + (
        normalize_property_types(criteria.get("property_types")),
    )


def _stored_dedup_key(item: Dict[str, object], source: str) -> tuple:
    """Те саме, що `_dedup_key`, але для запису зі сховища.

    ProPotsdam зберігає повну оренду під власною назвою (`*_total_rent_eur` —
    це Gesamtmiete порталу), тоді як майстер веде її як `*_price_warm_eur`;
    без цього приведення однакові фільтри виглядали б різними.
    """
    if source == "propotsdam":
        item = {
            **item,
            "min_price_warm_eur": item.get("min_total_rent_eur"),
            "max_price_warm_eur": item.get("max_total_rent_eur"),
        }
    return _dedup_key(item)


def _existing_filters_by_source(user_id: int, sources) -> Dict[str, list]:
    """Наявні фільтри людини — лише в тих джерелах, куди зараз збираємось
    писати. Immowelt живе за мережею (приймач check-Wohnung), тож ходимо туди,
    тільки якщо його справді обрано."""
    wanted = set(sources or [])
    by_source: Dict[str, list] = {}
    for source in wanted:
        modules = _LOCAL_SOURCE_MODULES.get(source)
        if modules is not None:
            by_source[source] = modules[0].list_filters(user_id=int(user_id))
    if "immowelt" in wanted:
        by_source["immowelt"] = [
            item for item in _all_immowelt_filters()
            if int(item.get("user_id") or 0) == int(user_id)
        ]
    return by_source


def _duplicate_filter_id(existing: Dict[str, list], source: str, criteria: Dict[str, object]) -> Optional[int]:
    wanted = _dedup_key(criteria)
    for item in existing.get(source) or []:
        # Призупинений фільтр копією не вважаємо: людина свідомо його
        # вимкнула, і відмовити їй у новому пошуку через нього було б дивно.
        if not item.get("active", True):
            continue
        if _stored_dedup_key(item, source) == wanted:
            try:
                return int(item.get("filter_id"))
            except (TypeError, ValueError):
                return None
    return None


def _has_grandfathered_filter(user_id: int) -> bool:
    """Чи є у людини фільтр, заведений до появи окремого списку доступу.

    Цей шлях іде в приймач по мережі, і на ньому висне промальовування меню.
    Раніше сюди потрапляли одиниці, а тепер закритий екран бачить кожен, тож
    чекати повні 20 секунд на непіднятому приймачі стало нікуди не годиться.
    """
    immowelt = [
        item for item in _all_immowelt_filters(timeout=ALLOW_CHECK_TIMEOUT)
        if int(item.get("user_id") or 0) == int(user_id) and item.get("active")
    ]
    return bool(immowelt or propotsdam_store.list_filters(user_id=int(user_id), active_only=True))


def is_allowed(user_id: Optional[int]) -> bool:
    """Чи може людина користуватись моніторингом узагалі. Це не те саме, що
    підписка: хто отримує квартири одразу, вирішує housing_tier.is_premium."""
    if OPEN_TO_ALL and user_id:
        return True
    return bool(
        user_id
        and (
            int(user_id) == ADMIN_ID
            or int(user_id) in ALLOWED_USER_IDS
            or housing_access_store.is_allowed(int(user_id))
            or _has_grandfathered_filter(int(user_id))
        )
    )


def private_home_rows(user_id: Optional[int]) -> Iterable[list]:
    # Кнопку бачать усі: без неї людині без доступу не було чим про нього
    # попросити, а закритий екран сам пояснює, що робити далі.
    if not user_id:
        return []
    label = i18n.t("housing.btn.home_monitor", i18n.get_lang(user_id))
    # 27.11.2026: мониторинг жилья целиком на сайте внутри Telegram: кнопка открывает Mini App на вкладке «Житло».
    # Mini App выключен (masters.json "webapp") — прежнее меню бота.
    try:
        from user_handlers import masters_hint
        info = masters_hint.webapp_info("housing")
        if info is not None:
            return [[InlineKeyboardButton(label, web_app=info)]]
    except Exception:
        pass
    return [[InlineKeyboardButton(label, callback_data="housing:menu")]]


def _menu_keyboard(user_id: Optional[int] = None, lang: str = "uk") -> InlineKeyboardMarkup:
    """Меню житла - по дві кнопки в ряд з короткими підписами (27.10.2026):
    було 10-11 кнопок на всю ширину, і меню не вміщалось на екран.
    «Статус моніторингу» переїхав у «Довідку» - туди він потрібен рідко."""

    def btn(key: str, callback: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(i18n.t(f"housing.menu.btn.{key}", lang), callback_data=callback)

    rows = []
    is_admin = bool(user_id) and int(user_id) == ADMIN_ID
    if is_admin:
        rows.append([InlineKeyboardButton(i18n.t("housing.btn.admin", lang), callback_data="housing:admin")])
    if is_admin or is_allowed(user_id):
        if not is_admin and not housing_tier.is_premium(user_id):
            rows.append([InlineKeyboardButton(i18n.t("housing.btn.request_access", lang), callback_data="housing:access_request")])
        # 25.11.2026: по дві кнопки в ряд, спершу щоденне; меню ≤ 7 рядків.
        premium = housing_tier.is_premium(user_id)
        buttons = [btn("filters", "housing:self_manage"), btn("add", "housing:self_add"),
                   btn("matches", "housing:current_matches")]
        # Тарифи (HOUSING_TIERS=1): тариф bot без «Мої заявки», листа, папки й сайту; вимкнено - як було.
        if housing_tracker.enabled() and housing_tracker.tracker_allowed(user_id):
            buttons.append(btn("applications", "hap:list:0"))
        if housing_tiers.allowed(user_id, housing_tiers.LETTER):
            buttons.append(btn("letters", "housing:letter:menu"))
        if housing_mappe.ENABLED and housing_tiers.allowed(user_id, housing_tiers.MAPPE):
            buttons.append(btn("mappe", "housing:mappe:menu"))
        if housing_tiers.tiers_on() and housing_max.has_any(user_id):
            buttons.append(btn("max", "housing:max:menu"))
        # Сайт (етап 10, 02.11.2026): підписникам — усе, безкоштовним — частина.
        buttons += [btn("notify", "housing:notify_settings")]
        if housing_tiers.allowed(user_id, housing_tiers.SITE):
            buttons.append(btn("web", "housing:web"))
        buttons += [btn("stats", "housing:stats")]
        buttons += housing_found.free_resume_buttons(user_id, lang, premium) or housing_referral.menu_buttons(lang)
        buttons += [b for row in housing_found.menu_rows(user_id, lang, premium) for b in row]
        if is_admin:
            buttons += [btn("coops", "housing:coops"), btn("status", "housing:status")]
    else:
        buttons = [btn("stats", "housing:stats")]
    buttons += [btn("faq", "housing:faq"), btn("lang", "housing:lang:menu")]
    rows += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    back = InlineKeyboardButton(i18n.t("housing.btn.back_home", lang), callback_data="anon:home")
    if len(rows[-1]) == 1:
        rows[-1].append(back)
    elif len(rows) >= 7:
        # «❓ Довідка · 🌐 Мова · ⬅» - короткі, утрьох вміщаються.
        rows[-1].append(back)
    else:
        rows.append([back])
    from user_handlers import masters_hint as _mh      # 28.11.2026 (H5a): сверху «Зручніше на сайті»
    return _mh.with_site_row(InlineKeyboardMarkup(rows), lang, "housing")


def _lang_picker_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(i18n.LANG_LABELS[code], callback_data=f"housing:lang:set:{code}")]
        for code in i18n.SUPPORTED_LANGS
    ]
    rows.append([InlineKeyboardButton("⬅ Назад / Назад / Zurück", callback_data="housing:menu")])
    return InlineKeyboardMarkup(rows)


def _coop_subscription_state(user_id: int) -> Dict[str, bool]:
    subs = coop_watchdog_store.list_filters(user_id=int(user_id))
    return {row["coop_key"]: bool(row["active"]) for row in subs}


def _coops_text(user_id: int, lang: str = "uk") -> str:
    state = _coop_subscription_state(user_id)
    lines = [
        i18n.t("housing.coops.title", lang),
        i18n.t("housing.coops.explain", lang),
    ]
    for coop in coop_watchdog.COOPERATIVES:
        on = state.get(coop["key"], False)
        mark = i18n.t("housing.coops.on", lang) if on else i18n.t("housing.coops.off", lang)
        lines.append(f"{mark} — {html.escape(coop['label'])}")
    return "\n".join(lines)


def _coops_keyboard(user_id: int, lang: str = "uk") -> InlineKeyboardMarkup:
    state = _coop_subscription_state(user_id)
    rows = []
    for coop in coop_watchdog.COOPERATIVES:
        on = state.get(coop["key"], False)
        mark = "✅" if on else "⬜"
        rows.append([InlineKeyboardButton(
            f"{mark} {coop['label']}", callback_data=f"housing:coop_toggle:{coop['key']}",
        )])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")])
    return InlineKeyboardMarkup(rows)


def show_coop_subscriptions(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or not is_allowed(user.id):
        if update.callback_query:
            update.callback_query.answer()
        return
    lang = i18n.get_lang(user.id)
    text = _coops_text(user.id, lang)
    keyboard = _coops_keyboard(user.id, lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def _toggle_coop_subscription(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        if query:
            query.answer()
        return
    lang = i18n.get_lang(user.id)
    coop_key = query.data.split(":", 2)[2]
    coop = next((c for c in coop_watchdog.COOPERATIVES if c["key"] == coop_key), None)
    if coop is None:
        query.answer(i18n.t("housing.toast.unknown_coop", lang), show_alert=True)
        return
    currently_on = _coop_subscription_state(user.id).get(coop_key, False)
    if currently_on:
        coop_watchdog_store.set_filter_active(int(user.id), coop_key, False)
        query.answer(i18n.t("housing.toast.coop_off", lang, label=coop['label']))
    else:
        coop_watchdog_store.create_filter(int(user.id), coop_key, coop["label"])
        query.answer(i18n.t("housing.toast.coop_on", lang, label=coop['label']))
    show_coop_subscriptions(update, context, edit=True)


def _faq_text(lang: str = "uk") -> str:
    return i18n.t(
        "housing.faq.text", lang,
        btn_self_manage=i18n.t("housing.btn.self_manage", lang),
        btn_request_access=i18n.t("housing.btn.request_access", lang),
        p1=housing_packages.price_eur(housing_packages.M1), p3=housing_packages.price_eur(housing_packages.M3),
        pf=housing_packages.price_eur(housing_packages.UNTIL_FOUND),
    )


def show_faq(update: Update, context: CallbackContext, edit: bool = False) -> None:
    lang = i18n.get_lang(update.effective_user.id) if update.effective_user else "uk"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.btn.monitoring_status", lang), callback_data="housing:status")],
        [InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")],
    ])
    text = _faq_text(lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


_STATS_PERIOD_DAYS = {"week": 7, "month": 30}


def _stats_period_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.stats.btn_week", lang), callback_data="housing:stats:week")],
        [InlineKeyboardButton(i18n.t("housing.stats.btn_month", lang), callback_data="housing:stats:month")],
        [InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")],
    ])


def show_stats_menu(update: Update, context: CallbackContext, edit: bool = False) -> None:
    lang = i18n.get_lang(update.effective_user.id) if update.effective_user else "uk"
    text = i18n.t("housing.stats.pick_period", lang)
    keyboard = _stats_period_keyboard(lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def send_stats_dashboard(update: Update, context: CallbackContext, period: str) -> None:
    """Renders the found-listings dashboard for the chosen period as a new
    message — a photo can't replace the menu's text message via edit, so this
    always sends fresh rather than editing in place, same as _send_recent_matches."""
    query = update.callback_query
    days = _STATS_PERIOD_DAYS.get(period)
    if days is None:
        if query:
            query.answer()
        return
    if query:
        query.answer()
    if not update.effective_user:
        return
    chat_id = int(update.effective_user.id)
    lang = i18n.get_lang(chat_id)
    keyboard = _stats_period_keyboard(lang)
    period_label = i18n.t(f"housing.stats.period_{period}", lang)
    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = housing_stats_store.fetch_listings_since(cutoff)
    if not rows:
        context.bot.send_message(
            chat_id=chat_id,
            text=i18n.t("housing.stats.empty", lang, period=period_label),
            reply_markup=keyboard,
        )
        return
    chart_title = i18n.t("housing.stats.chart_title", lang, period=period_label, count=len(rows))
    axis_labels = {
        "area": i18n.t("housing.stats.axis_area", lang),
        "price": i18n.t("housing.stats.axis_price", lang),
        "rooms": i18n.t("housing.stats.axis_rooms", lang),
    }
    buf = housing_stats_chart.render_dashboard(rows, chart_title, axis_labels)
    caption = i18n.t("housing.stats.caption", lang, period=period_label, count=len(rows))
    context.bot.send_photo(
        chat_id=chat_id, photo=buf, caption=caption, parse_mode="HTML", reply_markup=keyboard,
    )


def _admin_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    rows = []
    pages = _admin_page_count()
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀", callback_data=f"housing:list:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data=f"housing:list:{page}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("▶", callback_data=f"housing:list:{page + 1}"))
        rows.append(nav)
    rows.extend([
        [InlineKeyboardButton("🔎 Фільтри користувача", callback_data="housing:au_ask")],
        [InlineKeyboardButton(BTN_ADMIN_ADD, callback_data="housing:add")],
        [InlineKeyboardButton(BTN_ADMIN_ACCESS_ADD, callback_data="housing:access_add")],
        [InlineKeyboardButton(BTN_ADMIN_ACCESS_LIST, callback_data="housing:access_list")],
        [InlineKeyboardButton(BTN_ADMIN_BROADCAST, callback_data="housing:broadcast")],
        [InlineKeyboardButton("⬅ До моніторингу", callback_data="housing:menu")],
    ])
    return InlineKeyboardMarkup(rows)


def _format_time(value) -> str:
    if not value:
        return "ще не було"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return html.escape(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BERLIN_TZ).strftime("%d.%m.%Y %H:%M")


def _as_berlin_datetime(value):
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BERLIN_TZ)


def _now_berlin() -> datetime:
    return datetime.now(BERLIN_TZ)


def _is_stale(value, max_age: timedelta) -> bool:
    checked_at = _as_berlin_datetime(value)
    return bool(checked_at and _now_berlin() - checked_at > max_age)


def _relative_time(value, lang: str = "uk") -> str:
    """Час словами замість дати-часу, яку людина йде перевіряти вручну.

    Технічна відмітка «13.08.2026 02:25» вимагає рахувати самому, скільки це
    було тому. «3 хв тому» відповідає на реальне питання одразу.
    """
    checked_at = _as_berlin_datetime(value)
    if checked_at is None:
        return i18n.t("housing.time.never", lang)
    now = _now_berlin()
    seconds = max(0.0, (now - checked_at).total_seconds())
    if seconds < 60:
        return i18n.t("housing.time.just_now", lang)
    minutes = int(seconds // 60)
    if minutes < 60:
        return i18n.t("housing.time.minutes_ago", lang, n=minutes)
    hours = int(minutes // 60)
    if hours < 24:
        return i18n.t("housing.time.hours_ago", lang, n=hours)
    if checked_at.date() == (now - timedelta(days=1)).date():
        return i18n.t("housing.time.yesterday_at", lang, time=checked_at.strftime('%H:%M'))
    return checked_at.strftime("%d.%m.%Y %H:%M")


def _traffic_light(value, max_age: timedelta) -> str:
    """🟢 свіжо, 🟡 наближається до простроченого, 🔴 прострочено або й не було.

    Абсолютна мітка часу вимагала подумки порівнювати її із зараз; колір видно
    одним поглядом ще до читання тексту.
    """
    checked_at = _as_berlin_datetime(value)
    if checked_at is None:
        return "🔴"
    age = _now_berlin() - checked_at
    if age <= max_age / 2:
        return "🟢"
    if age <= max_age:
        return "🟡"
    return "🔴"


def _immowelt_status_lines(lang: str = "uk") -> list:
    """Рядки про стан обходу Immowelt.

    Час беремо з `/api/status`: обхід один на всіх, тому власної відмітки у
    фільтрів немає. Поки приймач її не віддає, відкочуємось на
    `last_checked_at` самих фільтрів, інакше панель мовчала б про перевірку.
    """
    filters = [item for item in _all_immowelt_filters() if item.get("active")]
    if not filters:
        return [i18n.t("housing.status.immowelt_no_filters", lang)]

    status = _receiver_status()
    checked_at = str(status.get("immowelt_last_check_at") or "")
    if not checked_at:
        checked_at = max((str(item.get("last_checked_at") or "") for item in filters), default="")
    seen_total = sum(int(item.get("seen_count") or 0) for item in filters)
    error = str(status.get("immowelt_last_error") or "")
    skip_reason = str(status.get("immowelt_last_skip_reason") or "")

    light = _traffic_light(checked_at, IMMOWELT_STALE_AFTER)
    if not checked_at:
        lines = [i18n.t("housing.status.never_checked", lang, name="Immowelt")]
    else:
        lines = [i18n.t(
            "housing.status.immowelt_checking", lang,
            light=light, relative=_relative_time(checked_at, lang), count=seen_total,
        )]
    # Мовчазна поломка виглядала як звичайна перевірка без новин, тож причину
    # показуємо окремим рядком, а не ховаємо за старою відміткою часу.
    if error:
        lines.append(i18n.t("housing.status.error", lang, name="Immowelt", error=html.escape(error)))
    elif skip_reason:
        lines.append(i18n.t("housing.status.immowelt_skipped", lang, reason=html.escape(skip_reason)))
    return lines


# (store, display name, staleness threshold, count-phrase key) - SEMMELHAACK is
# the one source that phrases its count as "у Потсдамі" instead of plain
# "квартир", everything else here is byte-for-byte identical in shape.
_GENERIC_STATUS_SOURCES = [
    (semmelhaack_store, "SEMMELHAACK", PROPOTSDAM_STALE_AFTER, "housing.status.checking_potsdam_count"),
    (schoba_store, "SCHOBA", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (regiomakler_store, "ImmoTeam/alpha", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (kleinanzeigen_store, "Kleinanzeigen", KLEINANZEIGEN_STALE_AFTER, "housing.status.checking"),
    (locals_store, "locals®", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (karlmarx_store, "Karl Marx", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (vonovia_store, "Vonovia", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (immoscout_store, "ImmoScout24", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (inberlin_store, "inberlinwohnen", PROPOTSDAM_STALE_AFTER, "housing.status.checking"),
    (ohnemakler_store, "ohne-makler.net", KLEINANZEIGEN_STALE_AFTER, "housing.status.checking"),
]


def _status_lines(lang: str = "uk") -> list:
    lines = []
    try:
        lines.extend(_immowelt_status_lines(lang))
    except Exception:
        logger.exception("Could not load Immowelt status")

    status = propotsdam_store.latest_status()
    if status:
        light = _traffic_light(status.get("last_checked_at"), PROPOTSDAM_STALE_AFTER)
        label = status.get("last_status") or "unknown"
        count = status.get("listings_count") or 0
        lines.append(i18n.t(
            "housing.status.propotsdam_checking", lang,
            light=light, relative=_relative_time(status.get("last_checked_at"), lang),
            status=html.escape(str(label)), count=count,
        ))
        if status.get("last_error"):
            lines.append(i18n.t("housing.status.error", lang, name="ProPotsdam", error=html.escape(str(status.get("last_error")))))
    else:
        lines.append(i18n.t("housing.status.never_checked", lang, name="ProPotsdam"))

    for store, name, stale_after, count_key in _GENERIC_STATUS_SOURCES:
        source_status = store.latest_status()
        if source_status:
            light = _traffic_light(source_status.get("last_checked_at"), stale_after)
            count = source_status.get("listings_count") or 0
            lines.append(i18n.t(
                count_key, lang, light=light, name=name,
                relative=_relative_time(source_status.get("last_checked_at"), lang), count=count,
            ))
            if source_status.get("last_error"):
                lines.append(i18n.t(
                    "housing.status.error", lang, name=name,
                    error=html.escape(str(source_status.get("last_error"))),
                ))
        else:
            lines.append(i18n.t("housing.status.never_checked", lang, name=name))

    # Cooperatives have no per-listing scrape yet (see CoopWatchdogFilter's
    # docstring) - the light here reflects crawl freshness same as the rest,
    # but "state" is just empty/not-empty, never a listing count.
    for coop in coop_watchdog.COOPERATIVES:
        coop_status = coop_watchdog_store.get_status(coop["key"])
        label = html.escape(coop["label"])
        if coop_status:
            light = _traffic_light(coop_status.get("last_checked_at"), COOP_STALE_AFTER)
            was_empty = coop_status.get("was_empty")
            if was_empty is False:
                state = i18n.t("housing.status.coop.available", lang)
            elif was_empty is True:
                state = i18n.t("housing.status.coop.empty", lang)
            else:
                state = i18n.t("housing.status.coop.first_check", lang)
            lines.append(i18n.t(
                "housing.status.coop_checking", lang, light=light, name=label,
                relative=_relative_time(coop_status.get("last_checked_at"), lang), state=state,
            ))
            if coop_status.get("last_error"):
                lines.append(i18n.t(
                    "housing.status.error", lang, name=label,
                    error=html.escape(str(coop_status.get("last_error"))),
                ))
        else:
            lines.append(i18n.t("housing.status.never_checked", lang, name=label))
    return lines


def _monitoring_status_text(lang: str = "uk") -> str:
    return "\n".join([i18n.t("housing.status_screen.title", lang), "", *_status_lines(lang)])


def _monitoring_status_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")],
    ])


def show_monitoring_status(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or not is_allowed(user.id):
        return
    lang = i18n.get_lang(user.id)
    text = _monitoring_status_text(lang)
    keyboard = _monitoring_status_keyboard(lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def _tier_line(user_id: int, lang: str = "uk") -> str:
    if housing_tier.is_premium(user_id):
        expires_at = next(
            (u.get("expires_at") for u in housing_access_store.list_users() if int(u["user_id"]) == int(user_id)),
            None,
        )
        until = i18n.t("housing.access.until", lang, date=expires_at.strftime("%d.%m.%Y")) if expires_at else ""
        if housing_tiers.tiers_on():
            own = housing_tiers.tier_of(user_id)
            return i18n.t("tier.line.paid", lang, name=i18n.t(housing_tiers.tier_label_key(own), lang), until=until)
        return i18n.t("housing.tier.premium", lang, until=until)
    if housing_tiers.free_over():
        return i18n.t("tier.line.free_ended", lang)
    text = i18n.t(
        "housing.tier.free", lang, hours=housing_tier.free_delay_hours(), price=housing_tier.PREMIUM_PRICE_EUR,
    )
    return text + "\n" + i18n.t("housing.tier.free_night", lang, quiet_hours=housing_tier.quiet_hours_label())


# Запас до ліміту Telegram (4096): місце для рядка «ще N» і розмітки.
MENU_TEXT_BUDGET = 3600


def _render_menu(user_id: int, lang: str = "uk") -> str:
    """Deliberately short - per-service crawl status used to be dumped right
    here (see _status_lines), which turned this into a wall of text on every
    open. That detail moved to its own screen, reachable via the "monitoring
    status" button (housing:status / show_monitoring_status)."""
    filters = user_filters(user_id)
    lines = [
        i18n.t("housing.menu.title", lang),
        "",
        i18n.t("housing.menu.intro", lang),
        "",
        _tier_line(user_id, lang),
        "",
    ]
    if not filters:
        lines.append(i18n.t("housing.menu.no_filters", lang))
    else:
        lines.append(i18n.t("housing.menu.your_filters", lang))
        prefixes = {
            "immowelt": "", "propotsdam": "P", "semmelhaack": "S", "schoba": "C",
            "regiomakler": "R", "kleinanzeigen": "K", "locals": "L", "karlmarx": "M",
            "vonovia": "V", "immoscout": "I", "inberlin": "B", "ohnemakler": "O",
            **COOP_PREFIXES,
        }
        # Ліміт Telegram 4096 символів: у кого багато фільтрів (55 → 4145), меню не відкривалось
        # (25.11.2026). Показуємо перші, решту - рядком «ще N»; повний список - у «Мої фільтри».
        used = len("\n".join(lines))
        shown = 0
        for item in filters:
            prefix = prefixes.get(_item_source(item), "")
            title = html.escape(str(item.get('title') or i18n.t("housing.filter.default_title", lang)))
            line = f"• #{prefix}{int(item.get('filter_id'))}: {title}"
            if used + 1 + len(line) > MENU_TEXT_BUDGET:
                break
            lines.append(line)
            used += 1 + len(line)
            shown += 1
        if shown < len(filters):
            lines.append(i18n.t("housing.menu.more_filters", lang, n=len(filters) - shown))
    return "\n".join(lines)


def _locked_keyboard(lang: str = "uk", user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = []
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.request_access", lang), callback_data="housing:access_request")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.faq", lang), callback_data="housing:faq")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.back_home", lang), callback_data="anon:home")])
    from user_handlers import masters_hint as _mh      # 28.11.2026 (H5a): сверху «Зручніше на сайті»
    return _mh.with_site_row(InlineKeyboardMarkup(rows), lang, "housing")


def show_menu(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or not is_allowed(user.id):
        # Доступ видавався лише тим, що адмін вручну вбивав Telegram ID, і людині
        # не було чим про нього попросити.
        lang = i18n.get_lang(user.id) if user else "uk"
        text = i18n.t("housing.locked.text", lang)
        keyboard = _locked_keyboard(lang, user.id if user else None)
        if edit and update.callback_query:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        else:
            update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
        return
    lang = i18n.get_lang(user.id)
    try:
        housing_journey_store.touch_menu(int(user.id))
    except Exception:
        logger.exception("Could not record the first housing visit of %s", user.id)
    text = _render_menu(user.id, lang)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=_menu_keyboard(user.id, lang))
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=_menu_keyboard(user.id, lang))


def _admin_rows() -> list:
    """Плаский перелік фільтрів (один запис на фільтр), готовий для групування за user_id."""
    # Раніше сюди йшов `_tasks()`, а зведене завдання браузера не має
    # `filter_id`: `int(None)` валив колбек, і адмінка просто не відкривалась.
    rows = []
    for item in _all_immowelt_filters():
        filter_id = _filter_id(item)
        label = f"#{filter_id}" if filter_id is not None else "#?"
        title = html.escape(str(item.get("title") or "Пошук житла"))
        if not item.get("active"):
            title += " · вимкнено"
        rows.append({"user_id": int(item.get("user_id") or 0), "label": label, "title": title})
    for item in propotsdam_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"P#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "ProPotsdam")),
        })
    for item in semmelhaack_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"S#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "SEMMELHAACK")),
        })
    for item in schoba_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"C#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "SCHOBA")),
        })
    for item in regiomakler_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"R#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "ImmoTeam/alpha")),
        })
    for item in kleinanzeigen_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"K#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "Kleinanzeigen")),
        })
    for item in locals_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"L#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "locals®")),
        })
    for item in karlmarx_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"M#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "Karl Marx")),
        })
    for item in vonovia_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"V#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "Vonovia")),
        })
    for item in immoscout_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"I#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "ImmoScout24")),
        })
    for item in inberlin_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"B#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "inberlinwohnen")),
        })
    for item in ohnemakler_store.list_filters():
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"O#{int(item.get('filter_id'))}",
            "title": html.escape(str(item.get("title") or "ohne-makler.net")),
        })
    for item in coop_watchdog_store.list_filters():
        prefix = COOP_PREFIXES.get(item["coop_key"], "?")
        title = html.escape(str(item.get("title") or item["coop_key"]))
        if not item.get("active"):
            title += " · призупинено"
        rows.append({
            "user_id": int(item.get("user_id")), "label": f"{prefix}#{int(item.get('filter_id'))}",
            "title": title,
        })
    return rows


def _group_admin_rows(rows: list) -> list:
    """Групує плаский перелік фільтрів за user_id, зберігаючи порядок першої появи."""
    groups: Dict[int, list] = {}
    order: list = []
    for row in rows:
        uid = row["user_id"]
        if uid not in groups:
            groups[uid] = []
            order.append(uid)
        groups[uid].append(row)
    return [(uid, groups[uid]) for uid in order]


def _paginate_admin_groups(groups: list, page_size: int = ADMIN_PAGE_SIZE) -> list:
    """Пакує групи по сторінках, ніколи не розриваючи фільтри одного користувача навпіл."""
    pages: list = []
    current: list = []
    current_size = 0
    for uid, items in groups:
        if current and current_size + len(items) > page_size:
            pages.append(current)
            current = []
            current_size = 0
        current.append((uid, items))
        current_size += len(items)
    if current:
        pages.append(current)
    return pages or [[]]


def _admin_group_header(user_id: int, names: Dict[int, str]) -> str:
    name = names.get(user_id)
    if user_id == ADMIN_ID:
        label = f"{user_id} · адмін"
    elif name:
        label = f"{user_id} · {html.escape(name)}"
    else:
        label = str(user_id)
    return f"👤 <b>{label}</b>"


def _render_admin(page: int = 0) -> str:
    """Показує сторінку переліку фільтрів, згрупованих за користувачем.

    Раніше перелік друкувався одним плоским списком без прив'язки фільтрів
    один до одного — коли в людини їх набиралось вісім упереміш із чужими,
    розібратись, що кому належить, було майже неможливо. Групування за
    user_id це вирішує; пагінація й далі потрібна — Telegram усе одно ріже
    повідомлення на 4096 символах.
    """
    rows = _admin_rows()
    lines = ["⚙️ <b>Адмінка житла</b>", ""]
    if not rows:
        lines.append("Фільтрів поки немає.")
        return "\n".join(lines)
    groups = _group_admin_rows(rows)
    pages = _paginate_admin_groups(groups)
    total_pages = max(1, len(pages))
    page = max(0, min(int(page), total_pages - 1))
    names = {
        int(u["user_id"]): str(u["display_name"])
        for u in housing_access_store.list_users()
        if u.get("display_name")
    }
    lines.append(
        f"Усього фільтрів: {len(rows)} · користувачів: {len(groups)} · "
        f"сторінка {page + 1} з {total_pages}"
    )
    lines.append("")
    for uid, items in pages[page]:
        lines.append(f"{_admin_group_header(uid, names)} · фільтрів: {len(items)}")
        for item in items:
            lines.append(f"   • {item['label']} · {item['title']}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _admin_page_count() -> int:
    groups = _group_admin_rows(_admin_rows())
    return max(1, len(_paginate_admin_groups(groups)))


def show_admin(update: Update, context: CallbackContext, edit: bool = False, page: int = 0) -> None:
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    text = _render_admin(page)
    keyboard = _admin_keyboard(page)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            # Повторний тап по тій самій сторінці інакше валив увесь колбек.
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def _display_name(user) -> str:
    parts = [user.first_name or "", user.last_name or ""]
    name = " ".join(part for part in parts if part).strip()
    if user.username:
        name = f"{name} (@{user.username})".strip()
    return name[:120] or str(user.id)


def _add_months(dt: datetime, months: int) -> datetime:
    """Calendar-accurate `dt + N months` (no external dependency needed).

    Clamps to the last day of the target month, so granting on Jan 31 for
    one month lands on Feb 28/29 instead of raising on an invalid date.
    """
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def _access_months_keyboard(target_id: int) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(f"{months} міс.", callback_data=f"housing:access_months:{target_id}:{months}")
        for months in ACCESS_MONTH_OPTIONS
    ]
    return InlineKeyboardMarkup([row])


def request_access(update: Update, context: CallbackContext) -> None:
    """Надсилає адміну запит на доступ до моніторингу житла.

    Trial users are let through even though `is_allowed` is already True for
    them - this is also how someone still on their 7-day trial asks to
    upgrade to full paid access (e.g. from the 1-day-left trial warning),
    and unlike a real paid user they don't already have a standing grant to
    fall back to.
    """
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    lang = i18n.get_lang(user.id)
    if housing_payment.enabled():
        # З 27.10.2026: людина сама обирає місяці, бачить суму й карту і
        # надсилає квитанцію - адмін лише підтверджує (housing_payment).
        # Чинні підписники тут подовжують підписку.
        housing_payment.show_months(update, context)
        return
    if housing_tier.is_premium(user.id) and not housing_access_store.is_trial(user.id):
        query.answer(i18n.t("housing.access.already_open", lang))
        show_menu(update, context, edit=True)
        return
    if not ADMIN_ID:
        query.answer(i18n.t("housing.access.admin_not_configured", lang), show_alert=True)
        return
    # Pending state lives in bot_data (keyed by user id), not user_data:
    # the admin's grant/deny click runs in the ADMIN's own context, which
    # can't reach into the requester's separate user_data to clear it there.
    # That mismatch was why a denied user stayed stuck until the container
    # restarted and wiped the in-memory user_data store.
    if context.bot_data.get("housing_access_pending", {}).get(int(user.id)):
        query.answer(i18n.t("housing.access.already_requested", lang), show_alert=True)
        return

    name = _display_name(user)
    try:
        context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"📩 <b>Запит на миттєві сповіщення ({housing_tier.PREMIUM_PRICE_EUR} €/міс)</b>\n\n"
                f"Користувач: {html.escape(name)}\n"
                f"Telegram ID: <code>{int(user.id)}</code>"
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Дозволити", callback_data=f"housing:access_grant:{int(user.id)}"),
                InlineKeyboardButton("✖ Відмовити", callback_data=f"housing:access_deny:{int(user.id)}"),
                InlineKeyboardButton("💌 Написати в ЛС", url=f"tg://user?id={int(user.id)}"),
            ], [_admin_filters_button(user.id)]]),
        )
    except Exception:
        logger.exception("Could not deliver housing access request to the admin")
        query.answer(i18n.t("housing.access.request_failed", lang), show_alert=True)
        return
    context.bot_data.setdefault("housing_access_pending", {})[int(user.id)] = True
    context.bot_data.setdefault("housing_access_names", {})[int(user.id)] = name
    query.answer(i18n.t("housing.access.request_sent_toast", lang))
    query.edit_message_text(i18n.t("housing.access.request_sent_text", lang, price=housing_tier.PREMIUM_PRICE_EUR))


def start_trial(update: Update, context: CallbackContext) -> None:
    """Тріалу більше немає (27.09.2026): моніторинг безкоштовний для всіх.
    Кнопка «7 днів безкоштовно» лишилась у старих повідомленнях — тап по ній
    просто відкриває меню."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    query.answer(i18n.t("housing.trial.gone", i18n.get_lang(user.id)))
    show_menu(update, context, edit=True)


def _notify_user_access_granted(bot, user_id: int, expires_at: Optional[datetime] = None) -> None:
    lang = i18n.get_lang(user_id)
    until = i18n.t("housing.access.until", lang, date=expires_at.strftime('%d.%m.%Y')) if expires_at else ""
    btn = i18n.t("housing.btn.home_monitor", lang)
    try:
        bot.send_message(chat_id=user_id, text=i18n.t("housing.access.granted", lang, until=until, btn=btn))
    except Exception:
        # Людина могла заблокувати бота — рішення адміна від цього не залежить.
        logger.exception("Could not notify user %s about granted housing access", user_id)


def _notify_user_access_revoked(bot, user_id: int) -> None:
    lang = i18n.get_lang(user_id)
    try:
        bot.send_message(
            chat_id=user_id,
            text=i18n.t("housing.access.revoked", lang, btn=i18n.t("housing.btn.home_monitor", lang)),
        )
    except Exception:
        logger.exception("Could not notify user %s about revoked housing access", user_id)


def _downgrade_to_free(bot, user_id: int, trial: bool) -> None:
    """A trial or a paid period has run out: the person drops to the free tier.

    Nothing is deleted or paused any more - the filters keep working and
    flats keep coming, only with housing_tier.FREE_DELAY now. The access
    row stays too, with active=False (and `is_trial` intact, so the admin
    can still tell who was a trial); granting access again makes it
    instant again.
    """
    lang = i18n.get_lang(user_id)
    housing_access_store.set_active(user_id, False)
    text_key = "housing.trial.stopped" if trial else "housing.access.expired_free"
    try:
        text = i18n.t(
            text_key, lang, hours=housing_tier.free_delay_hours(), price=housing_tier.PREMIUM_PRICE_EUR,
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(i18n.t("housing.btn.request_access", lang), callback_data="housing:access_request"),
        ]])
        parse_mode = None
        extra = None if trial else housing_pay_report.ended_addition(user_id)
        if extra:
            # Личные цифры за оплаченный период и три пакета (housing_pay_report).
            text, keyboard, parse_mode = text + "\n\n" + extra[0], extra[1], "HTML"
        bot.send_message(chat_id=user_id, text=text, reply_markup=keyboard, parse_mode=parse_mode)
    except Exception:
        logger.exception("Could not tell user %s they are on the free tier now", user_id)
    if not trial:
        # 01.12.2026: адміну окремого повідомлення нема - рядок у вечірньому зведенні (housing_leave.access_lines).
        housing_leave.record(user_id, housing_leave.ACCESS_EXPIRED, had_filters=False)


def _resolve_access_request(update: Update, context: CallbackContext, grant: bool) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != ADMIN_ID:
        return
    try:
        target_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    if grant:
        # Duration is picked on the next step (see _finalize_access_grant) -
        # the request stays "pending" in bot_data until then.
        query.answer()
        name = str(context.bot_data.get("housing_access_names", {}).get(target_id, ""))
        query.edit_message_text(
            f"На скільки місяців відкрити доступ?\n\nКористувач: {html.escape(name or str(target_id))}\n"
            f"Telegram ID: <code>{target_id}</code>",
            parse_mode="HTML",
            reply_markup=_access_months_keyboard(target_id),
        )
        return
    # Clear the pending flag for THIS user so they can submit a new request
    # after this decision (see the comment in request_access for why this
    # has to be bot_data, keyed by user id, rather than user_data).
    context.bot_data.get("housing_access_pending", {}).pop(target_id, None)
    name = str(context.bot_data.get("housing_access_names", {}).pop(target_id, ""))
    query.answer("✖ У доступі відмовлено")
    query.edit_message_text(
        f"✖ У доступі відмовлено\n\nКористувач: {html.escape(name or str(target_id))}\n"
        f"Telegram ID: <code>{target_id}</code>",
        parse_mode="HTML",
    )
    try:
        context.bot.send_message(
            chat_id=target_id,
            text=i18n.t("housing.access.denied_notice", i18n.get_lang(target_id)),
        )
    except Exception:
        logger.exception("Could not notify user %s about the housing access denial", target_id)


def grant_paid_months(target_id: int, name: str, months: int, resume_filters: bool = True) -> datetime:
    """Opens (or extends) the subscription for `months` and returns the new
    expiry. A subscription still running is extended from its current end,
    so paying early never eats the days already paid for.

    `resume_filters=False` - продовжити, не вмикаючи фільтри (бонус «приведи
    друга» людині, яка знайшла житло й поставила пошуки на паузу)."""
    now = datetime.utcnow()
    base = now
    for row in housing_access_store.list_users():
        if int(row["user_id"]) == int(target_id):
            current = row.get("expires_at")
            if row.get("active") and not row.get("is_trial") and current and current > now:
                base = current
            name = name or str(row.get("display_name") or "")
            break
    # 25.11.2026: подарункові дні («🎁», housing_winback) - не оплачений строк; місяць
    # (бонус запрошувачу, ручна видача) рахуємо від зараз, а не від кінця подарунка.
    try:
        if base != now and housing_pay_store.gift_running(target_id, now):
            base = now
    except Exception:
        logger.exception("Could not check the gift days of %s", target_id)
    expires_at = _add_months(base, months)
    from user_jobs import housing_resume_guard
    housing_resume_guard.after_free_gap(target_id)      # накопичене за час без тарифу разом не шлемо
    housing_access_store.grant_access(target_id, name, expires_at=expires_at)
    if resume_filters:
        # Switches back on any filters left paused from before 27.09.2026, when
        # an expired trial still paused them. A no-op for everyone else, since
        # expiry no longer touches the filters (see _downgrade_to_free).
        _set_all_filters_active_for_user(target_id, True)
        # Заплатив сам - пошуки знову йдуть, позначка «знайшов житло» знята.
        housing_pay_store.clear_found(target_id)
    return expires_at


def _finalize_access_grant(update: Update, context: CallbackContext) -> None:
    """Handles the `housing:access_months:{user_id}:{months}` tap from either
    a fresh request (_resolve_access_request) or a manual/renewal grant
    (start_access_add_flow's name step, or the renew shortcut)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != ADMIN_ID:
        return
    try:
        parts = query.data.split(":")
        target_id = int(parts[2])
        months = int(parts[3])
    except (IndexError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    context.bot_data.get("housing_access_pending", {}).pop(target_id, None)
    name = str(context.bot_data.get("housing_access_names", {}).pop(target_id, ""))
    expires_at = grant_paid_months(target_id, name, months)
    expires_str = expires_at.strftime("%d.%m.%Y")
    query.answer("✅ Доступ надано")
    query.edit_message_text(
        f"✅ Доступ надано на {months} міс. (до {expires_str})\n\n"
        f"Користувач: {html.escape(name or str(target_id))}\n"
        f"Telegram ID: <code>{target_id}</code>",
        parse_mode="HTML",
    )
    _notify_user_access_granted(context.bot, target_id, expires_at)


def start_access_add_flow(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    context.user_data["housing_access_admin"] = {"step": "user_id"}
    text = "👤 <b>Додати доступ користувачу</b>\n\nНадішліть Telegram ID користувача."
    if edit and update.callback_query:
        update.callback_query.edit_message_text(text, parse_mode="HTML")
    else:
        update.effective_message.reply_text(text, parse_mode="HTML")


def _access_users_shown() -> tuple:
    """Everyone with an active subscription, plus the ACCESS_LIST_PAUSED_SHOWN
    whose subscription or trial ended most recently - and how many were left
    out. Those rows are never deleted (see `_downgrade_to_free`), so listing
    all of them would soon outgrow a single Telegram message and its keyboard."""
    users = housing_access_store.list_users()
    active = [u for u in users if u.get("active")]
    paused = sorted(
        (u for u in users if not u.get("active")),
        key=lambda u: u.get("updated_at") or datetime.min,
        reverse=True,
    )
    return active + paused[:ACCESS_LIST_PAUSED_SHOWN], max(0, len(paused) - ACCESS_LIST_PAUSED_SHOWN)


def _render_access_users() -> str:
    users, hidden = _access_users_shown()
    lines = ["👥 <b>Доступ до моніторингу житла</b>", ""]
    if not users:
        lines.append("Окремо доданих користувачів поки немає.")
    for item in users:
        mark = "✅" if item.get("active") else "⏸"
        trial_mark = " 🎁" if item.get("is_trial") else ""
        name = html.escape(str(item.get("display_name") or "без назви"))
        lines.append(f"{mark} {int(item['user_id'])} · {name}{trial_mark}")
    if hidden:
        lines.append(f"… і ще {hidden} на безкоштовному рівні")
    return "\n".join(lines)


def _access_users_keyboard() -> InlineKeyboardMarkup:
    """Кнопка 🗑 на кожного користувача — раніше цей екран був лише списком
    без жодної дії над записом, і прибрати чийсь доступ можна було тільки
    вручну в базі."""
    rows = []
    for item in _access_users_shown()[0]:
        target_id = int(item["user_id"])
        name = str(item.get("display_name") or "без назви")[:30]
        rows.append([InlineKeyboardButton(
            f"🗑 {target_id} · {name}", callback_data=f"housing:access_delete:{target_id}",
        )])
    rows.append([InlineKeyboardButton(BTN_ADMIN_ACCESS_ADD, callback_data="housing:access_add")])
    rows.append([InlineKeyboardButton("⬅ До адмінки", callback_data="housing:admin")])
    return InlineKeyboardMarkup(rows)


def show_access_users(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    keyboard = _access_users_keyboard()
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(
                _render_access_users(), parse_mode="HTML", reply_markup=keyboard
            )
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(
            _render_access_users(), parse_mode="HTML", reply_markup=keyboard
        )


def start_access_delete_flow(update: Update, context: CallbackContext, target_id: int) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != ADMIN_ID:
        return
    query.answer()
    query.edit_message_text(
        f"🗑 Прибрати доступ для Telegram ID <code>{target_id}</code>?\n\n"
        "Разом із доступом видаляться і всі його фільтри по всіх джерелах — "
        "інакше сповіщення й далі надходили б за старими фільтрами. "
        "Це не можна скасувати.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑 Так, прибрати", callback_data=f"housing:access_delete_confirm:{target_id}"),
            InlineKeyboardButton(BTN_CANCEL, callback_data="housing:access_list"),
        ]]),
    )


def _delete_all_filters_for_user(user_id: int) -> int:
    """Прибирає геть усі фільтри людини по кожному джерелу.

    Розсилка сповіщень (`check_job` кожного джерела) не звіряється зі списком
    доступу — вона просто бере всі активні фільтри й шле по них. Тож саме
    лише видалення з `housing_access_store` нічого не змінило б: старі
    фільтри лишались би активними, і повідомлення й далі надходили б.
    """
    removed = 0
    for item in _all_immowelt_filters():
        if int(item.get("user_id") or 0) != int(user_id):
            continue
        filter_id = _filter_id(item)
        if filter_id is None:
            continue
        try:
            _request("DELETE", f"/api/housing/filters/{filter_id}")
            removed += 1
        except Exception:
            logger.exception("Could not delete Immowelt filter %s while revoking access", filter_id)

    propot_filters = propotsdam_store.list_filters(user_id=user_id)
    for filt in propot_filters:
        if propotsdam_store.delete_filter(int(filt["filter_id"]), user_id=user_id):
            removed += 1
    if propot_filters:
        _sync_propot_filters()

    for store in (semmelhaack_store, schoba_store, regiomakler_store, kleinanzeigen_store,
                  locals_store, karlmarx_store, vonovia_store, immoscout_store, inberlin_store, ohnemakler_store):
        for filt in store.list_filters(user_id=user_id):
            if store.delete_filter(int(filt["filter_id"]), user_id=user_id):
                removed += 1
    return removed


def _set_all_filters_active_for_user(user_id: int, active: bool) -> int:
    """Toggles every filter a person owns across all sources without
    deleting anything - unlike `_delete_all_filters_for_user`, this is
    reversible. Used to resume monitoring when access is granted (see
    `_finalize_access_grant`) for filters an expired trial paused back when
    expiry still did that.
    """
    changed = 0
    for item in _all_immowelt_filters():
        if int(item.get("user_id") or 0) != int(user_id):
            continue
        filter_id = _filter_id(item)
        if filter_id is None:
            continue
        try:
            _request("PATCH", f"/api/housing/filters/{filter_id}/active", json={"active": active})
            changed += 1
        except Exception:
            logger.exception("Could not toggle Immowelt filter %s while pausing/resuming access", filter_id)

    propot_filters = propotsdam_store.list_filters(user_id=user_id)
    for filt in propot_filters:
        _resume_guard("propotsdam", int(filt["filter_id"]), active, user_id)
        if propotsdam_store.set_filter_active(int(filt["filter_id"]), active, user_id=user_id):
            changed += 1
    if propot_filters:
        _sync_propot_filters()

    for source, store in (("semmelhaack", semmelhaack_store), ("schoba", schoba_store),
                          ("regiomakler", regiomakler_store), ("kleinanzeigen", kleinanzeigen_store),
                          ("locals", locals_store), ("karlmarx", karlmarx_store), ("vonovia", vonovia_store),
                          ("immoscout", immoscout_store), ("inberlin", inberlin_store), ("ohnemakler", ohnemakler_store)):
        for filt in store.list_filters(user_id=user_id):
            _resume_guard(source, int(filt["filter_id"]), active, user_id)
            if store.set_filter_active(int(filt["filter_id"]), active, user_id=user_id):
                changed += 1
    return changed


def _resume_guard(source: str, filter_id: int, active: bool, user_id: int) -> None:
    """25.11.2026: пауза дольше суток - при включении накопленное не шлём
    (housing_resume_guard); на паузе - запоминаем, когда она началась."""
    from user_jobs import housing_resume_guard

    if active:
        housing_resume_guard.before_activate(source, filter_id, user_id)
    else:
        housing_resume_guard.note_paused(source, filter_id, user_id)


def confirm_access_delete(update: Update, context: CallbackContext, target_id: int) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != ADMIN_ID:
        return
    ok = housing_access_store.revoke_access(target_id)
    removed = _delete_all_filters_for_user(target_id)
    if ok or removed:
        suffix = f" Видалено фільтрів: {removed}." if removed else ""
        query.answer(f"Доступ прибрано.{suffix}")
        _notify_user_access_revoked(context.bot, target_id)
    else:
        query.answer("Користувача вже немає в списку.")
    show_access_users(update, context, edit=True)


def _start_access_renewal(update: Update, context: CallbackContext) -> None:
    """Admin-side shortcut from the "user wants to renew" notice - skips
    retyping the Telegram ID and straight into the months picker."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or int(user.id) != ADMIN_ID:
        return
    try:
        target_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    query.answer()
    existing_name = ""
    for row in housing_access_store.list_users():
        if int(row["user_id"]) == target_id:
            existing_name = str(row.get("display_name") or "")
            break
    context.bot_data.setdefault("housing_access_names", {})[target_id] = existing_name
    query.edit_message_text(
        f"На скільки місяців продовжити доступ?\n\nКористувач: {html.escape(existing_name or str(target_id))}\n"
        f"Telegram ID: <code>{target_id}</code>",
        parse_mode="HTML",
        reply_markup=_access_months_keyboard(target_id),
    )


def _handle_access_continue(update: Update, context: CallbackContext) -> None:
    """The user tapped "✅ Продовжити підписку" on the 3-day expiry warning."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    try:
        target_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    if int(user.id) != target_id:
        query.answer()
        return
    if housing_payment.enabled():
        housing_payment.show_months(update, context)
        return
    lang = i18n.get_lang(user.id)
    query.answer(i18n.t("housing.access.continue_toast", lang))
    query.edit_message_text(i18n.t("housing.access.continue_text", lang))
    if not ADMIN_ID:
        return
    name = _display_name(user)
    context.bot_data.setdefault("housing_access_names", {})[target_id] = name
    try:
        context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                "🔄 <b>Користувач хоче продовжити підписку</b>\n\n"
                f"Користувач: {html.escape(name)}\n"
                f"Telegram ID: <code>{target_id}</code>"
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Продовжити зараз", callback_data=f"housing:access_renew:{target_id}"),
            ]]),
        )
    except Exception:
        logger.exception("Could not notify admin about a renewal request from user %s", target_id)


def _handle_access_stop(update: Update, context: CallbackContext) -> None:
    """The user tapped "❌ Не продовжувати" on the 3-day expiry warning.

    Access is NOT closed here - it stays open for the remaining days the
    person already paid for and pauses itself automatically on the actual
    expiry date, same as if they'd never answered the warning at all (see
    check_access_expiry's list_expired() pass). This just turns off the
    "do you want to continue" question and confirms what's coming.
    """
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    try:
        target_id = int(query.data.split(":")[2])
    except (IndexError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    if int(user.id) != target_id:
        query.answer()
        return
    query.answer()
    query.edit_message_text(i18n.t(
        "housing.access.stop_text", i18n.get_lang(user.id), hours=housing_tier.free_delay_hours(),
    ))


# Хто відкрив розділ і за стільки часу не створив жодного фільтра, отримує
# одне нагадування. Перші візити почали записувати лише 27.09.2026 — давніших
# не чіпаємо, щоб не писати людям, які заходили місяць тому.
NO_FILTER_NUDGE_AFTER = timedelta(hours=3)
NO_FILTER_NUDGE_NOT_BEFORE = datetime(2026, 9, 27)
# Опитування — через два тижні після першого фільтра, один раз.
SURVEY_AFTER = timedelta(days=14)
SURVEY_OPTIONS = ("found", "fine", "few", "mismatch", "price", "hard")
# «Незручно / незрозуміло» саме по собі нічого не каже - двічі поспіль (Юлія
# 12.10, Ігор 25.10) доводилося гадати. Тому одразу питаємо, що саме.
SURVEY_HARD_DETAILS = ("night", "many", "prices", "filters", "other")


def _survey_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t(f"housing.survey.opt.{code}", lang), callback_data=f"housing:survey:{code}")]
        for code in SURVEY_OPTIONS
    ])


def housing_followups_job(context) -> None:
    """Every half hour: the one-off nudge and the two-week survey."""
    bot = context.bot
    for user_id in housing_journey_store.list_due_no_filter_nudges(
        NO_FILTER_NUDGE_AFTER, NO_FILTER_NUDGE_NOT_BEFORE,
    ):
        if user_id != ADMIN_ID and not user_filters(user_id):
            lang = i18n.get_lang(user_id)
            try:
                bot.send_message(
                    chat_id=user_id,
                    text=i18n.t("housing.nudge.no_filter", lang),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(i18n.t("housing.btn.self_add", lang), callback_data="housing:self_add"),
                    ]]),
                )
            except Exception:
                logger.exception("Could not send the no-filter nudge to %s", user_id)
        elif user_id != ADMIN_ID:
            # Filters made before first visits were recorded: count this as
            # the start, so the survey still comes two weeks from now.
            housing_journey_store.mark_first_filter(user_id)
        housing_journey_store.mark_no_filter_nudge_sent(user_id)

    for user_id in housing_journey_store.list_due_surveys(SURVEY_AFTER):
        if user_id != ADMIN_ID:
            lang = i18n.get_lang(user_id)
            try:
                bot.send_message(
                    chat_id=user_id, text=i18n.t("housing.survey.question", lang),
                    reply_markup=_survey_keyboard(lang),
                )
            except Exception:
                logger.exception("Could not send the survey to %s", user_id)
        housing_journey_store.mark_survey_sent(user_id)


def _survey_write_keyboard(lang: str, negative: bool = False) -> Optional[InlineKeyboardMarkup]:
    keyboard = None
    if ADMIN_ID:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(i18n.t("housing.survey.btn_write", lang), url=f"tg://user?id={ADMIN_ID}"),
        ]])
    # После отрицательного ответа - «✍️ Написати докладніше» (housing_pay_survey).
    return housing_pay_survey.extend_keyboard(keyboard, lang) if negative else keyboard


def _survey_quiet(source: str, code: str, negative: bool) -> bool:
    """23.12.2026: ответ на опрос — для сведения: не сразу, а строкой «за неделю» (QUIET_RULES=0 — сразу, как было)."""
    try:
        from user_jobs import evening_quiet

        return evening_quiet.info_instead_of_message(source, f"Опрос: {code}", code=code, negative=bool(negative))
    except Exception:
        logger.exception("Could not note the survey answer quietly")
        return False


def _answer_survey_hard(update: Update, context: CallbackContext, detail: str) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or detail not in SURVEY_HARD_DETAILS:
        if query:
            query.answer()
        return
    lang = i18n.get_lang(user.id)
    if not housing_journey_store.save_survey_detail(int(user.id), "hard", detail):
        query.answer(i18n.t("housing.survey.already", lang))
        return
    query.answer()
    text_key = "housing.survey.hard.thanks_other" if detail == "other" else "housing.survey.thanks"
    query.edit_message_text(i18n.t(text_key, lang), reply_markup=_survey_write_keyboard(lang, negative=True))
    if ADMIN_ID and not _survey_quiet("survey_detail", detail, True):
        try:
            context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"📝 <b>Опитування, уточнення</b>: {html.escape(i18n.t(f'housing.survey.hard.opt.{detail}', 'uk'))}\n"
                    f"👤 {html.escape(_display_name(user))} · <code>{int(user.id)}</code>"
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💌 Написати", url=f"tg://user?id={int(user.id)}"),
                    _admin_filters_button(user.id),
                ]]),
            )
        except Exception:
            logger.exception("Could not forward a survey detail from %s", user.id)


def _answer_survey(update: Update, context: CallbackContext, code: str) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or code not in SURVEY_OPTIONS:
        if query:
            query.answer()
        return
    lang = i18n.get_lang(user.id)
    if not housing_journey_store.save_survey_answer(int(user.id), code):
        query.answer(i18n.t("housing.survey.already", lang))
        return
    query.answer()
    if code == "hard":
        query.edit_message_text(
            i18n.t("housing.survey.hard.question", lang),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    i18n.t(f"housing.survey.hard.opt.{detail}", lang), callback_data=f"housing:survey_hard:{detail}",
                )]
                for detail in SURVEY_HARD_DETAILS
            ] + ([housing_pay_survey.button_row(lang)] if housing_pay_survey.enabled() else [])),
        )
    else:
        query.edit_message_text(
            i18n.t("housing.survey.thanks", lang),
            reply_markup=_survey_write_keyboard(lang, negative=housing_pay_survey.is_negative(code)),
        )
    if ADMIN_ID and not _survey_quiet("survey", code, code in ("price", "mismatch") or housing_pay_survey.is_negative(code)):
        tier = "💎 платний" if housing_tier.is_premium(user.id) else "🆓 безкоштовний"
        try:
            context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"📝 <b>Опитування</b>: {html.escape(i18n.t(f'housing.survey.opt.{code}', 'uk'))}\n"
                    f"👤 {html.escape(_display_name(user))} · <code>{int(user.id)}</code> · {tier}"
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💌 Написати", url=f"tg://user?id={int(user.id)}"),
                    _admin_filters_button(user.id),
                ]]),
            )
        except Exception:
            logger.exception("Could not forward a survey answer from %s", user.id)


def check_access_expiry(context) -> None:
    """Daily job. Paid and trial are handled in separate passes because
    they are warned on different schedules and told different things:
    - paid: warns EXPIRY_WARNING_DAYS before expiry, then pauses monitoring
      once the date passes.
    - trial: warns TRIAL_WARNING_DAYS before expiry to nudge a request for
      full access, then pauses monitoring once it runs out.
    Either way the filters are kept (`_pause_access`), never deleted.
    """
    bot = context.bot
    # The 1-day access given while a receipt is checked ends quietly with its
    # own message, not as "your subscription ended" below.
    housing_payment.expire_provisional(bot)
    # Подарочные дни («🎁 миттєві», housing_winback) кончаются так же тихо.
    housing_winback.expire_gifts(bot)
    for row in housing_access_store.list_expiring_soon(within_days=EXPIRY_WARNING_DAYS, trial=False):
        target_id = int(row["user_id"])
        name = str(row.get("display_name") or "")
        expires_at = row.get("expires_at")
        expires_str = expires_at.strftime("%d.%m.%Y") if expires_at else "?"
        expiry_lang = i18n.get_lang(target_id)
        try:
            # Личный отчёт + три пакета (housing_pay_report); None - прежний текст.
            report = housing_pay_report.warning_message(target_id, expires_at) if expires_at else None
            if report:
                bot.send_message(chat_id=target_id, text=report[0], parse_mode="HTML", reply_markup=report[1])
            else:
                bot.send_message(
                    chat_id=target_id,
                    text=i18n.t("housing.access.expiry_warning", expiry_lang),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(i18n.t("housing.access.btn.continue", expiry_lang), callback_data=f"housing:access_continue:{target_id}"),
                        InlineKeyboardButton(i18n.t("housing.access.btn.stop", expiry_lang), callback_data=f"housing:access_stop:{target_id}"),
                    ]]),
                )
        except Exception:
            logger.exception("Could not send the expiry warning to user %s", target_id)
        # 01.12.2026: адміну окремого повідомлення нема - рядок у вечірньому зведенні (housing_leave.access_lines).
        housing_leave.record(target_id, housing_leave.ACCESS_EXPIRING, had_filters=False)
        housing_access_store.mark_notice_sent(target_id)

    for row in housing_access_store.list_expiring_soon(within_days=TRIAL_WARNING_DAYS, trial=True):
        target_id = int(row["user_id"])
        trial_lang = i18n.get_lang(target_id)
        try:
            bot.send_message(
                chat_id=target_id,
                text=i18n.t(
                    "housing.trial.warning", trial_lang, days=TRIAL_WARNING_DAYS,
                    hours=housing_tier.free_delay_hours(), price=housing_tier.PREMIUM_PRICE_EUR,
                ),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(i18n.t("housing.btn.request_access", trial_lang), callback_data="housing:access_request"),
                ]]),
            )
        except Exception:
            logger.exception("Could not send the trial expiry warning to user %s", target_id)
        housing_access_store.mark_notice_sent(target_id)

    for row in housing_access_store.list_expired(trial=False):
        _downgrade_to_free(bot, int(row["user_id"]), trial=False)

    for row in housing_access_store.list_expired(trial=True):
        _downgrade_to_free(bot, int(row["user_id"]), trial=True)


def start_admin_add_flow(update: Update, context: CallbackContext, edit: bool = False) -> None:
    """Єдиний вхід для адміна: раніше Immowelt і ProPotsdam додавались двома
    різними кнопками з двома різними майстрами — тепер один майстер, той
    самий, що й самообслуговування, лише перший крок питає «для кого», а не
    «для себе»."""
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    context.user_data["housing_admin"] = {
        "mode": "multi", "step": "admin_target_user_id", "sources_selected": list(AVAILABLE_SOURCE_KEYS),
        "coops_selected": list(COOP_KEYS),
    }
    text = "➕ <b>Додати користувача</b>\n\nНадішліть Telegram ID користувача."
    if edit and update.callback_query:
        update.callback_query.edit_message_text(text, parse_mode="HTML")
    else:
        update.effective_message.reply_text(text, parse_mode="HTML")


def _broadcast_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Надіслати", callback_data="housing:broadcast_send")],
        [InlineKeyboardButton("✅ Надіслати + кнопка «⚡ Отримувати одразу»", callback_data="housing:broadcast_send_buy")],
        [InlineKeyboardButton(BTN_CANCEL, callback_data="housing:broadcast_cancel")],
    ])


def start_broadcast_flow(update: Update, context: CallbackContext, edit: bool = False) -> None:
    """Admin-only: a message sent here goes out to every subscribed private
    user (user_settings_store.list_subscribed_user_ids) - separate state key
    from `housing_admin` so it can't collide with the add-user wizard."""
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    context.user_data["housing_broadcast"] = {"step": "text"}
    count = len(user_settings_store.list_subscribed_user_ids())
    text = (
        f"📢 <b>Розсилка новин</b>\n\nОтримають: <b>{count}</b> користувачів.\n\n"
        "Надішліть текст повідомлення (підтримується HTML-розмітка Telegram: "
        "<code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, <code>&lt;a href=...&gt;</code>)."
    )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(BTN_CANCEL, callback_data="housing:broadcast_cancel")]])
    if edit and update.callback_query:
        update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def _send_broadcast(context: CallbackContext, text: str, buy_button: bool = False) -> Dict[str, int]:
    """`buy_button` — під текстом кнопка платної підписки мовою отримувача;
    тим, хто вже платить, її не показуємо."""
    sent = 0
    failed = 0
    for user_id in user_settings_store.list_subscribed_user_ids():
        markup = None
        if buy_button and not housing_tier.is_premium(user_id):
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                i18n.t("housing.btn.request_access", i18n.get_lang(user_id)), callback_data="housing:access_request",
            )]])
        try:
            context.bot.send_message(
                chat_id=user_id, text=text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.warning("Broadcast to %s failed", user_id, exc_info=True)
        time.sleep(0.05)
    return {"sent": sent, "failed": failed}


def _immowelt_district_keyboard(selected=None, lang: str = "uk") -> InlineKeyboardMarkup:
    selected = set(selected or [])
    rows = []
    for district in IMMOWELT_DISTRICTS:
        mark = "✅" if district in selected else "☐"
        rows.append([InlineKeyboardButton(
            f"{mark} {district}", callback_data=f"housing:imm_district:{district}"
        )])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.done", lang), callback_data="housing:imm_district_done")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.all_districts", lang), callback_data="housing:imm_district_all")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:imm_cancel")])
    return InlineKeyboardMarkup(rows)


def _immowelt_district_text(selected=None, lang: str = "uk") -> str:
    selected = selected or []
    suffix = ", ".join(selected) if selected else i18n.t("housing.describe.all_districts", lang)
    return i18n.t("housing.district.text", lang, title=i18n.t("housing.district.title_immowelt", lang), selection=html.escape(suffix))



def _preview_text(criteria: Dict[str, object], preview: Dict[str, object], lang: str = "uk") -> str:
    lines = [
        i18n.t("housing.preview.title", lang),
        "",
        i18n.t("housing.preview.criteria_line", lang, criteria=_describe_criteria(criteria, lang)),
        "",
    ]
    if not preview:
        lines.append(i18n.t("housing.preview.no_connection", lang))
        return "\n".join(lines)
    match_count = int(preview.get("match_count") or 0)
    catalog_size = int(preview.get("catalog_size") or 0)
    if not catalog_size:
        lines.append(i18n.t("housing.preview.catalog_empty", lang))
    elif not match_count:
        lines.append(i18n.t("housing.preview.no_matches", lang, catalog_size=catalog_size))
    else:
        lines.append(i18n.t("housing.preview.matches_found", lang, match_count=match_count, catalog_size=catalog_size))
        for item in preview.get("matches") or []:
            title_text = html.escape(str(item.get("title") or "Wohnung"))
            details = []
            if item.get("price_eur"):
                details.append(f"{int(item['price_eur'])} €")
            if item.get("rooms"):
                details.append(f"{item['rooms']:g}{i18n.t('housing.unit.rooms', lang)}")
            if item.get("area_m2"):
                details.append(f"{item['area_m2']:g}{i18n.t('housing.unit.m2', lang)}")
            suffix = f" — {' · '.join(details)}" if details else ""
            lines.append(f"• <a href=\"{html.escape(str(item.get('url')))}\">{title_text}</a>{suffix}")
        lines.append("")
        lines.append(i18n.t("housing.preview.new_listings_note", lang))
    return "\n".join(lines)


def _preview_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(i18n.t("housing.btn.save_filter", lang), callback_data="housing:imm_save")],
        [InlineKeyboardButton(i18n.t("housing.btn.back_fix_criteria", lang), callback_data="housing:imm_back")],
        [InlineKeyboardButton(BTN_CANCEL, callback_data="housing:imm_cancel")],
    ])


def _district_keyboard(selected=None, lang: str = "uk") -> InlineKeyboardMarkup:
    selected = set(selected or [])
    rows = []
    for district in PROPOT_DISTRICTS:
        mark = "✅" if district in selected else "☐"
        rows.append([InlineKeyboardButton(f"{mark} {district}", callback_data=f"housing:propot_district:{district}")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.done", lang), callback_data="housing:propot_district_done")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.all_districts", lang), callback_data="housing:propot_district_all")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:propot_cancel")])
    return InlineKeyboardMarkup(rows)


def _district_text(selected=None, lang: str = "uk") -> str:
    selected = selected or []
    suffix = ", ".join(selected) if selected else i18n.t("housing.describe.all_districts", lang)
    return i18n.t("housing.district.text", lang, title=i18n.t("housing.district.title_propot", lang), selection=html.escape(suffix))


COOP_KEYS = [coop["key"] for coop in coop_watchdog.COOPERATIVES]


def _sources_keyboard(selected, lang: str = "uk", coops=None) -> InlineKeyboardMarkup:
    """Площадки, а за ними кооперативи — один фільтр охоплює і те, і те.

    `coops=None` — кооперативів у цьому кроці немає (старі майстри однієї площадки).
    """
    selected = set(selected or [])
    rows = []
    for spec in AVAILABLE_SOURCES:
        mark = "✅" if spec["key"] in selected else "☐"
        rows.append([InlineKeyboardButton(
            f"{mark} {spec['icon']} {spec['label']}", callback_data=f"housing:src:{spec['key']}"
        )])
    if coops is not None:
        chosen = set(coops)
        for coop in coop_watchdog.COOPERATIVES:
            mark = "✅" if coop["key"] in chosen else "☐"
            rows.append([InlineKeyboardButton(
                f"{mark} {SOURCE_ICON.get(coop['key'], '🏘')} {coop['label']}",
                callback_data=f"housing:src:{coop['key']}",
            )])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.next", lang), callback_data="housing:src_done")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:src_cancel")])
    return InlineKeyboardMarkup(rows)


def _sources_text(selected, lang: str = "uk", coops=None) -> str:
    selected = list(selected or []) + list(coops or [])
    names = (
        ", ".join(SOURCE_LABEL.get(key, key) for key in selected) if selected
        else i18n.t("housing.sources.none_selected", lang)
    )
    text = i18n.t("housing.sources.text", lang, selection=html.escape(names))
    if coops is not None:
        text += "\n\n" + i18n.t("housing.sources.coops_note", lang)
    return text


def _sources_screen(state: dict, lang: str = "uk"):
    """Текст і кнопки кроку «де шукати» за станом майстра."""
    coops = state.get("coops_selected")
    selected = state.get("sources_selected")
    return _sources_text(selected, lang, coops), _sources_keyboard(selected, lang, coops)


def _new_search_state(user_id: int, **extra) -> dict:
    """Стан майстра нового фільтра: усі площадки й усі кооперативи відмічені."""
    return {
        "step": "sources", "user_id": int(user_id),
        "sources_selected": list(AVAILABLE_SOURCE_KEYS), "coops_selected": list(COOP_KEYS),
        **extra,
    }


def start_self_add_flow(update: Update, context: CallbackContext, edit: bool = False) -> None:
    """Один вхід для всіх порталів: спершу питає ГДЕ шукати, а не заводить окремий
    майстер на кожне джерело — раніше Immowelt і ProPotsdam треба було додавати
    двома різними кнопками, не підозрюючи навіть, що це той самий пошук."""
    user = update.effective_user
    if not user or not is_allowed(user.id):
        return
    # З 27.10.2026 - картка фільтра (housing_card) замість покрокового майстра.
    from user_handlers import housing_card
    housing_card.start_new(update, context, edit=edit)


def _item_source(item: Dict[str, object]) -> str:
    """Джерело фільтра: довіряємо явному полю, а не вгадуємо його з набору ключів.

    Immowelt-записи від receiver теж носять `districts` (критерії фільтра),
    тож стара перевірка `"districts" in item` плутала будь-який Immowelt-
    фільтр із ProPotsdam, щойно в нього з'являлись критерії — пауза чи
    редагування йшли не в ту таблицю і тихо нічого не змінювали.
    """
    source = item.get("source")
    if source:
        return str(source)
    return "propotsdam" if "districts" in item else "immowelt"


SOURCE_ICON = {
    "immowelt": "🏠", "propotsdam": "🏢", "semmelhaack": "🏘", "schoba": "🏡",
    "regiomakler": "🤝", "kleinanzeigen": "📋", "locals": "🔑", "karlmarx": "🧱",
    "vonovia": "🏬", "immoscout": "🔵", "inberlin": "🏛", "ohnemakler": "🔑",
    "gewoba": "🏗", "wbg1903": "🏚", "wbg_daheim": "🛖",
}
SOURCE_LABEL = {
    "immowelt": "Immowelt", "propotsdam": "ProPotsdam", "semmelhaack": "SEMMELHAACK",
    "schoba": "SCHOBA", "regiomakler": "ImmoTeam/alpha", "kleinanzeigen": "Kleinanzeigen",
    "locals": "locals®", "karlmarx": "Karl Marx", "vonovia": "Vonovia",
    "immoscout": "ImmoScout24",
    "inberlin": "inberlinwohnen",
    "ohnemakler": "ohne-makler.net",
    "wggesucht": "WG-Gesucht",
    "all": "усі джерела",
    # Labels come straight from coop_watchdog.COOPERATIVES - one source of
    # truth for the human-readable name of each cooperative.
    **{coop["key"]: coop["label"] for coop in coop_watchdog.COOPERATIVES},
}


def _item_criteria_summary(item: Dict[str, object], source: str, lang: str = "uk") -> str:
    """Стислий опис умов фільтра для кнопки.

    Назва каже лише «чий це пошук» («Пошук Артема»), а не «який» — двоє
    фільтрів на одну людину виглядали в списку однаково, поки не відкриєш
    кожен окремо. ProPotsdam зберігає район рядком через кому й ціну як
    «загальну оренду» під іншою назвою поля — приводимо до одного вигляду,
    яким уже вміє оперувати `_describe_criteria`.
    """
    if source == "propotsdam":
        districts = [d for d in str(item.get("districts") or "").split(",") if d]
        criteria = {
            "districts": districts,
            # Gesamtmiete порталу — це повна оренда, тож і показуємо її як повну.
            "min_price_warm_eur": item.get("min_total_rent_eur"),
            "max_price_warm_eur": item.get("max_total_rent_eur"),
            "min_rooms": item.get("min_rooms"),
            "max_rooms": item.get("max_rooms"),
            "min_area_m2": item.get("min_area_m2"),
            "max_area_m2": item.get("max_area_m2"),
        }
    elif source == "immoscout":
        criteria = {**item, "districts": [d for d in str(item.get("districts") or "").split(",") if d]}
    else:
        criteria = item
    # _describe_criteria готує текст для HTML-повідомлення; кнопки HTML не
    # розбирають, тож &, < і подібне мають лишитися як є, а не як сутності.
    summary = html.unescape(_describe_criteria(criteria, lang))
    if len(summary) > 40:
        summary = summary[:39].rstrip(" ,·") + "…"
    return summary


_SOURCE_ORDER = housing_search_grouping.SOURCE_ORDER

# ── «Мої фільтри»: один фільтр людини — один пошук ────────────────────────────
#
# Майстер заводить окремий запис у сховищі кожної площадки, і раніше список
# показував їх окремими картками (дев'ять на один пошук) або вгадував групу за
# збігом кімнат/площі, що часто не вдавалося. Тепер майстер зберігає сам пошук
# (`housing_search_store`): умови, як людина їх обрала, і перелік записів
# площадок під ним. Редагування — це той самий майстер від початку, видалення
# прибирає всі записи пошуку разом.

_SEARCH_LOCK = threading.Lock()
# Telegram не прийме повідомлення, довше за 4096 символів.
_SELF_MANAGE_TEXT_LIMIT = 3900


def _search_criteria_from_state(state: dict) -> Dict[str, object]:
    criteria: Dict[str, object] = {"districts": list(state.get("districts_selected") or [])}
    for key in (
        "min_rooms", "max_rooms", "min_area_m2", "max_area_m2",
        "min_price_eur", "max_price_eur", "min_price_warm_eur", "max_price_warm_eur",
    ):
        criteria[key] = state.get(key)
    criteria["property_types"] = list(normalize_property_types(state.get("property_types_selected")))
    return criteria


def _search_card(number: int, criteria: Dict[str, object], sources, coops, lang: str = "uk",
                 paused: bool = False) -> str:
    """Картка фільтра: усе, що людина обрала, по рядку на умову."""
    any_value = i18n.t("housing.search.any", lang)
    eur = i18n.t("housing.unit.eur", lang)

    def span(low_key: str, high_key: str, unit: str, is_int: bool = False) -> str:
        return _describe_range(
            criteria.get(low_key), criteria.get(high_key), unit=unit, is_int=is_int, lang=lang,
        ) or any_value

    districts = [str(item) for item in (criteria.get("districts") or [])]
    ordered = [source for source in _SOURCE_ORDER if source in set(sources)]
    coop_labels = [coop["label"] for coop in coop_watchdog.COOPERATIVES if coop["key"] in set(coops or [])]
    title = i18n.t("housing.search.card_title", lang, n=number)
    if paused:
        title += " " + i18n.t("housing.search.paused", lang)
    lines = [
        title,
        i18n.t("housing.search.districts", lang, value=html.escape(
            ", ".join(districts) if districts else i18n.t("housing.describe.all_districts", lang)
        )),
        i18n.t("housing.search.rooms", lang, value=html.escape(span("min_rooms", "max_rooms", i18n.t("housing.unit.rooms", lang)))),
        i18n.t("housing.search.area", lang, value=html.escape(span("min_area_m2", "max_area_m2", i18n.t("housing.unit.m2", lang)))),
        i18n.t("housing.search.price_cold", lang, value=html.escape(span("min_price_eur", "max_price_eur", eur, True))),
        i18n.t("housing.search.price_warm", lang, value=html.escape(span("min_price_warm_eur", "max_price_warm_eur", eur, True))),
        i18n.t("housing.search.sources", lang, count=len(ordered), value=html.escape(
            ", ".join(SOURCE_LABEL.get(source, source) for source in ordered)
        )),
        i18n.t("housing.search.coops", lang, value=html.escape(
            ", ".join(coop_labels) if coop_labels else i18n.t("housing.search.coops_none", lang)
        )),
    ]
    property_types = normalize_property_types(criteria.get("property_types"))
    if property_types:
        lines.insert(6, i18n.t("housing.search.property_types", lang, value=", ".join(
            i18n.t(f"housing.ptype.{key}", lang) for key in property_types
        )))
    note = _unbounded_note(criteria, lang)
    if note:
        lines.append(note)
    return "\n".join(lines)


def _sync_coop_subscriptions(user_id: int) -> None:
    """Підписки на кооперативи — це сума кооперативів усіх фільтрів людини."""
    try:
        wanted = {key for search in housing_search_store.list_for_user(user_id) for key in search["coops"]}
        current = _coop_subscription_state(user_id)
        for coop in coop_watchdog.COOPERATIVES:
            key = coop["key"]
            if key in wanted and not current.get(key):
                coop_watchdog_store.create_filter(int(user_id), key, coop["label"])
            elif key not in wanted and current.get(key):
                coop_watchdog_store.set_filter_active(int(user_id), key, False)
    except Exception:
        logger.exception("Could not sync cooperative subscriptions of %s", user_id)


def user_searches(user_id: int, items: Optional[list] = None) -> list:
    """Фільтри людини як пошуки, кожен зі своїми записами площадок (`items`).

    Записи без пошуку (заведені до 12.10.2026 або іншим шляхом) тут же
    розкладаються по пошуках і зберігаються — див. housing_search_grouping.
    Пошук, жодного запису якого зараз не видно (приймач Immowelt недоступний
    або записи вже видалено), не показуємо, але й не видаляємо.
    """
    user_id = int(user_id)
    items = manageable_filters(user_id) if items is None else items
    for item in items:
        item["source"] = _item_source(item)
    with _SEARCH_LOCK:
        searches = housing_search_store.list_for_user(user_id)
        claimed = {member for search in searches for member in search["members"]}
        orphans = [item for item in items if housing_search_grouping.item_key(item) not in claimed]
        if orphans:
            created = housing_search_store.local_created_at(user_id)
            groups, attach = housing_search_grouping.cluster_legacy(orphans, created, searches)
            for search_id, item in attach:
                source, filter_id = housing_search_grouping.item_key(item)
                housing_search_store.add_member(search_id, source, filter_id)
            coops = [key for key, on in _coop_subscription_state(user_id).items() if on]
            for group in groups:
                keys = [housing_search_grouping.item_key(item) for item in group]
                housing_search_store.create(
                    user_id, housing_search_grouping.criteria_from_members(group), keys, coops,
                    created_at=min((created[key] for key in keys if key in created), default=None),
                )
            searches = housing_search_store.list_for_user(user_id)
    by_key = {housing_search_grouping.item_key(item): item for item in items}
    result = []
    for search in searches:
        present = [by_key[member] for member in search["members"] if member in by_key]
        if present:
            result.append({**search, "items": present})
    return result


def migrate_legacy_searches_job(context) -> None:
    """Раз після старту: розкласти записи всіх людей по пошуках заздалегідь.

    Так підписки на кооперативи й редагування з першого ж разу бачать усі
    фільтри людини, а не лише ті, що вже відкривали у «Моїх фільтрах».
    """
    user_ids = {int(item.get("user_id") or 0) for item in _all_immowelt_filters()}
    for source in _LOCAL_SOURCE_MODULES:
        user_ids |= {int(item.get("user_id") or 0) for item in _LOCAL_SOURCE_MODULES[source][0].list_filters()}
    user_ids.discard(0)
    for user_id in sorted(user_ids):
        try:
            user_searches(user_id)
        except Exception:
            logger.exception("Could not group the filters of %s into searches", user_id)


def _search_paused(search: dict) -> bool:
    return not any(bool(item.get("active", True)) for item in search["items"])


def _search_sources(search: dict) -> list:
    return [housing_search_grouping.item_key(item)[0] for item in search["items"]]


def _self_manage_text(searches: list, lang: str = "uk") -> str:
    if not searches:
        return i18n.t("housing.selfmanage.text_empty", lang)
    blocks = [i18n.t("housing.selfmanage.text_with_filters", lang)]
    for number, search in enumerate(searches, 1):
        card = _search_card(
            number, search["criteria"], _search_sources(search), search["coops"], lang,
            paused=_search_paused(search),
        )
        if len("\n\n".join(blocks + [card])) > _SELF_MANAGE_TEXT_LIMIT:
            blocks.append(i18n.t("housing.search.more", lang, count=len(searches) - number + 1))
            break
        blocks.append(card)
    return "\n\n".join(blocks)


def _search_buttons(searches: list, prefix: str, lang: str = "uk") -> list:
    rows = []
    for number, search in enumerate(searches, 1):
        search_id = search["search_id"]
        rows.append([
            InlineKeyboardButton(i18n.t("housing.btn.search_edit", lang, n=number), callback_data=f"{prefix}edit:{search_id}"),
            InlineKeyboardButton(i18n.t("housing.btn.search_delete", lang, n=number), callback_data=f"{prefix}del:{search_id}"),
        ])
        if _search_paused(search):
            rows.append([InlineKeyboardButton(
                i18n.t("housing.btn.search_resume", lang, n=number), callback_data=f"{prefix}resume:{search_id}",
            )])
    return rows


def shared_searches(user_id: int) -> list:
    """Общие поиски: у второго аккаунта подписки на двоих (тариф max, HOUSING_TIERS=1) это поиски владельца,
    только для просмотра. Остальным - пусто. Квартиры по ним приходят владельцу."""
    try:
        if not housing_tiers.tiers_on():
            return []
        from user_jobs import housing_guest_store

        owner = housing_guest_store.owner_of(int(user_id))
        return user_searches(int(owner)) if owner else []
    except Exception:  # noqa: BLE001 - общие поиски не должны ломать собственный список
        logger.exception("Could not read the shared searches of %s", user_id)
        return []


def _shared_text(user_id: int, lang: str) -> str:
    shared = shared_searches(user_id)
    if not shared:
        return ""
    from user_handlers import housing_card

    parts = [i18n.t("tier.guest.shared_title", lang)]
    parts += [housing_card.card_text(number, search, lang) for number, search in enumerate(shared[:5], 1)]
    return "\n\n" + "\n\n".join(parts)


def _self_manage_keyboard(user_id: int, lang: str = "uk", searches: Optional[list] = None) -> InlineKeyboardMarkup:
    searches = user_searches(user_id) if searches is None else searches
    rows = _search_buttons(searches, "housing:s:", lang)
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.self_add", lang), callback_data="housing:self_add")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")])
    return InlineKeyboardMarkup(rows)


def _edit_or_reply(update: Update, text: str, keyboard: InlineKeyboardMarkup, edit: bool) -> None:
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def show_self_manage(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or not is_allowed(user.id):
        return
    lang = i18n.get_lang(user.id)
    searches = user_searches(int(user.id))
    shared = _shared_text(int(user.id), lang)
    if len(searches) == 1 and not shared:
        # Один фільтр - одразу його картка, як у XATA, без проміжного списку.
        from user_handlers import housing_card
        housing_card.open_card(update, context, searches[0]["search_id"], edit=edit)
        return
    _edit_or_reply(update, _self_manage_text(searches, lang) + shared, _self_manage_keyboard(user.id, lang, searches), edit)


def _admin_user_header(context: CallbackContext, user_id: int) -> str:
    try:
        name = _display_name(context.bot.get_chat(user_id))
    except Exception:
        name = str(user_id)
    tier = "💎 платний" if housing_tier.is_premium(user_id) else "🆓 безкоштовний"
    return f"🔎 <b>Фільтри користувача</b>\n👤 {html.escape(name)} · <code>{int(user_id)}</code> · {tier}"


def show_admin_user_filters(update: Update, context: CallbackContext, target_id: int, edit: bool = False) -> None:
    """Адмінка: фільтри будь-якої людини — так само, як бачить їх вона сама,
    з тими самими «Редагувати»/«Видалити» і кнопкою надіслати їй цей список."""
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    lang = i18n.get_lang(user.id)
    searches = user_searches(int(target_id))
    text = _admin_user_header(context, int(target_id)) + "\n\n" + _self_manage_text(searches, lang)
    rows = _search_buttons(searches, f"housing:as:{int(target_id)}:", lang)
    rows.append([InlineKeyboardButton("➕ Додати йому фільтр", callback_data=f"housing:as:{int(target_id)}:add:0")])
    if searches:
        rows.append([InlineKeyboardButton("📨 Надіслати людині її фільтри", callback_data=f"housing:as:{int(target_id)}:send:0")])
    rows.append([
        InlineKeyboardButton("💌 Написати", url=f"tg://user?id={int(target_id)}"),
        InlineKeyboardButton("⬅ До адмінки", callback_data="housing:admin"),
    ])
    _edit_or_reply(update, text, InlineKeyboardMarkup(rows), edit)


def start_admin_user_lookup(update: Update, context: CallbackContext) -> None:
    user = update.effective_user
    if not user or int(user.id) != ADMIN_ID:
        return
    context.user_data["housing_admin"] = {"step": "admin_view_user_id"}
    update.callback_query.edit_message_text(
        "🔎 <b>Фільтри користувача</b>\n\nНадішліть Telegram ID або @username людини.",
        parse_mode="HTML",
    )


def _parse_user_ref(text: str) -> Optional[int]:
    raw = (text or "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    username = raw.lstrip("@").lower()
    if not username:
        return None
    session = DBSession()
    try:
        row = session.query(User).filter(func.lower(User.username) == username).first()
        return int(row.id) if row else None
    finally:
        session.close()


def _admin_filters_button(user_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton("🔎 Фільтри", callback_data=f"housing:au:{int(user_id)}")


def _search_action(update: Update, context: CallbackContext) -> None:
    """Кнопки карток: `housing:s:<дія>:<id>` (свій) і `housing:as:<людина>:<дія>:<id>` (адмін)."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user:
        return
    parts = query.data.split(":")
    try:
        if parts[1] == "as":
            if int(user.id) != ADMIN_ID:
                query.answer()
                return
            owner_id, action, raw_id = int(parts[2]), parts[3], parts[4]
            admin = True
        else:
            owner_id, action, raw_id = int(user.id), parts[2], parts[3]
            admin = False
        search_id = int(raw_id)
    except (IndexError, ValueError):
        query.answer()
        return
    if not admin and not is_allowed(user.id):
        query.answer()
        return
    lang = i18n.get_lang(user.id)
    prefix = f"housing:as:{owner_id}:" if admin else "housing:s:"
    back = f"housing:au_edit:{owner_id}" if admin else "housing:self_manage"

    def refresh():
        if admin:
            show_admin_user_filters(update, context, owner_id, edit=True)
        else:
            show_self_manage(update, context, edit=True)

    if action == "add" and admin:
        query.answer()
        state = _new_search_state(owner_id)
        context.user_data["housing_admin"] = state
        text, keyboard = _sources_screen(state, lang)
        query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        return
    if action == "send" and admin:
        _send_filters_to_owner(update, context, owner_id)
        return

    searches = user_searches(owner_id)
    number, search = next(
        ((index, item) for index, item in enumerate(searches, 1) if item["search_id"] == search_id),
        (None, None),
    )
    if search is None:
        query.answer(i18n.t("housing.toast.not_your_filter", lang), show_alert=True)
        refresh()
        return

    if action == "edit":
        from user_handlers import housing_card
        query.answer()
        housing_card.open_card(update, context, search_id)
    elif action == "del":
        query.answer()
        card = _search_card(number, search["criteria"], _search_sources(search), search["coops"], lang)
        query.edit_message_text(
            i18n.t("housing.search.delete_confirm", lang, n=number) + "\n\n" + card,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(i18n.t("housing.btn.confirm_delete", lang), callback_data=f"{prefix}delok:{search_id}"),
                InlineKeyboardButton(BTN_CANCEL, callback_data=back),
            ]]),
        )
    elif action == "delok":
        # Видаляємо всі записи пошуку, навіть ті, яких зараз не видно (приймач
        # Immowelt міг не відповісти на список). Невдачею вважаємо лише видимий
        # запис, що лишився: решта могла бути видалена раніше іншим шляхом.
        present = {housing_search_grouping.item_key(item) for item in search["items"]}
        failed = [
            (source, filter_id) for source, filter_id in search["members"]
            if not _delete_one_filter(source, filter_id, owner_id) and (source, filter_id) in present
        ]
        if not failed:
            housing_search_store.delete(search_id, owner_id)
            _sync_coop_subscriptions(owner_id)
            housing_leave.after_filter_deleted(owner_id)   # 07.11.2026: останній - «вимкнув моніторинг» у зведенні
        query.answer(i18n.t(
            "housing.toast.filter_delete_failed" if failed else "housing.toast.filter_deleted", lang,
        ), show_alert=bool(failed))
        refresh()
    elif action == "resume":
        from user_handlers import housing_card
        if int(user.id) != ADMIN_ID and not housing_card.can_activate(owner_id, search_id):
            query.answer(i18n.t("housing.card.only_one_active", lang), show_alert=True)
            return
        for item in search["items"]:
            source, filter_id = housing_search_grouping.item_key(item)
            _set_one_filter_active(source, filter_id, True, owner_id)
        query.answer(i18n.t("housing.toast.filter_updated", lang))
        refresh()
    else:
        query.answer()


def _send_filters_to_owner(update: Update, context: CallbackContext, owner_id: int) -> None:
    """Людині приходить її власний екран «Мої фільтри» — її мовою, з кнопками."""
    query = update.callback_query
    owner_lang = i18n.get_lang(owner_id)
    searches = user_searches(owner_id)
    text = i18n.t("housing.search.sent_by_admin", owner_lang) + "\n\n" + _self_manage_text(searches, owner_lang)
    try:
        context.bot.send_message(
            chat_id=owner_id, text=text, parse_mode="HTML",
            reply_markup=_self_manage_keyboard(owner_id, owner_lang, searches),
        )
    except Exception as exc:
        logger.exception("Could not send %s their filters", owner_id)
        query.answer(f"Не вдалося надіслати: {exc}"[:190], show_alert=True)
        return
    query.answer("📨 Надіслано")


# Вікно тихої ночі й ліміт на годину задаються приймачу через змінні
# оточення (HOUSING_QUIET_HOURS_*, HOUSING_HOURLY_SEND_CAP) і спільні для всіх
# користувачів; тут лише типові значення для тексту, самі не змінюють нічого.
QUIET_HOURS_LABEL = housing_tier.quiet_hours_label()
DEFAULT_HOURLY_CAP_LABEL = "5 оголошень"


def _notification_prefs(user_id: int) -> Dict[str, object]:
    try:
        return _request("GET", "/api/housing/notification-prefs", params={"user_id": user_id})
    except Exception:
        logger.exception("Could not load notification prefs")
        return {"quiet_hours_enabled": False, "digest_mode": "instant"}


def _set_notification_prefs(user_id: int, **kwargs) -> Dict[str, object]:
    return _request("POST", "/api/housing/notification-prefs", json={"user_id": user_id, **kwargs})


def _notify_settings_text(
    prefs: Dict[str, object], lang: str = "uk", news_subscribed: bool = True, premium: bool = True,
) -> str:
    if not premium:
        quiet = i18n.t("housing.notify.quiet_locked", lang)
    elif prefs.get("quiet_hours_enabled"):
        quiet = i18n.t("housing.notify.quiet_on", lang)
    else:
        quiet = i18n.t("housing.notify.quiet_off", lang)
    mode = (
        i18n.t("housing.notify.mode_daily", lang) if prefs.get("digest_mode") == "daily"
        else i18n.t("housing.notify.mode_instant", lang)
    )
    base = i18n.t(
        "housing.notify.text", lang, quiet_hours=QUIET_HOURS_LABEL, quiet=quiet, mode=mode,
        cap=i18n.t("housing.notify.cap_label", lang),
    )
    news = i18n.t("housing.notify.news_on", lang) if news_subscribed else i18n.t("housing.notify.news_off", lang)
    return base + "\n\n" + i18n.t("housing.notify.news_line", lang, news=news)


def _notify_settings_keyboard(
    prefs: Dict[str, object], lang: str = "uk", news_subscribed: bool = True, premium: bool = True,
) -> InlineKeyboardMarkup:
    quiet_on = bool(prefs.get("quiet_hours_enabled"))
    mode = str(prefs.get("digest_mode") or "instant")
    if premium:
        quiet_row = [[InlineKeyboardButton(
            i18n.t("housing.notify.btn.quiet_on", lang) if quiet_on else i18n.t("housing.notify.btn.quiet_off", lang),
            callback_data=f"housing:notify_quiet:{0 if quiet_on else 1}",
        )]]
    else:
        # Безкоштовні бачать тиху ніч, але це функція підписки: кнопка лише
        # пояснює це, а нижче - кнопка підписки.
        quiet_row = [
            [InlineKeyboardButton(i18n.t("housing.notify.btn.quiet_locked", lang), callback_data="housing:notify_quiet_locked")],
            [InlineKeyboardButton(i18n.t("housing.btn.request_access", lang), callback_data="housing:access_request")],
        ]
    return InlineKeyboardMarkup(quiet_row + [
        [
            InlineKeyboardButton(
                ("✅ " if mode == "instant" else "") + i18n.t("housing.notify.btn.instant", lang),
                callback_data="housing:notify_digest:instant",
            ),
            InlineKeyboardButton(
                ("✅ " if mode == "daily" else "") + i18n.t("housing.notify.btn.daily", lang),
                callback_data="housing:notify_digest:daily",
            ),
        ],
        [InlineKeyboardButton(
            i18n.t("housing.notify.btn.news_on", lang) if news_subscribed else i18n.t("housing.notify.btn.news_off", lang),
            callback_data=f"housing:notify_news:{0 if news_subscribed else 1}",
        )],
        [InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")],
    ])


def show_notify_settings(update: Update, context: CallbackContext, edit: bool = False) -> None:
    user = update.effective_user
    if not user or not is_allowed(user.id):
        return
    lang = i18n.get_lang(user.id)
    prefs = dict(_notification_prefs(int(user.id)))
    # Тиху ніч тепер веде бот (housing_tier.night_hold), не приймач.
    prefs["quiet_hours_enabled"] = housing_tier.wants_quiet_night(int(user.id))
    news_subscribed = user_settings_store.get_news_subscribed(int(user.id))
    premium = housing_tier.is_premium(int(user.id))
    text = _notify_settings_text(prefs, lang, news_subscribed, premium)
    keyboard = _notify_settings_keyboard(prefs, lang, news_subscribed, premium)
    if edit and update.callback_query:
        try:
            update.callback_query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
        except BadRequest as exc:
            if "Message is not modified" not in str(exc):
                raise
    else:
        update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


def toggle_quiet_hours(update: Update, context: CallbackContext, enabled: bool) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    lang = i18n.get_lang(user.id)
    if not housing_tier.is_premium(int(user.id)):
        query.answer(
            i18n.t("housing.toast.quiet_locked", lang, price=housing_tier.PREMIUM_PRICE_EUR), show_alert=True,
        )
        return
    user_settings_store.set_quiet_night_off(int(user.id), not enabled)
    query.answer(i18n.t("housing.toast.updated", lang))
    show_notify_settings(update, context, edit=True)


def set_digest_mode(update: Update, context: CallbackContext, mode: str) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    try:
        _set_notification_prefs(int(user.id), digest_mode=mode)
    except Exception:
        logger.exception("Could not update notification prefs")
        query.answer(i18n.t("housing.toast.settings_update_failed", i18n.get_lang(user.id)), show_alert=True)
        return
    query.answer(i18n.t("housing.toast.updated", i18n.get_lang(user.id)))
    show_notify_settings(update, context, edit=True)


def toggle_news_subscription(update: Update, context: CallbackContext, enabled: bool) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    user_settings_store.set_news_subscribed(int(user.id), enabled)
    query.answer(i18n.t("housing.toast.updated", i18n.get_lang(user.id)))
    show_notify_settings(update, context, edit=True)


def _set_one_filter_active(source: str, filter_id: int, active: bool, user_id: int) -> bool:
    _resume_guard(source, filter_id, active, user_id)
    if source == "propotsdam":
        ok = propotsdam_store.set_filter_active(filter_id, active, user_id=user_id)
        if ok:
            _sync_propot_filters()
        return ok
    if source == "semmelhaack":
        return semmelhaack_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "schoba":
        return schoba_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "regiomakler":
        return regiomakler_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "kleinanzeigen":
        return kleinanzeigen_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "locals":
        return locals_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "karlmarx":
        return karlmarx_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "vonovia":
        return vonovia_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "immoscout":
        return immoscout_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "inberlin":
        return inberlin_store.set_filter_active(filter_id, active, user_id=user_id)
    if source == "ohnemakler":
        return ohnemakler_store.set_filter_active(filter_id, active, user_id=user_id)
    try:
        _request("PATCH", f"/api/housing/filters/{filter_id}/active", json={"active": active})
        return True
    except Exception:
        logger.exception("Could not update owned housing filter")
        return False


def _delete_one_filter(source: str, filter_id: int, user_id: int) -> bool:
    if source == "propotsdam":
        ok = propotsdam_store.delete_filter(filter_id, user_id=user_id)
        if ok:
            _sync_propot_filters()
        return ok
    if source == "semmelhaack":
        return semmelhaack_store.delete_filter(filter_id, user_id=user_id)
    if source == "schoba":
        return schoba_store.delete_filter(filter_id, user_id=user_id)
    if source == "regiomakler":
        return regiomakler_store.delete_filter(filter_id, user_id=user_id)
    if source == "kleinanzeigen":
        return kleinanzeigen_store.delete_filter(filter_id, user_id=user_id)
    if source == "locals":
        return locals_store.delete_filter(filter_id, user_id=user_id)
    if source == "karlmarx":
        return karlmarx_store.delete_filter(filter_id, user_id=user_id)
    if source == "vonovia":
        return vonovia_store.delete_filter(filter_id, user_id=user_id)
    if source == "immoscout":
        return immoscout_store.delete_filter(filter_id, user_id=user_id)
    if source == "inberlin":
        return inberlin_store.delete_filter(filter_id, user_id=user_id)
    if source == "ohnemakler":
        return ohnemakler_store.delete_filter(filter_id, user_id=user_id)
    try:
        _request("DELETE", f"/api/housing/filters/{filter_id}")
        return True
    except Exception:
        logger.exception("Could not delete housing filter")
        return False


def _toggle_owned_filter(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    try:
        _, _, source, raw_id, raw_active = query.data.split(":", 4)
        filter_id = int(raw_id)
        active = bool(int(raw_active))
    except (TypeError, ValueError):
        query.answer("Некоректна команда.", show_alert=True)
        return
    own = [
        item for item in manageable_filters(user.id)
        if int(item.get("filter_id") or 0) == filter_id
        and int(item.get("user_id") or 0) == int(user.id)
        and _item_source(item) == source
    ]
    if not own:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    if active:
        from user_handlers import housing_card
        owner_search = next((s for s in user_searches(int(user.id))
                             if (source, filter_id) in [tuple(m) for m in s["members"]]), None)
        if owner_search and not housing_card.can_activate(int(user.id), owner_search["search_id"]):
            query.answer(i18n.t("housing.card.only_one_active", i18n.get_lang(user.id)), show_alert=True)
            return
    ok = _set_one_filter_active(source, filter_id, active, int(user.id))
    if not ok:
        query.answer(i18n.t("housing.toast.filter_update_failed", i18n.get_lang(user.id)), show_alert=True)
        return
    query.answer(i18n.t("housing.toast.filter_updated", i18n.get_lang(user.id)))
    show_self_manage(update, context, edit=True)


def _delete_confirm_keyboard(source: str, filter_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "🗑 Так, видалити", callback_data=f"housing:delete_confirm:{source}:{filter_id}"
        ),
        InlineKeyboardButton(BTN_CANCEL, callback_data="housing:self_manage"),
    ]])


def _own_filter(user_id: int, source: str, filter_id: int) -> Optional[Dict[str, object]]:
    for item in manageable_filters(user_id):
        if (
            int(item.get("filter_id") or 0) == filter_id
            and int(item.get("user_id") or 0) == user_id
            and _item_source(item) == source
        ):
            return item
    return None


def start_delete_flow(update: Update, context: CallbackContext, source: str, filter_id: int) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), source, filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    title = html.escape(str(item.get("title") or "Пошук житла"))
    query.answer()
    query.edit_message_text(
        f"🗑 Видалити фільтр «{title}»? Це не можна скасувати.",
        parse_mode="HTML",
        reply_markup=_delete_confirm_keyboard(source, filter_id),
    )


def confirm_delete_filter(update: Update, context: CallbackContext, source: str, filter_id: int) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    if not _own_filter(int(user.id), source, filter_id):
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    ok = _delete_one_filter(source, filter_id, int(user.id))
    if not ok:
        query.answer(i18n.t("housing.toast.filter_delete_failed", i18n.get_lang(user.id)), show_alert=True)
        return
    query.answer(i18n.t("housing.toast.filter_deleted", i18n.get_lang(user.id)))
    show_self_manage(update, context, edit=True)


def start_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Заводить майстер наново, заповнений поточними умовами фільтра.

    Змінюємо лише критерії — район, ціну, кімнати, площу; користувача й назву
    редагування не чіпає, це прибрало б потребу перебирати весь той самий
    майстер, що і при додаванні.
    """
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "immowelt", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    districts_selected = list(item.get("districts") or [])
    context.user_data["housing_admin"] = {
        "mode": "immowelt", "step": "districts", "user_id": int(user.id),
        "districts_selected": districts_selected,
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(
        _immowelt_district_text(districts_selected, i18n.get_lang(user.id)),
        parse_mode="HTML",
        reply_markup=_immowelt_district_keyboard(districts_selected, i18n.get_lang(user.id)),
    )


def start_propot_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_edit_flow` для Immowelt.

    Раніше «Мої фільтри» вміло для ProPotsdam лише паузу й видалення —
    одруківся в районі чи площі, і єдиний вихід був завести фільтр з нуля.
    """
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "propotsdam", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    districts_selected = [d for d in str(item.get("districts") or "").split(",") if d]
    context.user_data["housing_admin"] = {
        "mode": "propotsdam", "step": "districts", "user_id": int(user.id),
        "districts_selected": districts_selected,
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_total_rent_eur": item.get("min_total_rent_eur"),
        "max_total_rent_eur": item.get("max_total_rent_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(
        _district_text(districts_selected, i18n.get_lang(user.id)),
        parse_mode="HTML",
        reply_markup=_district_keyboard(districts_selected, i18n.get_lang(user.id)),
    )


def start_semmelhaack_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_propot_edit_flow`, але без районів — їх
    у SEMMELHAACK немає, тож майстер одразу починає з кімнат."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "semmelhaack", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = SEMM_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "semmelhaack", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, SEMM_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_semmelhaack_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("semmelhaack", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = semmelhaack_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = semmelhaack_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("semmelhaack", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="SEMMELHAACK") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="SEMMELHAACK")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("semmelhaack", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"S{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_semmelhaack_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in SEMM_CRITERIA_BY_KEY:
        spec = SEMM_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = SEMM_CRITERIA_KEYS.index(step)
        if index < len(SEMM_CRITERIA_KEYS) - 1:
            next_key = SEMM_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, SEMM_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_semmelhaack_filter(update.message, context, state)
        return True
    return False


def start_schoba_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_semmelhaack_edit_flow` — без районів."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "schoba", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = SCHOBA_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "schoba", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, SCHOBA_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_schoba_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("schoba", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = schoba_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = schoba_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("schoba", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="SCHOBA") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="SCHOBA")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("schoba", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"C{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_schoba_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in SCHOBA_CRITERIA_BY_KEY:
        spec = SCHOBA_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = SCHOBA_CRITERIA_KEYS.index(step)
        if index < len(SCHOBA_CRITERIA_KEYS) - 1:
            next_key = SCHOBA_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, SCHOBA_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_schoba_filter(update.message, context, state)
        return True
    return False


def start_regiomakler_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_schoba_edit_flow` — без районів."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "regiomakler", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = REGIOMAKLER_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "regiomakler", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, REGIOMAKLER_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_regiomakler_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("regiomakler", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = regiomakler_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = regiomakler_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("regiomakler", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="ImmoTeam/alpha") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="ImmoTeam/alpha")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("regiomakler", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"R{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_regiomakler_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in REGIOMAKLER_CRITERIA_BY_KEY:
        spec = REGIOMAKLER_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = REGIOMAKLER_CRITERIA_KEYS.index(step)
        if index < len(REGIOMAKLER_CRITERIA_KEYS) - 1:
            next_key = REGIOMAKLER_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, REGIOMAKLER_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_regiomakler_filter(update.message, context, state)
        return True
    return False


def start_kleinanzeigen_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_regiomakler_edit_flow` — без районів."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "kleinanzeigen", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = KLEINANZEIGEN_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "kleinanzeigen", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, KLEINANZEIGEN_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_kleinanzeigen_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("kleinanzeigen", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = kleinanzeigen_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = kleinanzeigen_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("kleinanzeigen", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="Kleinanzeigen") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="Kleinanzeigen")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("kleinanzeigen", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"K{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_kleinanzeigen_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in KLEINANZEIGEN_CRITERIA_BY_KEY:
        spec = KLEINANZEIGEN_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = KLEINANZEIGEN_CRITERIA_KEYS.index(step)
        if index < len(KLEINANZEIGEN_CRITERIA_KEYS) - 1:
            next_key = KLEINANZEIGEN_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, KLEINANZEIGEN_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_kleinanzeigen_filter(update.message, context, state)
        return True
    return False


def start_locals_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_schoba_edit_flow` — без районів."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "locals", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = LOCALS_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "locals", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, LOCALS_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_locals_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("locals", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = locals_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = locals_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("locals", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="locals®") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="locals®")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("locals", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"L{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_locals_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in LOCALS_CRITERIA_BY_KEY:
        spec = LOCALS_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = LOCALS_CRITERIA_KEYS.index(step)
        if index < len(LOCALS_CRITERIA_KEYS) - 1:
            next_key = LOCALS_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, LOCALS_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_locals_filter(update.message, context, state)
        return True
    return False


def start_karlmarx_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у `start_schoba_edit_flow` — без районів."""
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "karlmarx", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = KARLMARX_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "karlmarx", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, KARLMARX_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_karlmarx_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("karlmarx", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
    )
    if edit_filter_id:
        ok = karlmarx_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = karlmarx_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("karlmarx", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="Karl Marx") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="Karl Marx")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("karlmarx", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"M{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_karlmarx_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in KARLMARX_CRITERIA_BY_KEY:
        spec = KARLMARX_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = KARLMARX_CRITERIA_KEYS.index(step)
        if index < len(KARLMARX_CRITERIA_KEYS) - 1:
            next_key = KARLMARX_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, KARLMARX_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_karlmarx_filter(update.message, context, state)
        return True
    return False


def start_vonovia_edit_flow(update: Update, context: CallbackContext, filter_id: int) -> None:
    """Той самий підхід, що й у сусідів, але з обома межами ціни.

    Vonovia — одне з небагатьох джерел, де відомі і холодна, і повна оренда,
    тож редагування питає обидві, а не лише холодну.
    """
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(user.id):
        return
    item = _own_filter(int(user.id), "vonovia", filter_id)
    if not item:
        query.answer(i18n.t("housing.toast.not_your_filter", i18n.get_lang(user.id)), show_alert=True)
        return
    first_key = VONOVIA_CRITERIA_KEYS[0]
    context.user_data["housing_admin"] = {
        "mode": "vonovia", "step": first_key, "user_id": int(user.id),
        "min_rooms": item.get("min_rooms"),
        "max_rooms": item.get("max_rooms"),
        "min_area_m2": item.get("min_area_m2"),
        "max_area_m2": item.get("max_area_m2"),
        "min_price_eur": item.get("min_price_eur"),
        "max_price_eur": item.get("max_price_eur"),
        "min_price_warm_eur": item.get("min_price_warm_eur"),
        "max_price_warm_eur": item.get("max_price_warm_eur"),
        "edit_filter_id": filter_id,
    }
    query.answer()
    query.edit_message_text(_field_prompt({}, VONOVIA_CRITERIA_FIELDS, first_key, i18n.get_lang(user.id)), parse_mode="HTML")


def _finalize_vonovia_filter(message, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    criteria = {
        "min_price_eur": state.get("min_price_eur"),
        "max_price_eur": state.get("max_price_eur"),
        "min_price_warm_eur": state.get("min_price_warm_eur"),
        "max_price_warm_eur": state.get("max_price_warm_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    }
    title = _auto_title("vonovia", criteria)
    common = dict(
        title=title,
        min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
        min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
        min_price_warm_eur=state.get("min_price_warm_eur"),
        max_price_warm_eur=state.get("max_price_warm_eur"),
    )
    if edit_filter_id:
        ok = vonovia_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = vonovia_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("vonovia", filter_id, criteria)], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="Vonovia") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="Vonovia")
    )
    if not edit_filter_id:
        _offer_recent_matches(context, [("vonovia", filter_id)])
        _maybe_send_first_filter_congrats(context, state["user_id"])
    message.reply_text(
        i18n.t("housing.finalize.summary", lang, heading=heading, id=f"V{filter_id}", criteria=_describe_criteria(criteria, lang)) + _summary_suffix(criteria, lang),
        parse_mode="HTML",
        reply_markup=_recent_offer_keyboard(lang) if not edit_filter_id else None,
    )


def _handle_vonovia_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step in VONOVIA_CRITERIA_BY_KEY:
        spec = VONOVIA_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = VONOVIA_CRITERIA_KEYS.index(step)
        if index < len(VONOVIA_CRITERIA_KEYS) - 1:
            next_key = VONOVIA_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, VONOVIA_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_vonovia_filter(update.message, context, state)
        return True
    return False


def _show_immowelt_preview(message, state: dict) -> None:
    criteria = _criteria_from_state(state)
    state["title"] = _auto_title("immowelt", criteria)
    state["step"] = "preview"
    lang = i18n.get_lang(state.get("user_id"))
    message.reply_text(
        _preview_text(criteria, _preview_criteria(criteria), lang),
        parse_mode="HTML",
        reply_markup=_preview_keyboard(lang),
        disable_web_page_preview=True,
    )


def _back_from_immowelt_preview(update: Update, context: CallbackContext) -> None:
    """«Назад» із перевірки фільтра — раніше єдиним виходом було «Скасувати» й почати з нуля.

    Повертає до вибору районів, зберігаючи вже введені назву й райони; умови
    доведеться відповісти заново — той самий компроміс простоти, що й у
    решті майстра без чекбоксів.
    """
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "immowelt" or state.get("step") != "preview":
        query.answer()
        return
    state["step"] = "districts"
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(
        _immowelt_district_text(state.get("districts_selected"), lang),
        parse_mode="HTML",
        reply_markup=_immowelt_district_keyboard(state.get("districts_selected"), lang),
    )


def _cross_source_suggestion(
    context: CallbackContext, chatter_id: int, filter_user_id: int, just_created: str, criteria: Dict[str, object]
) -> Optional[InlineKeyboardButton]:
    """Кнопка «заведіть і другий фільтр» — і сама переносить уже введене.

    Джерела ловлять різні сайти — той, хто стежить лише за Immowelt, легко
    забуває, що ProPotsdam треба заводити окремо (і навпаки). Показуємо
    підказку лише самому власнику: якщо адмін додає фільтр іншій людині,
    підказка адміну про чужий другий фільтр була б не до речі.

    Район, кімнати й площу переносимо без повторних питань — це ті самі
    одиниці й майже ті самі назви районів. Ціну свідомо не чіпаємо: Immowelt
    рахує холодну оренду, ProPotsdam — повну, тож перенесене число означало б
    зовсім іншу суму, а не ту саму умову.
    """
    if int(chatter_id) != int(filter_user_id):
        return None
    districts = list(criteria.get("districts") or [])
    title = str(criteria.get("title") or "Пошук житла")
    shared = {
        "user_id": int(filter_user_id),
        "title": title,
        "min_rooms": criteria.get("min_rooms"),
        "max_rooms": criteria.get("max_rooms"),
        "min_area_m2": criteria.get("min_area_m2"),
        "max_area_m2": criteria.get("max_area_m2"),
    }
    if just_created == "immowelt":
        if propotsdam_store.list_filters(user_id=int(filter_user_id), active_only=True):
            return None
        context.user_data["housing_clone_source"] = {
            "target": "propotsdam",
            "districts": _translate_districts(districts, IMMOWELT_TO_PROPOT_DISTRICT, set(PROPOT_DISTRICTS)),
            **shared,
        }
        return InlineKeyboardButton(
            "🏢 Створити такий самий фільтр ProPotsdam", callback_data="housing:clone_propot"
        )
    if just_created == "propotsdam":
        immowelt = [
            item for item in _all_immowelt_filters()
            if int(item.get("user_id") or 0) == int(filter_user_id) and item.get("active")
        ]
        if immowelt:
            return None
        context.user_data["housing_clone_source"] = {
            "target": "immowelt",
            "districts": _translate_districts(districts, PROPOT_TO_IMMOWELT_DISTRICT, set(IMMOWELT_DISTRICTS)),
            **shared,
        }
        return InlineKeyboardButton(
            "🏠 Створити такий самий фільтр Immowelt", callback_data="housing:clone_immo"
        )
    return None


def _clone_propot_from_immowelt(update: Update, context: CallbackContext) -> None:
    """Переносить район/кімнати/площу й питає лише оренду — двома питаннями.

    Instant-копія без питань раніше просто пропускала оренду мовчки: Immowelt
    рахує холодну (Kaltmiete), ProPotsdam — повну (Gesamtmiete), тож перенесене
    число означало б інакшу умову, а не ту саму.
    """
    query = update.callback_query
    source = context.user_data.pop("housing_clone_source", None)
    if not source or source.get("target") != "propotsdam":
        query.answer()
        return
    context.user_data["housing_admin"] = {
        "mode": "propotsdam", "step": "clone_price_min",
        "user_id": source["user_id"], "title": source["title"],
        "districts": propotsdam_store.normalize_districts(",".join(source.get("districts") or [])),
        "min_rooms": source.get("min_rooms"), "max_rooms": source.get("max_rooms"),
        "min_area_m2": source.get("min_area_m2"), "max_area_m2": source.get("max_area_m2"),
    }
    query.answer()
    query.edit_message_text(
        "Район, кімнати й площу перенесено з Immowelt-фільтра. Лишилось уточнити оренду — "
        "ProPotsdam рахує її як повну (Gesamtmiete), а Immowelt як холодну (Kaltmiete).\n\n"
        + PROPOT_CRITERIA_BY_KEY["min_total_rent_eur"]["prompt"],
        parse_mode="HTML",
    )


def _clone_immowelt_from_propot(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    source = context.user_data.pop("housing_clone_source", None)
    if not source or source.get("target") != "immowelt":
        query.answer()
        return
    context.user_data["housing_admin"] = {
        "mode": "immowelt", "step": "clone_price_min",
        "user_id": source["user_id"], "title": source["title"],
        "districts_selected": list(source.get("districts") or []),
        "min_rooms": source.get("min_rooms"), "max_rooms": source.get("max_rooms"),
        "min_area_m2": source.get("min_area_m2"), "max_area_m2": source.get("max_area_m2"),
    }
    query.answer()
    query.edit_message_text(
        "Район, кімнати й площу перенесено з ProPotsdam-фільтра. Лишилось уточнити оренду — "
        "Immowelt рахує її як холодну (Kaltmiete), а ProPotsdam як повну (Gesamtmiete).\n\n"
        + IMMOWELT_CRITERIA_BY_KEY["min_price_eur"]["prompt"],
        parse_mode="HTML",
    )


def _save_immowelt_filter(update: Update, context: CallbackContext) -> None:
    """Зберігає зібраний майстром фільтр разом із його умовами.

    Раніше сюди йшли лише назва й посилання, а відбір іде за умовами в самому
    записі: фільтр без умов збігається з будь-якою квартирою Потсдама.
    Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`
    у стані, з яким сюди приходять.
    """
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "immowelt" or state.get("step") != "preview":
        query.answer()
        return
    criteria = _criteria_from_state(state)
    edit_filter_id = state.get("edit_filter_id")
    try:
        if edit_filter_id:
            _request("PATCH", f"/api/housing/filters/{edit_filter_id}", json={
                "title": state["title"], **criteria,
            })
            filter_id = edit_filter_id
        else:
            payload = _request("POST", "/api/housing/filters", json={
                "user_id": state["user_id"], "title": state["title"], **criteria,
            })
            filter_id = payload.get("filter_id")
    except Exception as exc:
        logger.exception("Could not save housing filter")
        error_lang = _dialog_lang(state)
        query.answer(i18n.t("housing.toast.save_failed", error_lang), show_alert=True)
        query.edit_message_text(i18n.t("housing.error.save_failed_detail", error_lang, error=html.escape(str(exc))))
        context.user_data.pop("housing_admin", None)
        return
    context.user_data.pop("housing_admin", None)
    _after_filter_saved(context, state.get("user_id"), [("immowelt", filter_id, criteria)], edited=bool(edit_filter_id))
    lang = _dialog_lang(state)
    heading = (
        i18n.t("housing.finalize.immowelt_updated", lang) if edit_filter_id
        else i18n.t("housing.finalize.immowelt_added", lang)
    )
    query.answer(
        i18n.t("housing.toast.filter_updated", lang) if edit_filter_id
        else i18n.t("housing.toast.filter_saved", lang)
    )
    text_out = i18n.t(
        "housing.finalize.summary_bold", lang, heading=heading, id=filter_id, criteria=_describe_criteria(criteria, lang),
    ) + _summary_suffix(criteria, lang)
    rows = [[InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")]]
    if not edit_filter_id:
        _maybe_send_first_filter_congrats(context, state.get("user_id"))
        suggestion = _cross_source_suggestion(
            context, int(update.effective_user.id), int(state["user_id"]), "immowelt",
            {**criteria, "title": state["title"]},
        )
        if suggestion is not None:
            text_out += "\n\n💡 У вас ще немає фільтра ProPotsdam — можна завести такий самий."
            rows.insert(0, [suggestion])
    query.edit_message_text(text_out, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


def _handle_immowelt_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    lang = i18n.get_lang(update.effective_user.id)
    if step == "districts":
        update.message.reply_text(
            i18n.t("housing.wizard.pick_districts_hint", lang),
            reply_markup=_immowelt_district_keyboard(state.get("districts_selected"), lang),
        )
        return True
    if step == "preview":
        update.message.reply_text(i18n.t("housing.wizard.preview_hint", lang), reply_markup=_preview_keyboard(lang))
        return True
    if step == "clone_price_min" or step == "clone_price_max":
        return _handle_immowelt_clone_price_step(update, context, state, step, text)
    if step in IMMOWELT_CRITERIA_BY_KEY:
        spec = IMMOWELT_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = IMMOWELT_CRITERIA_KEYS.index(step)
        if index < len(IMMOWELT_CRITERIA_KEYS) - 1:
            next_key = IMMOWELT_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, IMMOWELT_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _show_immowelt_preview(update.message, state)
        return True
    return False


def _handle_immowelt_clone_price_step(
    update: Update, context: CallbackContext, state: dict, step: str, text: str
) -> bool:
    """Два питання після клонування: район/кімнати/площу вже перенесено, лишилась ціна.

    Immowelt рахує холодну оренду (Kaltmiete), а джерело клонування —
    ProPotsdam — загальну (Gesamtmiete), тож перенести число напряму
    означало б інакшу умову. Питаємо наново, окремо від звичайної
    послідовності полів — вона пройшла б і кімнати з площею вдруге.
    """
    field = "min_price_eur" if step == "clone_price_min" else "max_price_eur"
    spec = IMMOWELT_CRITERIA_BY_KEY[field]
    value = _parse_single_number(text)
    lang = i18n.get_lang(update.effective_user.id)
    if value is _INVALID_NUMBER:
        update.message.reply_text(_invalid_number_text(spec, lang), parse_mode="HTML")
        return True
    if step == "clone_price_max" and _violates_sibling_bound(state, field, value):
        update.message.reply_text(_min_over_max_text(spec, lang), parse_mode="HTML")
        return True
    state[field] = value
    if step == "clone_price_min":
        state["step"] = "clone_price_max"
        price_fields = [IMMOWELT_CRITERIA_BY_KEY["min_price_eur"], IMMOWELT_CRITERIA_BY_KEY["max_price_eur"]]
        _reply_field_prompt(update.message, _field_prompt(state, price_fields, "max_price_eur", i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key="max_price_eur")
        return True
    _show_immowelt_preview(update.message, state)
    return True


def _toggle_immowelt_district(update: Update, context: CallbackContext, district: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "immowelt" or state.get("step") != "districts":
        query.answer()
        return
    selected = list(state.get("districts_selected") or [])
    if district in selected:
        selected.remove(district)
    else:
        selected.append(district)
    state["districts_selected"] = selected
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(
        _immowelt_district_text(selected, lang),
        parse_mode="HTML",
        reply_markup=_immowelt_district_keyboard(selected, lang),
    )


def _finish_immowelt_districts(update: Update, context: CallbackContext, all_districts: bool = False) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "immowelt" or state.get("step") != "districts":
        query.answer()
        return
    if all_districts:
        state["districts_selected"] = []
    first_key = IMMOWELT_CRITERIA_KEYS[0]
    state["step"] = first_key
    query.answer()
    _edit_field_prompt(query, _field_prompt(state, IMMOWELT_CRITERIA_FIELDS, first_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=first_key)


def _handle_propot_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step == "districts":
        lang = i18n.get_lang(update.effective_user.id)
        update.message.reply_text(
            i18n.t("housing.wizard.pick_districts_hint", lang),
            reply_markup=_district_keyboard(state.get("districts_selected"), lang),
        )
        return True
    if step == "clone_price_min" or step == "clone_price_max":
        return _handle_propot_clone_price_step(update, context, state, step, text)
    if step in PROPOT_CRITERIA_BY_KEY:
        spec = PROPOT_CRITERIA_BY_KEY[step]
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, i18n.get_lang(update.effective_user.id)), parse_mode="HTML")
            return True
        state[step] = value
        index = PROPOT_CRITERIA_KEYS.index(step)
        if index < len(PROPOT_CRITERIA_KEYS) - 1:
            next_key = PROPOT_CRITERIA_KEYS[index + 1]
            state["step"] = next_key
            _reply_field_prompt(update.message, _field_prompt(state, PROPOT_CRITERIA_FIELDS, next_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=next_key)
            return True
        _finalize_propot_filter(update.message, int(update.effective_user.id), context, state)
        return True
    return False


def _handle_propot_clone_price_step(
    update: Update, context: CallbackContext, state: dict, step: str, text: str
) -> bool:
    """Два питання після клонування — див. пояснення в _handle_immowelt_clone_price_step."""
    field = "min_total_rent_eur" if step == "clone_price_min" else "max_total_rent_eur"
    spec = PROPOT_CRITERIA_BY_KEY[field]
    value = _parse_single_number(text)
    lang = i18n.get_lang(update.effective_user.id)
    if value is _INVALID_NUMBER:
        update.message.reply_text(_invalid_number_text(spec, lang), parse_mode="HTML")
        return True
    if step == "clone_price_max" and _violates_sibling_bound(state, field, value):
        update.message.reply_text(_min_over_max_text(spec, lang), parse_mode="HTML")
        return True
    state[field] = value
    if step == "clone_price_min":
        state["step"] = "clone_price_max"
        rent_fields = [PROPOT_CRITERIA_BY_KEY["min_total_rent_eur"], PROPOT_CRITERIA_BY_KEY["max_total_rent_eur"]]
        _reply_field_prompt(update.message, _field_prompt(state, rent_fields, "max_total_rent_eur", i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key="max_total_rent_eur")
        return True
    _finalize_propot_filter(update.message, int(update.effective_user.id), context, state)
    return True


def _finalize_propot_filter(message, chatter_id: int, context: CallbackContext, state: dict) -> None:
    """Той самий майстер веде і редагування — відрізняє лише `edit_filter_id`."""
    edit_filter_id = state.get("edit_filter_id")
    state["title"] = _auto_title("propotsdam", {
        "districts": [d for d in str(state.get("districts") or "").split(",") if d],
        "min_price_eur": state.get("min_total_rent_eur"),
        "max_price_eur": state.get("max_total_rent_eur"),
        "min_rooms": state.get("min_rooms"),
        "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"),
        "max_area_m2": state.get("max_area_m2"),
    })
    common = dict(
        title=state["title"],
        districts=state.get("districts", ""),
        min_rooms=state.get("min_rooms"),
        max_rooms=state.get("max_rooms"),
        min_area_m2=state.get("min_area_m2"),
        max_area_m2=state.get("max_area_m2"),
        min_total_rent_eur=state.get("min_total_rent_eur"),
        max_total_rent_eur=state.get("max_total_rent_eur"),
    )
    if edit_filter_id:
        ok = propotsdam_store.update_filter(
            filter_id=int(edit_filter_id), user_id=int(state["user_id"]), **common
        )
        filter_id = int(edit_filter_id)
    else:
        filter_id = propotsdam_store.create_filter(user_id=state["user_id"], **common)
        ok = True
    _sync_propot_filters()
    context.user_data.pop("housing_admin", None)
    lang = i18n.get_lang(chatter_id)
    if not ok:
        message.reply_text(i18n.t("housing.error.filter_gone", lang))
        return
    _after_filter_saved(context, state["user_id"], [("propotsdam", filter_id, {
        "districts": [d for d in str(state.get("districts") or "").split(",") if d],
        "min_rooms": state.get("min_rooms"), "max_rooms": state.get("max_rooms"),
        "min_area_m2": state.get("min_area_m2"), "max_area_m2": state.get("max_area_m2"),
        "min_price_warm_eur": state.get("min_total_rent_eur"),
        "max_price_warm_eur": state.get("max_total_rent_eur"),
    })], edited=bool(edit_filter_id))
    heading = (
        i18n.t("housing.finalize.updated", lang, source="ProPotsdam") if edit_filter_id
        else i18n.t("housing.finalize.added", lang, source="ProPotsdam")
    )
    text_out = i18n.t(
        "housing.finalize.propot_summary", lang, heading=heading, id=filter_id, user_id=state['user_id'],
    ) + _summary_suffix({
        "min_rooms": state.get("min_rooms"), "min_area_m2": state.get("min_area_m2"),
        "max_total_rent_eur": state.get("max_total_rent_eur"), "max_price_eur": state.get("max_price_eur"),
    }, lang)
    if edit_filter_id:
        message.reply_text(text_out)
        return
    suggestion = _cross_source_suggestion(
        context, chatter_id, int(state["user_id"]), "propotsdam",
        {
            "title": state["title"],
            "districts": [d for d in str(state.get("districts") or "").split(",") if d],
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        },
    )
    _offer_recent_matches(context, [("propotsdam", filter_id)])
    _maybe_send_first_filter_congrats(context, state["user_id"])
    rows = list(_recent_offer_keyboard(lang).inline_keyboard)
    if suggestion is not None:
        text_out += "\n\n💡 У вас ще немає фільтра Immowelt — можна завести такий самий."
        rows.insert(0, [suggestion])
    message.reply_text(text_out, reply_markup=InlineKeyboardMarkup(rows))


def handle_private_text(update: Update, context: CallbackContext) -> bool:
    if not update.message or not update.message.text or not update.effective_user:
        return False
    user_id = int(update.effective_user.id)
    if user_id != ADMIN_ID and not is_allowed(user_id):
        return False
    text = update.message.text.strip()
    if housing_letter.handle_text(update, context):
        return True
    if housing_max.handle_text(update, context):
        return True
    if housing_tracker.handle_text(update, context):
        return True
    if housing_mappe.handle_text(update, context):
        return True
    from user_handlers import housing_card
    if housing_card.handle_text(update, context):
        return True
    if user_id != ADMIN_ID:
        lang = i18n.get_lang(user_id)
        if text == i18n.t("housing.btn.self_add", lang):
            start_self_add_flow(update, context)
            return True
        if text == i18n.t("housing.btn.self_manage", lang):
            show_self_manage(update, context)
            return True
    if text == BTN_ADMIN_ADD:
        if user_id != ADMIN_ID:
            return False
        start_admin_add_flow(update, context)
        return True
    if text == BTN_ADMIN_ACCESS_ADD:
        if user_id != ADMIN_ID:
            return False
        start_access_add_flow(update, context)
        return True
    if text == BTN_ADMIN_ACCESS_LIST:
        if user_id != ADMIN_ID:
            return False
        show_access_users(update, context)
        return True
    access_state = context.user_data.get("housing_access_admin")
    if access_state:
        if text == BTN_CANCEL:
            context.user_data.pop("housing_access_admin", None)
            update.message.reply_text("Скасовано.")
            return True
        if access_state.get("step") == "user_id":
            if not text.lstrip("-").isdigit():
                update.message.reply_text("Telegram ID має бути числом. Надішліть ID ще раз.")
                return True
            access_state["user_id"] = int(text)
            access_state["step"] = "name"
            update.message.reply_text("Надішліть імʼя або назву користувача.")
            return True
        if access_state.get("step") == "name":
            if not text:
                update.message.reply_text("Імʼя не може бути порожнім.")
                return True
            target_id = access_state["user_id"]
            display_name = text[:120]
            context.user_data.pop("housing_access_admin", None)
            context.bot_data.setdefault("housing_access_names", {})[target_id] = display_name
            update.message.reply_text(
                f"На скільки місяців відкрити доступ?\n\nКористувач: {html.escape(display_name)}\n"
                f"Telegram ID: <code>{target_id}</code>",
                parse_mode="HTML",
                reply_markup=_access_months_keyboard(target_id),
            )
            return True
    broadcast_state = context.user_data.get("housing_broadcast")
    if broadcast_state:
        if user_id != ADMIN_ID:
            return False
        if text == BTN_CANCEL:
            context.user_data.pop("housing_broadcast", None)
            update.message.reply_text("Скасовано.")
            return True
        if broadcast_state.get("step") == "text":
            if not text:
                update.message.reply_text("Текст не може бути порожнім. Надішліть ще раз.")
                return True
            broadcast_state["text"] = text
            broadcast_state["step"] = "confirm"
            count = len(user_settings_store.list_subscribed_user_ids())
            update.message.reply_text(
                f"📢 <b>Підтвердіть розсилку</b>\n\nОтримають: <b>{count}</b> користувачів.\n\n"
                f"— — —\n{text}",
                parse_mode="HTML",
                reply_markup=_broadcast_confirm_keyboard(),
            )
            return True
    state = context.user_data.get("housing_admin")
    if not state:
        return False
    # Мову діалогу задає той, хто його веде. Коли адмін заводить фільтр іншій
    # людині, `state["user_id"]` — то вже не він, і підсумок майстра приходив
    # адміну чужою мовою посеред розмови його власною.
    state["dialog_lang"] = i18n.get_lang(user_id)
    if text == BTN_CANCEL:
        context.user_data.pop("housing_admin", None)
        update.message.reply_text(i18n.t("housing.cancel.msg", i18n.get_lang(user_id)))
        return True
    if state.get("step") == "admin_target_user_id":
        if not text.lstrip("-").isdigit():
            update.message.reply_text("Telegram ID має бути числом. Надішліть ID ще раз.")
            return True
        state["user_id"] = int(text)
        state["step"] = "sources"
        state["sources_selected"] = list(AVAILABLE_SOURCE_KEYS)
        state["coops_selected"] = list(COOP_KEYS)
        sources_text, sources_keyboard = _sources_screen(state)
        update.message.reply_text(sources_text, parse_mode="HTML", reply_markup=sources_keyboard)
        return True
    if state.get("step") == "admin_view_user_id":
        target = _parse_user_ref(text)
        if target is None:
            update.message.reply_text("Не знайшов такого користувача. Надішліть Telegram ID (число) або @username.")
            return True
        context.user_data.pop("housing_admin", None)
        show_admin_user_filters(update, context, target)
        return True
    if state.get("step") == "sources":
        lang = i18n.get_lang(user_id)
        update.message.reply_text(
            i18n.t("housing.wizard.pick_sources_hint", lang),
            reply_markup=_sources_screen(state, lang)[1],
        )
        return True
    if state.get("mode") == "propotsdam":
        return _handle_propot_flow(update, context, state, text)
    if state.get("mode") == "semmelhaack":
        return _handle_semmelhaack_flow(update, context, state, text)
    if state.get("mode") == "schoba":
        return _handle_schoba_flow(update, context, state, text)
    if state.get("mode") == "regiomakler":
        return _handle_regiomakler_flow(update, context, state, text)
    if state.get("mode") == "kleinanzeigen":
        return _handle_kleinanzeigen_flow(update, context, state, text)
    if state.get("mode") == "locals":
        return _handle_locals_flow(update, context, state, text)
    if state.get("mode") == "karlmarx":
        return _handle_karlmarx_flow(update, context, state, text)
    if state.get("mode") == "vonovia":
        return _handle_vonovia_flow(update, context, state, text)
    if state.get("mode") == "multi":
        return _handle_multi_flow(update, context, state, text)
    return _handle_immowelt_flow(update, context, state, text)


def _toggle_district(update: Update, context: CallbackContext, district: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "propotsdam" or state.get("step") != "districts":
        query.answer()
        return
    selected = list(state.get("districts_selected") or [])
    if district in selected:
        selected.remove(district)
    else:
        selected.append(district)
    state["districts_selected"] = selected
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(_district_text(selected, lang), parse_mode="HTML", reply_markup=_district_keyboard(selected, lang))


def _finish_districts(update: Update, context: CallbackContext, all_districts: bool = False) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "propotsdam" or state.get("step") != "districts":
        query.answer()
        return
    selected = [] if all_districts else list(state.get("districts_selected") or [])
    state["districts"] = propotsdam_store.normalize_districts(",".join(selected))
    first_key = PROPOT_CRITERIA_KEYS[0]
    state["step"] = first_key
    query.answer()
    _edit_field_prompt(query, _field_prompt(state, PROPOT_CRITERIA_FIELDS, first_key, i18n.get_lang(update.effective_user.id)), i18n.get_lang(update.effective_user.id), field_key=first_key)


def _toggle_source(update: Update, context: CallbackContext, source_key: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    is_coop = source_key in COOP_KEYS and state.get("coops_selected") is not None
    if state.get("step") != "sources" or (source_key not in AVAILABLE_SOURCE_KEYS and not is_coop):
        query.answer()
        return
    field = "coops_selected" if is_coop else "sources_selected"
    selected = list(state.get(field) or [])
    if source_key in selected:
        selected.remove(source_key)
    else:
        selected.append(source_key)
    state[field] = selected
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    text, keyboard = _sources_screen(state, lang)
    query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)


def _multi_district_keyboard(state: dict, selected, lang: str = "uk") -> InlineKeyboardMarkup:
    selected = set(selected or [])
    districts = _canonical_districts(state.get("sources_selected") or [])
    rows = []
    for district in districts:
        mark = "✅" if district in selected else "☐"
        rows.append([InlineKeyboardButton(f"{mark} {district}", callback_data=f"housing:multi_district:{district}")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.done", lang), callback_data="housing:multi_district_done")])
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.all_districts", lang), callback_data="housing:multi_district_all")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:multi_cancel")])
    return InlineKeyboardMarkup(rows)


def _multi_district_text(selected, lang: str = "uk") -> str:
    selected = selected or []
    suffix = ", ".join(selected) if selected else i18n.t("housing.describe.all_districts", lang)
    return i18n.t("housing.district.text", lang, title=i18n.t("housing.district.title_multi", lang), selection=html.escape(suffix))


def _finish_sources(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("step") != "sources":
        query.answer()
        return
    selected = list(state.get("sources_selected") or [])
    if not selected:
        query.answer(i18n.t("housing.toast.pick_a_source", i18n.get_lang(update.effective_user.id)), show_alert=True)
        return
    state["mode"] = "multi"
    state["districts_selected"] = []
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    if any(source in DISTRICT_AWARE_SOURCES for source in selected):
        state["step"] = "districts"
        query.edit_message_text(
            _multi_district_text([], lang), parse_mode="HTML", reply_markup=_multi_district_keyboard(state, [], lang)
        )
        return
    # Жодне обране джерело не знає районів (лише SEMMELHAACK) — крок вибору
    # району тут нема сенсу показувати, він однаково нічого не відфільтрує.
    _ask_jobcenter(query, state, lang)


def _toggle_multi_district(update: Update, context: CallbackContext, district: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "districts":
        query.answer()
        return
    selected = list(state.get("districts_selected") or [])
    if district in selected:
        selected.remove(district)
    else:
        selected.append(district)
    state["districts_selected"] = selected
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(
        _multi_district_text(selected, lang), parse_mode="HTML", reply_markup=_multi_district_keyboard(state, selected, lang)
    )


def _finish_multi_districts(update: Update, context: CallbackContext, all_districts: bool = False) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "districts":
        query.answer()
        return
    if all_districts:
        state["districts_selected"] = []
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    if "immowelt" in (state.get("sources_selected") or []) or housing_wg_link.source_enabled(update.effective_user.id):
        _ask_property_types(query, state, lang, update.effective_user.id)
        return
    _ask_jobcenter(query, state, lang)


def _property_types_keyboard(selected, lang: str = "uk") -> InlineKeyboardMarkup:
    selected = set(selected or [])
    rows = [
        [InlineKeyboardButton(
            ("✅ " if key in selected else "☐ ") + i18n.t(f"housing.ptype.{key}", lang),
            callback_data=f"housing:ptype:{key}",
        )]
        for key in PROPERTY_TYPE_KEYS
    ]
    rows.append([InlineKeyboardButton(i18n.t("housing.btn.done", lang), callback_data="housing:ptype_done")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:multi_cancel")])
    return InlineKeyboardMarkup(rows)


def _ask_property_types(query, state: dict, lang: str, user_id: int = 0) -> None:
    """Квартири / будинки / кімнати в WG — лише для Immowelt; спершу позначені всі."""
    if state.get("property_types_selected") is None:
        state["property_types_selected"] = list(PROPERTY_TYPE_KEYS)
    state["step"] = "property_types"
    query.edit_message_text(
        housing_wg_link.type_question(user_id, lang), parse_mode="HTML",
        reply_markup=_property_types_keyboard(state["property_types_selected"], lang),
    )


def _toggle_property_type(update: Update, context: CallbackContext, key: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "property_types" or key not in PROPERTY_TYPE_KEYS:
        query.answer()
        return
    selected = list(state.get("property_types_selected") or [])
    if key in selected:
        selected.remove(key)
    else:
        selected.append(key)
    state["property_types_selected"] = selected
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(
        housing_wg_link.type_question(update.effective_user.id, lang), parse_mode="HTML",
        reply_markup=_property_types_keyboard(selected, lang),
    )


def _finish_property_types(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "property_types":
        query.answer()
        return
    lang = i18n.get_lang(update.effective_user.id)
    if not state.get("property_types_selected"):
        query.answer(i18n.t("housing.toast.pick_a_property_type", lang), show_alert=True)
        return
    query.answer()
    _ask_jobcenter(query, state, lang)


# Опалення в Bruttokaltmiete не входить, а портали, що знають лише повну
# оренду (ProPotsdam Gesamtmiete, Karl Marx Warmmiete), рахують його всередині
# ціни. Щоб такі квартири не відсікались, тепла межа = ліміт Jobcenter + оцінка
# опалення на граничну площу. 1,50 €/м² — середина типових 1,2–1,8 €/м² для
# Потсдама 2025–26; Jobcenter оплачує опалення окремо, тож це не його ліміт,
# а лише запас, щоб тепла ціна не обрізала те, що проходить по холодній.
JOBCENTER_HEATING_EUR_PER_M2 = 1.50
JOBCENTER_HOUSEHOLD_CHOICES = (1, 2, 3, 4, 5, 6)


def jobcenter_limits(persons: int) -> tuple:
    """(м², Bruttokaltmiete €, тепла межа €) для домогосподарства з `persons` осіб."""
    persons = max(1, int(persons))
    if persons in JOBCENTER_LIMITS:
        area, price = JOBCENTER_LIMITS[persons]
    else:
        base_area, base_price = JOBCENTER_LIMITS[max(JOBCENTER_LIMITS)]
        extra = persons - max(JOBCENTER_LIMITS)
        area = base_area + JOBCENTER_EXTRA_PERSON[0] * extra
        price = round(base_price + JOBCENTER_EXTRA_PERSON[1] * extra, 2)
    warm = round(price + area * JOBCENTER_HEATING_EUR_PER_M2, 2)
    return area, price, warm


def _format_eur(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")


def _jobcenter_keyboard(lang: str = "uk") -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            i18n.t("housing.jobcenter.btn_persons", lang, n=n), callback_data=f"housing:jc:{n}",
        )
        for n in JOBCENTER_HOUSEHOLD_CHOICES
    ]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton(i18n.t("housing.jobcenter.btn_no", lang), callback_data="housing:jc:no")])
    rows.append([InlineKeyboardButton(BTN_CANCEL, callback_data="housing:multi_cancel")])
    return InlineKeyboardMarkup(rows)


def _ask_jobcenter(query, state: dict, lang: str) -> None:
    """Питає, чи платить за житло Jobcenter, перед екраном «Про що спитати?».

    Більшість людей, що шукають через бота, мають ліміт Jobcenter і вводили
    його руками — часто старими цифрами або не в те поле. Тут досить
    назвати, скільки осіб житиме, і межі ціни стануть самі.
    """
    state["step"] = "jobcenter"
    query.edit_message_text(
        i18n.t("housing.jobcenter.question", lang), parse_mode="HTML", reply_markup=_jobcenter_keyboard(lang),
    )


def _answer_jobcenter(update: Update, context: CallbackContext, raw: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "jobcenter":
        query.answer()
        return
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    if raw == "no":
        # Людина могла спершу обрати Jobcenter, повернутись назад і
        # передумати — тоді прибираємо й поставлені ним межі.
        if state.pop("jobcenter_household", None):
            for key in ("max_price_eur", "max_price_warm_eur", "criteria_selected"):
                state.pop(key, None)
            try:
                housing_journey_store.set_household(int(state["user_id"]), None)
            except Exception:
                logger.exception("Could not clear the Jobcenter household of %s", state.get("user_id"))
    else:
        try:
            persons = int(raw)
        except ValueError:
            return
        area, price, warm = jobcenter_limits(persons)
        state["jobcenter_household"] = persons
        # Холодна межа = сам ліміт: Kaltmiete завжди не більша за
        # Bruttokaltmiete, тож усе, що Jobcenter оплатить, під неї пройде.
        state["max_price_eur"] = price
        state["max_price_warm_eur"] = warm
        # Ціна вже стоїть — питати її вдруге не треба; кімнати лишаємо
        # позначеними, решту людина може додати сама.
        state["criteria_selected"] = ["min_rooms"]
        try:
            housing_journey_store.set_household(int(state["user_id"]), persons)
        except Exception:
            logger.exception("Could not save the Jobcenter household of %s", state.get("user_id"))
    state["step"] = "criteria_picker"
    query.edit_message_text(_criteria_picker_text(state, lang), parse_mode="HTML", reply_markup=_criteria_picker_keyboard(state, lang))


def _toggle_criteria_field(update: Update, context: CallbackContext, field_key: str) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "criteria_picker" or field_key not in CRITERIA_PICKER_KEYS:
        query.answer()
        return
    selected = _selected_criteria(state)
    if field_key in selected:
        selected.discard(field_key)
    else:
        selected.add(field_key)
    state["criteria_selected"] = list(selected)
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)
    query.edit_message_text(_criteria_picker_text(state, lang), parse_mode="HTML", reply_markup=_criteria_picker_keyboard(state, lang))


def _finish_criteria_picker(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    if state.get("mode") != "multi" or state.get("step") != "criteria_picker":
        query.answer()
        return
    lang = i18n.get_lang(update.effective_user.id)
    state["criteria_selected"] = list(_selected_criteria(state))
    next_key = _next_multi_key(state, "criteria_picker")
    query.answer()
    if next_key is None:
        _finalize_multi_filter(query.message, context, state)
        return
    state["step"] = next_key
    _edit_field_prompt(query, _field_prompt(state, _multi_key_fields(state, next_key), next_key, lang), lang, field_key=next_key)


def _finalize_multi_filter(message, context: CallbackContext, state: dict) -> None:
    """Зберігає фільтр одразу в усіх обраних джерелах — окремим записом у кожному.

    Immowelt і ProPotsdam зберігають фільтри у різних сховищах (перший — через
    HTTP-приймач check-Wohnung, другий — у власній таблиці бота), тож єдиного
    «мультипортального» запису нема: район/кімнати/площу користувач ввів раз,
    а зберігаємо це двома незалежними фільтрами, кожен зі своєю оренду.
    """
    sources = state.get("sources_selected") or []
    districts = list(state.get("districts_selected") or [])
    results = []
    # Редагування — це той самий майстер від початку: старі записи площадок
    # прибираємо перед створенням нових, інакше перевірка на дублі нижче
    # знайшла б їх і нічого не завела.
    replaced = None
    if state.get("replace_search_id"):
        replaced = housing_search_store.get(int(state["replace_search_id"]), int(state["user_id"]))
        if replaced:
            for source, filter_id in replaced["members"]:
                _delete_one_filter(source, filter_id, int(state["user_id"]))
    # Один запит на джерело — і далі кожен блок лише звіряється з готовим
    # списком, замість ходити по фільтри знову (Immowelt — узагалі по мережі).
    existing = _existing_filters_by_source(int(state["user_id"]), sources)
    duplicates = set()
    if "immowelt" in sources:
        criteria = {
            "districts": districts,
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            # Частину оголошень Immowelt публікує з повною орендою (Warmmiete).
            # Без цієї межі приймач не мав з чим її порівняти й пропускав
            # квартиру за 1790 € warm до фільтра «до 562 € холодна».
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        property_types = normalize_property_types(state.get("property_types_selected"))
        if property_types:
            # Порожньо в приймачі й так означає «усе», тож шлемо лише звужений вибір.
            criteria["property_types"] = list(property_types)
        title = _auto_title("immowelt", criteria)
        filter_id = _duplicate_filter_id(existing, "immowelt", criteria)
        if filter_id is not None:
            duplicates.add("immowelt")
            results.append(("immowelt", filter_id, criteria, None))
        else:
            try:
                payload = _request("POST", "/api/housing/filters", json={
                    "user_id": state["user_id"], "title": title, **criteria,
                })
                results.append(("immowelt", payload.get("filter_id"), criteria, None))
            except Exception as exc:
                logger.exception("Could not save Immowelt filter from the multi-source wizard")
                results.append(("immowelt", None, criteria, str(exc)))
    if "propotsdam" in sources:
        propot_districts = (
            _translate_districts(districts, IMMOWELT_TO_PROPOT_DISTRICT, set(PROPOT_DISTRICTS))
            if "immowelt" in sources else districts
        )
        criteria = {
            "districts": propot_districts,
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("propotsdam", criteria)
        filter_id = _duplicate_filter_id(existing, "propotsdam", criteria)
        if filter_id is not None:
            duplicates.add("propotsdam")
        else:
            filter_id = propotsdam_store.create_filter(
                user_id=state["user_id"], title=title,
                districts=propotsdam_store.normalize_districts(",".join(propot_districts)),
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                # Gesamtmiete порталу — та сама повна оренда, яку майстер питає один раз.
                min_total_rent_eur=state.get("min_price_warm_eur"), max_total_rent_eur=state.get("max_price_warm_eur"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
            )
            _sync_propot_filters()
        results.append(("propotsdam", filter_id, criteria, None))
    if "semmelhaack" in sources:
        # Без районів — фільтр тут лише кімнати/площа/ціна, яку могли вже
        # запитати спільно з Immowelt (обидва рахують Kaltmiete).
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("semmelhaack", criteria)
        filter_id = _duplicate_filter_id(existing, "semmelhaack", criteria)
        if filter_id is not None:
            duplicates.add("semmelhaack")
        else:
            filter_id = semmelhaack_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
                # Джерело публікує обидві ціни, тож застосовує обидві межі.
                min_price_warm_eur=state.get("min_price_warm_eur"),
                max_price_warm_eur=state.get("max_price_warm_eur"),
            )
        results.append(("semmelhaack", filter_id, criteria, None))
    if "schoba" in sources:
        # Так само без районів; ціна теж холодна оренда — могла піти в те
        # саме спільне запитання, що й Immowelt/SEMMELHAACK.
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("schoba", criteria)
        filter_id = _duplicate_filter_id(existing, "schoba", criteria)
        if filter_id is not None:
            duplicates.add("schoba")
        else:
            filter_id = schoba_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
            )
        results.append(("schoba", filter_id, criteria, None))
    if "regiomakler" in sources:
        # Так само без районів; ціна теж холодна оренда (Kaltmiete).
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("regiomakler", criteria)
        filter_id = _duplicate_filter_id(existing, "regiomakler", criteria)
        if filter_id is not None:
            duplicates.add("regiomakler")
        else:
            filter_id = regiomakler_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
                # Джерело публікує обидві ціни, тож застосовує обидві межі.
                min_price_warm_eur=state.get("min_price_warm_eur"),
                max_price_warm_eur=state.get("max_price_warm_eur"),
            )
        results.append(("regiomakler", filter_id, criteria, None))
    if "locals" in sources:
        # Так само без районів; ціна теж холодна оренда (Kaltmiete).
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("locals", criteria)
        filter_id = _duplicate_filter_id(existing, "locals", criteria)
        if filter_id is not None:
            duplicates.add("locals")
        else:
            filter_id = locals_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
            )
        results.append(("locals", filter_id, criteria, None))
    if "kleinanzeigen" in sources:
        # Ціна оголошення тут — поле категорії «Kaltmiete» самої площадки
        # (видно з її ж фільтра пошуку), тож це те саме холодне питання.
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("kleinanzeigen", criteria)
        filter_id = _duplicate_filter_id(existing, "kleinanzeigen", criteria)
        if filter_id is not None:
            duplicates.add("kleinanzeigen")
        else:
            filter_id = kleinanzeigen_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
            )
        results.append(("kleinanzeigen", filter_id, criteria, None))
    if "karlmarx" in sources:
        # Картка називає ціну Warmmiete — це повна оренда, спільне друге питання.
        # Холодну межу теж зберігаємо: коли людина задала лише її, матчинг
        # оцінює з неї стелю повної (rent_bounds), а не пропускає будь-яку ціну.
        criteria = {
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("karlmarx", criteria)
        filter_id = _duplicate_filter_id(existing, "karlmarx", criteria)
        if filter_id is not None:
            duplicates.add("karlmarx")
        else:
            filter_id = karlmarx_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                max_price_eur=state.get("max_price_eur"),
                min_price_warm_eur=state.get("min_price_warm_eur"), max_price_warm_eur=state.get("max_price_warm_eur"),
            )
        results.append(("karlmarx", filter_id, criteria, None))
    if "vonovia" in sources:
        # Без районів. Каталог порталу друкує Kaltmiete, а сторінка оголошення
        # — Warmmiete, тож застосовуються обидві межі: це те саме одне питання
        # про холодну і те саме одне про повну, що й для сусідів.
        criteria = {
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("vonovia", criteria)
        filter_id = _duplicate_filter_id(existing, "vonovia", criteria)
        if filter_id is not None:
            duplicates.add("vonovia")
        else:
            filter_id = vonovia_store.create_filter(
                user_id=state["user_id"], title=title,
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
                min_price_warm_eur=state.get("min_price_warm_eur"),
                max_price_warm_eur=state.get("max_price_warm_eur"),
            )
        results.append(("vonovia", filter_id, criteria, None))
    if "immoscout" in sources:
        # Райони — ті, що людина обрала (назви Immowelt чи ProPotsdam): ImmoScout24
        # дрібніше ділить їх («Babelsberg Nord»), див. immoscout_matching.
        criteria = {
            "districts": districts,
            "min_price_eur": state.get("min_price_eur"),
            "max_price_eur": state.get("max_price_eur"),
            "min_price_warm_eur": state.get("min_price_warm_eur"),
            "max_price_warm_eur": state.get("max_price_warm_eur"),
            "min_rooms": state.get("min_rooms"),
            "max_rooms": state.get("max_rooms"),
            "min_area_m2": state.get("min_area_m2"),
            "max_area_m2": state.get("max_area_m2"),
        }
        title = _auto_title("immoscout", criteria)
        filter_id = _duplicate_filter_id(existing, "immoscout", criteria)
        if filter_id is not None:
            duplicates.add("immoscout")
        else:
            filter_id = immoscout_store.create_filter(
                user_id=state["user_id"], title=title, districts=",".join(districts),
                min_rooms=state.get("min_rooms"), max_rooms=state.get("max_rooms"),
                min_area_m2=state.get("min_area_m2"), max_area_m2=state.get("max_area_m2"),
                min_price_eur=state.get("min_price_eur"), max_price_eur=state.get("max_price_eur"),
                min_price_warm_eur=state.get("min_price_warm_eur"),
                max_price_warm_eur=state.get("max_price_warm_eur"),
            )
        results.append(("immoscout", filter_id, criteria, None))
    context.user_data.pop("housing_admin", None)
    lang = _dialog_lang(state)
    user_id = int(state["user_id"])
    # Усі записи площадок цього проходу — один фільтр для людини.
    members = [
        (source, int(filter_id)) for source, filter_id, _criteria, error in results
        if not error and source not in duplicates and filter_id is not None
    ]
    coops = [key for key in (state.get("coops_selected") or []) if key in COOP_KEYS]
    if replaced:
        housing_search_store.delete(replaced["search_id"], user_id)
    search_id = None
    criteria = _search_criteria_from_state(state)
    if members:
        if replaced and "wg_rooms" in replaced["criteria"]:      # кнопка «показувати кімнати» переживає зміну фільтра
            criteria["wg_rooms"] = replaced["criteria"]["wg_rooms"]
        search_id = housing_search_store.create(user_id, criteria, members, coops)
    _sync_coop_subscriptions(user_id)

    if search_id is not None:
        number = next(
            (index for index, search in enumerate(housing_search_store.list_for_user(user_id), 1)
             if search["search_id"] == search_id),
            1,
        )
        lines = [
            i18n.t("housing.finalize.search_updated" if replaced else "housing.finalize.multi_title", lang), "",
            _search_card(number, criteria, [source for source, _ in members], coops, lang),
        ]
    elif duplicates:
        lines = [i18n.t("housing.finalize.already_exists", lang)]
    else:
        lines = [i18n.t("housing.finalize.nothing_saved", lang)]
    errors = [
        i18n.t(
            "housing.finalize.multi_error", lang,
            icon=SOURCE_ICON[source], label=SOURCE_LABEL[source], error=html.escape(error),
        )
        for source, _filter_id, _criteria, error in results if error
    ]
    if errors:
        lines.extend([""] + errors)
    created = [
        (source, filter_id) for source, filter_id, _criteria, error in results
        if not error and source not in duplicates and source in _LOCAL_SOURCE_MODULES
    ]
    rows = [[InlineKeyboardButton(i18n.t("housing.btn.back_to_monitor", lang), callback_data="housing:menu")]]
    if created:
        _offer_recent_matches(context, created)
        rows = list(_recent_offer_keyboard(lang).inline_keyboard) + rows
    if any(not error for _source, _filter_id, _criteria, error in results):
        _maybe_send_first_filter_congrats(context, state["user_id"])
    _after_filter_saved(context, state["user_id"], [
        (source, filter_id, source_criteria) for source, filter_id, source_criteria, error in results
        if not error and source not in duplicates
    ], edited=bool(replaced), search_id=search_id)
    message.reply_text(
        "\n".join(lines), parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
    )


class _PresetTextMessage:
    """Прикидається справжнім `update.message` з обраним числом як текстом.

    Кнопка-пресет — не окрема логіка, а те саме число, яке людина могла б
    набрати сама: `handle_private_text` і всі 9 майстрів `_handle_*_flow`
    вміють обробляти лише текстове повідомлення (`update.message.text`), а
    callback-запит його не має. Обгортка підміняє тільки `.text` і
    `.reply_text`, решту атрибутів (chat, from_user тощо) віддає
    оригінальному повідомленню — так один і той самий шлях валідації й
    переходу кроку працює для введення руками і для кнопки, без дублювання
    в кожному з майстрів.
    """

    def __init__(self, real_message, text: str) -> None:
        self._real = real_message
        self.text = text

    def reply_text(self, *args, **kwargs):
        return self._real.reply_text(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _PresetUpdate:
    """Підставний Update лише для внутрішнього виклику `handle_private_text`.

    Раніше тап писав `update.message` прямо в справжній Update — і цим
    ламав диспетчер: наш `callback_handler` живе в групі 0, а
    `anonymous_posts.private_text_handler` (звичайний MessageHandler на
    приватний текст) — у групі 1. Диспетчер після групи 0 бере ТОЙ САМИЙ,
    уже змінений нами update, бачить у ньому справжнє текстове
    повідомлення «-» у приватному чаті, фільтр збігається — і той самий
    «-» проганявся майстром ДРУГИЙ раз, уже по наступному кроку. Через це
    один тап «Пропустити» на мінімумі пропускав заразом і максимум.

    Тому справжній Update не чіпаємо взагалі: підміна живе тільки тут і
    далі групи 0 не потрапляє.
    """

    def __init__(self, real_update, message) -> None:
        self._real = real_update
        self.message = message
        self.effective_message = message

    def __getattr__(self, name):
        return getattr(self._real, name)


def _handle_preset_tap(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not is_allowed(int(user.id)):
        if query:
            query.answer()
        return
    try:
        _, _, field_key, raw_value = query.data.split(":", 3)
    except ValueError:
        query.answer()
        return
    state = context.user_data.get("housing_admin")
    if not state or state.get("step") != field_key:
        # Питання вже неактуальне — людина або відповіла вручну, або пішла
        # далі своїм шляхом; стара кнопка на старому повідомленні лишається
        # тапабельною, і без цієї перевірки натискання її зараз перезаписало
        # б поточний, зовсім інший крок майстра.
        query.answer("Це питання вже неактуальне.")
        return
    query.answer()
    try:
        query.edit_message_reply_markup(reply_markup=None)
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            raise
    except Exception:
        pass
    # Саме _PresetUpdate, а не запис у справжній `update` — інакше наступна
    # група обробників побачить цей же update як звичайне текстове
    # повідомлення й прожене відповідь удруге (див. _PresetUpdate).
    handle_private_text(_PresetUpdate(update, _PresetTextMessage(query.message, raw_value)), context)


def _step_back(update: Update, context: CallbackContext) -> None:
    """Одна кнопка «⬅ Назад» на всі майстри числових питань.

    Куди саме веде «назад» — вирішує сам обробник, а не сам callback: крок
    завжди один і той самий (попереднє поле того самого списку, або, для
    першого поля списку, попередній екран — райони чи портали).
    """
    query = update.callback_query
    state = context.user_data.get("housing_admin") or {}
    mode = state.get("mode")
    step = state.get("step")
    query.answer()
    lang = i18n.get_lang(update.effective_user.id)

    if mode == "immowelt" and step in IMMOWELT_CRITERIA_KEYS:
        idx = IMMOWELT_CRITERIA_KEYS.index(step)
        if idx == 0:
            state["step"] = "districts"
            query.edit_message_text(
                _immowelt_district_text(state.get("districts_selected"), lang), parse_mode="HTML",
                reply_markup=_immowelt_district_keyboard(state.get("districts_selected"), lang),
            )
            return
        prev_key = IMMOWELT_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, IMMOWELT_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "propotsdam" and step in PROPOT_CRITERIA_KEYS:
        idx = PROPOT_CRITERIA_KEYS.index(step)
        if idx == 0:
            state["step"] = "districts"
            query.edit_message_text(
                _district_text(state.get("districts_selected"), lang), parse_mode="HTML",
                reply_markup=_district_keyboard(state.get("districts_selected"), lang),
            )
            return
        prev_key = PROPOT_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, PROPOT_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "semmelhaack" and step in SEMM_CRITERIA_KEYS:
        idx = SEMM_CRITERIA_KEYS.index(step)
        if idx == 0:
            # Перше поле цього майстра — редагування вже відкрите на
            # конкретному фільтрі, повертатись до вибору джерел нема куди.
            return
        prev_key = SEMM_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, SEMM_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "schoba" and step in SCHOBA_CRITERIA_KEYS:
        idx = SCHOBA_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = SCHOBA_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, SCHOBA_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "regiomakler" and step in REGIOMAKLER_CRITERIA_KEYS:
        idx = REGIOMAKLER_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = REGIOMAKLER_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, REGIOMAKLER_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "kleinanzeigen" and step in KLEINANZEIGEN_CRITERIA_KEYS:
        idx = KLEINANZEIGEN_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = KLEINANZEIGEN_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, KLEINANZEIGEN_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "locals" and step in LOCALS_CRITERIA_KEYS:
        idx = LOCALS_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = LOCALS_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, LOCALS_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "karlmarx" and step in KARLMARX_CRITERIA_KEYS:
        idx = KARLMARX_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = KARLMARX_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, KARLMARX_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode == "vonovia" and step in VONOVIA_CRITERIA_KEYS:
        idx = VONOVIA_CRITERIA_KEYS.index(step)
        if idx == 0:
            return
        prev_key = VONOVIA_CRITERIA_KEYS[idx - 1]
        state["step"] = prev_key
        _edit_field_prompt(query, _field_prompt(state, VONOVIA_CRITERIA_FIELDS, prev_key, lang), lang, field_key=prev_key)
        return
    if mode in ("immowelt", "propotsdam") and step in ("clone_price_min", "clone_price_max"):
        # Клон переносить район/кімнати/площу без питань — до них нема куди
        # повертатись, лишились тільки самі два питання про оренду.
        if step == "clone_price_max":
            state["step"] = "clone_price_min"
            fields = (
                [IMMOWELT_CRITERIA_BY_KEY["min_price_eur"]] if mode == "immowelt"
                else [PROPOT_CRITERIA_BY_KEY["min_total_rent_eur"]]
            )
            query.edit_message_text(_field_prompt(state, fields, fields[0]["key"], lang), parse_mode="HTML")
        return
    if mode == "multi":
        if step in SHARED_CRITERIA_KEYS or step in PRICE_STEP_PROMPTS:
            prev_key = _prev_multi_key(state, step)
            if prev_key is None:
                state["step"] = "criteria_picker"
                query.edit_message_text(_criteria_picker_text(state, lang), parse_mode="HTML", reply_markup=_criteria_picker_keyboard(state, lang))
                return
            state["step"] = prev_key
            _edit_field_prompt(query, _field_prompt(state, _multi_key_fields(state, prev_key), prev_key, lang), lang, field_key=prev_key)
            return
        if step == "criteria_picker":
            sources = state.get("sources_selected") or []
            if any(source in DISTRICT_AWARE_SOURCES for source in sources):
                state["step"] = "districts"
                query.edit_message_text(
                    _multi_district_text(state.get("districts_selected"), lang), parse_mode="HTML",
                    reply_markup=_multi_district_keyboard(state, state.get("districts_selected"), lang),
                )
            else:
                state["step"] = "sources"
                text, keyboard = _sources_screen(state, lang)
                query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            return
        if step == "districts":
            state["step"] = "sources"
            text, keyboard = _sources_screen(state, lang)
            query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            return


def _handle_multi_flow(update: Update, context: CallbackContext, state: dict, text: str) -> bool:
    step = state.get("step")
    if step == "districts":
        lang = i18n.get_lang(update.effective_user.id)
        update.message.reply_text(
            i18n.t("housing.wizard.pick_districts_hint", lang),
            reply_markup=_multi_district_keyboard(state, state.get("districts_selected"), lang),
        )
        return True
    if step == "property_types":
        lang = i18n.get_lang(update.effective_user.id)
        update.message.reply_text(
            i18n.t("housing.wizard.pick_criteria_hint", lang),
            reply_markup=_property_types_keyboard(state.get("property_types_selected"), lang),
        )
        return True
    if step == "criteria_picker":
        lang = i18n.get_lang(update.effective_user.id)
        update.message.reply_text(
            i18n.t("housing.wizard.pick_criteria_hint", lang),
            reply_markup=_criteria_picker_keyboard(state, lang),
        )
        return True
    if step in SHARED_CRITERIA_BY_KEY or step in PRICE_STEP_PROMPTS:
        spec = SHARED_CRITERIA_BY_KEY.get(step) or PRICE_STEP_FIELDS[step]
        lang = i18n.get_lang(update.effective_user.id)
        value = _parse_single_number(text)
        if value is _INVALID_NUMBER:
            update.message.reply_text(_invalid_number_text(spec, lang), parse_mode="HTML")
            return True
        if _violates_sibling_bound(state, step, value):
            update.message.reply_text(_min_over_max_text(spec, lang), parse_mode="HTML")
            return True
        state[step] = value
        next_key = _next_multi_key(state, step)
        if next_key is None:
            _finalize_multi_filter(update.message, context, state)
            return True
        state["step"] = next_key
        _reply_field_prompt(update.message, _field_prompt(state, _multi_key_fields(state, next_key), next_key, lang), lang, field_key=next_key)
        return True
    return False


class _MediaQuery:
    """Кнопка під фото (графік статистики, тижнева зведення, квартира з одним
    фото): текст такого повідомлення редагувати не можна - Telegram відповідає
    «There is no text in the message to edit», і кнопка «зависала». Тут
    edit_message_text надсилає новий текст окремим повідомленням, усе інше
    йде до справжнього запиту."""

    def __init__(self, query, bot):
        self._query = query
        self._bot = bot

    def __getattr__(self, name):
        return getattr(self._query, name)

    def edit_message_text(self, text, parse_mode=None, reply_markup=None, disable_web_page_preview=None, **_):
        return self._bot.send_message(
            chat_id=self._query.message.chat_id, text=text, parse_mode=parse_mode,
            reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview,
        )


class _MediaUpdate:
    def __init__(self, update, query):
        self._update = update
        self.callback_query = query

    def __getattr__(self, name):
        return getattr(self._update, name)


def handle_callback(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    message = getattr(query, "message", None)
    if message is not None and getattr(message, "text", "") is None:
        update = _MediaUpdate(update, _MediaQuery(query, context.bot))
    _handle_callback(update, context)


def _handle_callback(update: Update, context: CallbackContext) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    if housing_payment.handle_callback(update, context):
        return
    if (housing_found.handle_callback(update, context) or housing_winback.handle_callback(update, context)
            or housing_pay_survey.handle_callback(update, context)):
        return
    if query.data == housing_referral.CALLBACK:
        housing_referral.show_menu(update, context)
        return
    if query.data == "housing:menu":
        query.answer()
        show_menu(update, context, edit=True)
    elif query.data == "housing:web":
        # 27.11.2026: сайт «Потсдам» (вхід одноразовим кодом) і, поруч, старий кабінет зі зміною фільтрів.
        from user_handlers import housing_site
        housing_site.site_callback(update, context)
    elif query.data == "housing:status":
        query.answer()
        show_monitoring_status(update, context, edit=True)
    elif query.data == "housing:lang:menu":
        query.answer()
        query.edit_message_text(
            "🌐 Оберіть мову / Выберите язык / Sprache wählen",
            reply_markup=_lang_picker_keyboard(),
        )
    elif query.data.startswith("housing:lang:set:"):
        lang = query.data.split(":")[3]
        if lang in i18n.SUPPORTED_LANGS:
            user_settings_store.set_language(update.effective_user.id, lang)
            query.answer(i18n.LANG_LABELS[lang])
        else:
            query.answer()
        show_menu(update, context, edit=True)
    elif query.data == "housing:admin":
        query.answer()
        show_admin(update, context, edit=True)
    elif query.data == "housing:add":
        query.answer()
        start_admin_add_flow(update, context, edit=True)
    elif query.data == "housing:broadcast":
        query.answer()
        start_broadcast_flow(update, context, edit=True)
    elif query.data == "housing:broadcast_cancel":
        query.answer()
        if update.effective_user and int(update.effective_user.id) == ADMIN_ID:
            context.user_data.pop("housing_broadcast", None)
            query.edit_message_text("Скасовано.")
    elif query.data in ("housing:broadcast_send", "housing:broadcast_send_buy"):
        if not update.effective_user or int(update.effective_user.id) != ADMIN_ID:
            query.answer()
        else:
            state = context.user_data.pop("housing_broadcast", None)
            broadcast_text = (state or {}).get("text")
            if not broadcast_text:
                query.answer()
            else:
                query.answer("Розсилаю…")
                result = _send_broadcast(context, broadcast_text, buy_button=query.data.endswith("_buy"))
                query.edit_message_text(
                    f"📢 Розсилку завершено.\n\nНадіслано: {result['sent']}\nНе вдалося: {result['failed']}",
                )
    elif query.data == "housing:faq":
        query.answer()
        show_faq(update, context, edit=True)
    elif query.data == "housing:stats":
        query.answer()
        show_stats_menu(update, context, edit=True)
    elif query.data.startswith("housing:stats:"):
        send_stats_dashboard(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:access_request":
        request_access(update, context)
    elif query.data == "housing:trial_start":
        start_trial(update, context)
    elif query.data.startswith("housing:access_grant:"):
        _resolve_access_request(update, context, grant=True)
    elif query.data.startswith("housing:access_deny:"):
        _resolve_access_request(update, context, grant=False)
    elif query.data == "housing:access_add":
        query.answer()
        start_access_add_flow(update, context, edit=True)
    elif query.data == "housing:access_list":
        query.answer()
        show_access_users(update, context, edit=True)
    elif query.data.startswith("housing:access_delete_confirm:"):
        target_id = int(query.data.split(":")[2])
        confirm_access_delete(update, context, target_id)
    elif query.data.startswith("housing:access_delete:"):
        target_id = int(query.data.split(":")[2])
        start_access_delete_flow(update, context, target_id)
    elif query.data.startswith("housing:access_months:"):
        _finalize_access_grant(update, context)
    elif query.data.startswith("housing:access_renew:"):
        _start_access_renewal(update, context)
    elif query.data.startswith("housing:access_continue:"):
        _handle_access_continue(update, context)
    elif query.data.startswith("housing:access_stop:"):
        _handle_access_stop(update, context)
    elif query.data.startswith("housing:recent:"):
        raw_hours = query.data.split(":", 2)[2]
        if raw_hours.isdigit():
            _send_recent_matches(update, context, int(raw_hours))
        else:
            query.answer()
    elif query.data == "housing:recent_skip":
        query.answer()
        context.user_data.pop("recent_offer_filters", None)
        _clear_recent_offer_keyboard(query)
    elif query.data.startswith("housing:imm_district:"):
        _toggle_immowelt_district(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:imm_district_done":
        _finish_immowelt_districts(update, context)
    elif query.data == "housing:imm_district_all":
        _finish_immowelt_districts(update, context, all_districts=True)
    elif query.data == "housing:imm_save":
        _save_immowelt_filter(update, context)
    elif query.data == "housing:imm_back":
        _back_from_immowelt_preview(update, context)
    elif query.data == "housing:imm_cancel":
        context.user_data.pop("housing_admin", None)
        _show_cancelled(query, i18n.get_lang(update.effective_user.id))
    elif query.data.startswith("housing:propot_district:"):
        _toggle_district(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:propot_district_done":
        _finish_districts(update, context)
    elif query.data == "housing:propot_district_all":
        _finish_districts(update, context, all_districts=True)
    elif query.data == "housing:propot_cancel":
        context.user_data.pop("housing_admin", None)
        _show_cancelled(query, i18n.get_lang(update.effective_user.id))
    elif query.data == BACK_CALLBACK:
        _step_back(update, context)
    elif query.data.startswith(PRESET_CALLBACK_PREFIX):
        _handle_preset_tap(update, context)
    elif query.data == "housing:self_add":
        query.answer()
        start_self_add_flow(update, context, edit=True)
    elif query.data.startswith("housing:src:"):
        _toggle_source(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:src_done":
        _finish_sources(update, context)
    elif query.data == "housing:src_cancel":
        context.user_data.pop("housing_admin", None)
        _show_cancelled(query, i18n.get_lang(update.effective_user.id))
    elif query.data.startswith("housing:multi_district:"):
        _toggle_multi_district(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:multi_district_done":
        _finish_multi_districts(update, context)
    elif query.data == "housing:multi_district_all":
        _finish_multi_districts(update, context, all_districts=True)
    elif query.data.startswith("housing:ptype:"):
        _toggle_property_type(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:ptype_done":
        _finish_property_types(update, context)
    elif query.data == "housing:digest_off":
        housing_journey_store.set_digest_off(int(update.effective_user.id))
        query.answer(i18n.t("housing.digest.off_done", i18n.get_lang(update.effective_user.id)))
        try:
            query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    elif query.data.startswith("housing:survey:"):
        _answer_survey(update, context, query.data.split(":", 2)[2])
    elif query.data.startswith("housing:survey_hard:"):
        _answer_survey_hard(update, context, query.data.split(":", 2)[2])
    elif query.data.startswith("housing:jc:"):
        _answer_jobcenter(update, context, query.data.split(":", 2)[2])
    elif query.data.startswith("housing:crit_toggle:"):
        _toggle_criteria_field(update, context, query.data.split(":", 2)[2])
    elif query.data == "housing:crit_done":
        _finish_criteria_picker(update, context)
    elif query.data == "housing:multi_cancel":
        context.user_data.pop("housing_admin", None)
        _show_cancelled(query, i18n.get_lang(update.effective_user.id))
    elif query.data == "housing:clone_propot":
        _clone_propot_from_immowelt(update, context)
    elif query.data == "housing:clone_immo":
        _clone_immowelt_from_propot(update, context)
    elif query.data == "housing:self_manage":
        query.answer()
        show_self_manage(update, context, edit=True)
    elif query.data == "housing:current_matches":
        show_current_matches(update, context)
    elif query.data == "housing:coops":
        show_coop_subscriptions(update, context, edit=True)
    elif query.data.startswith("housing:coop_toggle:"):
        _toggle_coop_subscription(update, context)
    elif query.data == "housing:noop":
        query.answer()
    elif query.data == "housing:notify_settings":
        query.answer()
        show_notify_settings(update, context, edit=True)
    elif query.data.startswith("housing:letter:"):
        housing_letter.handle_callback(update, context)
    elif query.data.startswith("housing:mappe:"):
        housing_mappe.handle_callback(update, context)
    elif query.data.startswith("housing:max:"):
        housing_max.handle_callback(update, context)
    elif query.data == "housing:notify_quiet_locked":
        toggle_quiet_hours(update, context, True)
    elif query.data.startswith("housing:notify_quiet:"):
        raw = query.data.split(":")[2]
        toggle_quiet_hours(update, context, raw == "1")
    elif query.data.startswith("housing:notify_digest:"):
        mode = query.data.split(":", 2)[2]
        set_digest_mode(update, context, mode)
    elif query.data.startswith("housing:notify_news:"):
        raw = query.data.split(":")[2]
        toggle_news_subscription(update, context, raw == "1")
    elif query.data.startswith("housing:toggle:"):
        _toggle_owned_filter(update, context)
    elif query.data.startswith("housing:edit:"):
        _, _, source, raw_id = query.data.split(":", 3)
        if not raw_id.isdigit():
            query.answer()
        elif source == "immowelt":
            start_edit_flow(update, context, int(raw_id))
        elif source == "propotsdam":
            start_propot_edit_flow(update, context, int(raw_id))
        elif source == "semmelhaack":
            start_semmelhaack_edit_flow(update, context, int(raw_id))
        elif source == "schoba":
            start_schoba_edit_flow(update, context, int(raw_id))
        elif source == "regiomakler":
            start_regiomakler_edit_flow(update, context, int(raw_id))
        elif source == "kleinanzeigen":
            start_kleinanzeigen_edit_flow(update, context, int(raw_id))
        elif source == "locals":
            start_locals_edit_flow(update, context, int(raw_id))
        elif source == "karlmarx":
            start_karlmarx_edit_flow(update, context, int(raw_id))
        elif source == "vonovia":
            start_vonovia_edit_flow(update, context, int(raw_id))
        else:
            query.answer()
    elif query.data.startswith("housing:delete_confirm:"):
        _, _, source, raw_id = query.data.split(":", 3)
        if raw_id.isdigit():
            confirm_delete_filter(update, context, source, int(raw_id))
        else:
            query.answer()
    elif query.data.startswith("housing:delete:"):
        _, _, source, raw_id = query.data.split(":", 3)
        if raw_id.isdigit():
            start_delete_flow(update, context, source, int(raw_id))
        else:
            query.answer()
    elif query.data.startswith("housing:group_"):
        # Кнопки старого згрупованого списку на давніх повідомленнях.
        query.answer()
        show_self_manage(update, context, edit=True)
    elif query.data.startswith("housing:s:") or query.data.startswith("housing:as:"):
        _search_action(update, context)
    elif query.data.startswith("housing:relax:"):
        from user_handlers import housing_relax
        housing_relax.apply(update, context)
    elif query.data == "housing:au_ask":
        query.answer()
        start_admin_user_lookup(update, context)
    elif query.data.startswith("housing:au_edit:") or query.data.startswith("housing:au:"):
        raw = query.data.rsplit(":", 1)[1]
        query.answer()
        if raw.lstrip("-").isdigit():
            # Із повідомлення-сповіщення — новим повідомленням, щоб саме
            # сповіщення лишилось; з адмінки — на місці.
            show_admin_user_filters(update, context, int(raw), edit=query.data.startswith("housing:au_edit:"))
    elif query.data.startswith("housing:list"):
        query.answer()
        parts = query.data.split(":")
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        show_admin(update, context, edit=True, page=page)


def _admin_only(update: Update) -> bool:
    return bool(update.message and update.message.from_user and update.message.from_user.id == ADMIN_ID)


def add_filter(update: Update, context: CallbackContext) -> None:
    if not _admin_only(update):
        return
    raw = " ".join(context.args).strip()
    if "|" not in raw:
        update.message.reply_text("Використання: /housing_add USER_ID Назва | https://www.immowelt.de/...")
        return
    left, url = raw.split("|", 1)
    parts = left.strip().split(maxsplit=1)
    if len(parts) != 2 or not parts[0].lstrip("-").isdigit():
        update.message.reply_text("Використання: /housing_add USER_ID Назва | https://www.immowelt.de/...")
        return
    user_id = int(parts[0])
    title = parts[1].strip()
    url = url.strip()
    try:
        payload = _request("POST", "/api/housing/filters", json={"user_id": user_id, "title": title, "url": url})
    except Exception as exc:
        logger.exception("Could not add housing filter")
        update.message.reply_text(f"⚠️ Не вдалося додати фільтр: {exc}")
        return
    update.message.reply_text(f"✅ Фільтр житла додано.\nID: {payload.get('filter_id')}\nКористувач: {user_id}\nНазва: {title}")
    _maybe_send_first_filter_congrats(context, user_id)


def list_filters(update: Update, context: CallbackContext) -> None:
    if not _admin_only(update):
        return
    update.message.reply_text(_render_admin(), parse_mode="HTML")


def _set_active(update: Update, context: CallbackContext, active: bool) -> None:
    if not _admin_only(update):
        return
    if len(context.args) != 1:
        cmd = "/housing_enable" if active else "/housing_disable"
        update.message.reply_text(f"Використання: {cmd} FILTER_ID або PPRO_FILTER_ID")
        return
    raw_id = context.args[0]
    if raw_id.upper().startswith("P"):
        ok = propotsdam_store.set_filter_active(int(raw_id[1:]), active) if raw_id[1:].isdigit() else False
        if not ok:
            update.message.reply_text(f"⚠️ Не знайдено ProPotsdam фільтр {raw_id}.")
            return
        status = "увімкнено" if active else "вимкнено"
        _sync_propot_filters()
        update.message.reply_text(f"✅ Фільтр {raw_id.upper()} {status}.")
        return
    if not raw_id.isdigit():
        cmd = "/housing_enable" if active else "/housing_disable"
        update.message.reply_text(f"Використання: {cmd} FILTER_ID або PPRO_FILTER_ID")
        return
    filter_id = int(raw_id)
    try:
        _request("PATCH", f"/api/housing/filters/{filter_id}/active", json={"active": active})
    except Exception as exc:
        logger.exception("Could not update housing filter")
        update.message.reply_text(f"⚠️ Не вдалося оновити фільтр: {exc}")
        return
    status = "увімкнено" if active else "вимкнено"
    update.message.reply_text(f"✅ Фільтр #{filter_id} {status}.")


def enable_filter(update: Update, context: CallbackContext) -> None:
    _set_active(update, context, True)


def disable_filter(update: Update, context: CallbackContext) -> None:
    _set_active(update, context, False)


command_handler = CommandHandler("housing", show_menu, Filters.chat_type.private)
callback_handler = CallbackQueryHandler(handle_callback, pattern=r"^housing:")
add_handler = CommandHandler("housing_add", add_filter, Filters.chat_type.private)
list_handler = CommandHandler("housing_list", list_filters, Filters.chat_type.private)
enable_handler = CommandHandler("housing_enable", enable_filter, Filters.chat_type.private)
disable_handler = CommandHandler("housing_disable", disable_filter, Filters.chat_type.private)
