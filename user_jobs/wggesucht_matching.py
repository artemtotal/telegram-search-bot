"""WG-Gesucht: чи підходить оголошення пошуку людини, і як воно виглядає (30.12.2026).

Індексу в списку немає, є місто й район. Тому місце порівнюємо чесно: оголошення підходить, лише коли
ВЕСЬ можливий район лежить у зоні пошуку. Невизначене не видаємо за точне: воно просто не приходить.
Кімната — тільки тому, хто сам обрав «Кімнати в WG»; тимчасова квартира — за тим самим правилом, що й
на інших площадках (user_jobs/sublet.py).
"""

import html
import re
from datetime import date
from typing import Any, Dict, FrozenSet, List, Optional

import i18n
from user_jobs import housing_area, housing_wbs, immoscout_matching, rent_bounds

# Берлінські райони (Ortsteile) → округ. Округ у сервісі зведено до індексів (geo_berlin_bezirke.tsv).
_ORTSTEILE = {
    "Mitte": "Mitte, Moabit, Hansaviertel, Tiergarten, Wedding, Gesundbrunnen",
    "Friedrichshain-Kreuzberg": "Friedrichshain-Kreuzberg, Friedrichshain, Kreuzberg",
    "Pankow": "Pankow, Prenzlauer Berg, Weißensee, Blankenburg, Heinersdorf, Karow, Stadtrandsiedlung Malchow, "
              "Blankenfelde, Buch, Französisch Buchholz, Niederschönhausen, Rosenthal, Wilhelmsruh",
    "Charlottenburg-Wilmersdorf": "Charlottenburg-Wilmersdorf, Charlottenburg, Wilmersdorf, Schmargendorf, Grunewald, "
                                  "Westend, Charlottenburg-Nord, Halensee",
    "Spandau": "Spandau, Haselhorst, Siemensstadt, Staaken, Gatow, Kladow, Hakenfelde, Falkenhagener Feld, Wilhelmstadt",
    "Steglitz-Zehlendorf": "Steglitz-Zehlendorf, Steglitz, Lichterfelde, Lankwitz, Zehlendorf, Dahlem, Nikolassee, "
                           "Wannsee, Schlachtensee",
    "Tempelhof-Schöneberg": "Tempelhof-Schöneberg, Schöneberg, Friedenau, Tempelhof, Mariendorf, Marienfelde, Lichtenrade",
    "Neukölln": "Neukölln, Britz, Buckow, Rudow, Gropiusstadt",
    "Treptow-Köpenick": "Treptow-Köpenick, Treptow, Alt-Treptow, Plänterwald, Baumschulenweg, Johannisthal, "
                        "Niederschöneweide, Altglienicke, Adlershof, Bohnsdorf, Oberschöneweide, Köpenick, "
                        "Friedrichshagen, Rahnsdorf, Grünau, Müggelheim, Schmöckwitz",
    "Marzahn-Hellersdorf": "Marzahn-Hellersdorf, Marzahn, Biesdorf, Kaulsdorf, Mahlsdorf, Hellersdorf",
    "Lichtenberg": "Lichtenberg, Friedrichsfelde, Karlshorst, Falkenberg, Malchow, Wartenberg, Neu-Hohenschönhausen, "
                   "Alt-Hohenschönhausen, Hohenschönhausen, Fennpfuhl, Rummelsburg",
    "Reinickendorf": "Reinickendorf, Tegel, Konradshöhe, Heiligensee, Frohnau, Hermsdorf, Waidmannslust, Lübars, "
                     "Wittenau, Märkisches Viertel, Borsigwalde",
}
_BEZIRK_OF = {
    housing_area.fold(name): bezirk for bezirk, names in _ORTSTEILE.items() for name in names.split(",")
}
# У списку «Потсдам» трапляються сусідні громади — це не Потсдам.
_NEIGHBOURS = {
    "stahnsdorf": "Stahnsdorf", "teltow": "Teltow", "kleinmachnow": "Kleinmachnow", "michendorf": "Michendorf",
    "nuthetal": "Nuthetal", "werder": "Werder (Havel)", "werder havel": "Werder (Havel)", "falkensee": "Falkensee",
    "schwielowsee": "Schwielowsee", "beelitz": "Beelitz", "nauen": "Nauen", "ketzin": "Ketzin/Havel",
    "wustermark": "Wustermark", "ludwigsfelde": "Ludwigsfelde", "seddiner see": "Seddiner See",
}
_BERLIN_AREA = {"kind": "city", "name": housing_area.BERLIN, "code": housing_area.BERLIN_CODE, "radius_km": 0}


def possible_plz(listing: Dict[str, Any]) -> FrozenSet[str]:
    """Усі індекси, де оголошення може бути. Порожньо — не знаємо."""
    district = housing_area.fold(listing.get("district"))
    if listing.get("region") == "berlin":
        berlin = housing_area.allowed_plz(_BERLIN_AREA)
        bezirk = _BEZIRK_OF.get(district)
        if not bezirk:
            return berlin
        return frozenset(plz for plz, name in housing_area.bezirk_of_plz().items() if name == bezirk) & berlin
    if district.startswith("berlin "):
        return housing_area.allowed_plz(_BERLIN_AREA)
    if district in _NEIGHBOURS:
        found = housing_area.find(_NEIGHBOURS[district])
        return housing_area.allowed_plz(found[0]) if len(found) == 1 else frozenset()
    return housing_area.allowed_plz(None)


def place_matches(listing: Dict[str, Any], criteria: Dict[str, Any]) -> bool:
    area = criteria.get("area")
    possible = possible_plz(listing)
    if not possible or not possible <= housing_area.allowed_plz(area):
        return False
    wanted = immoscout_matching.split_districts(criteria.get("districts"))
    if not wanted or not housing_area.is_default(area):
        return True
    district = str(listing.get("district") or "")
    if immoscout_matching.district_matches(district, wanted):
        return True
    # «Waldstadt» на площадці — це «Waldstadt I» і «Waldstadt II» у фільтрі.
    name = housing_area.fold(district)
    return bool(name) and any(housing_area.fold(item).startswith(name + " ") for item in wanted)


def _num(value: Any) -> Optional[float]:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _within(value: Optional[float], low: Any, high: Any) -> bool:
    low, high = _num(low), _num(high)
    return value is None or ((low is None or value >= low) and (high is None or value <= high))


# Позначка пошуку «показувати кімнати з WG-Gesucht» (кнопка, user_handlers/housing_wg_rooms.py): True / False;
# немає — діє вибір типів. Інші площадки її не читають.
ROOMS_KEY = "wg_rooms"


def rooms_on(criteria: Dict[str, Any]) -> bool:
    flag = criteria.get(ROOMS_KEY)
    return "room" in (criteria.get("property_types") or []) if flag is None else bool(flag)


def matches(listing: Dict[str, Any], criteria: Dict[str, Any], wants_rooms: bool) -> bool:
    """`wants_rooms` — людина обрала «Кімнати в WG» серед типів хоч в одному пошуку (sublet.wants_rooms):
    від цього залежать тимчасові квартири. Кнопка «показувати кімнати» їх не додає, лише кімнати."""
    types = criteria.get("property_types") or []
    min_area = criteria.get("min_area_m2")
    if listing.get("kind") == "room":
        # «Від 50 м²» людина писала про квартиру; кімнати бувають 10–25 м², тож до них нижню межу не беремо.
        min_area = None
        if not rooms_on(criteria):
            return False
    else:
        if types and "apartment" not in types:
            return False
        if listing.get("to_date") and not wants_rooms:
            return False
        if not _within(_num(listing.get("rooms")), criteria.get("min_rooms"), criteria.get("max_rooms")):
            return False
    if not housing_wbs.allowed(listing, criteria.get("wbs")) or not place_matches(listing, criteria):
        return False
    warm, area = _num(listing.get("price_warm_eur")), _num(listing.get("area_m2"))
    return (
        _within(area, min_area, criteria.get("max_area_m2"))
        and _within(warm, criteria.get("min_price_warm_eur"), criteria.get("max_price_warm_eur"))
        and rent_bounds.missing_price_within(
            None, warm, area, _num(criteria.get("max_price_eur")), _num(criteria.get("max_price_warm_eur")))
    )


def region_wanted(region: str, criteria: Dict[str, Any]) -> bool:
    """Чи читати місто заради цього пошуку. Берлін — лише заради тих, хто шукає там кімнату."""
    area, types = criteria.get("area"), criteria.get("property_types") or []
    if region == "potsdam":
        return (not types or "apartment" in types or rooms_on(criteria)) and housing_area.touches_potsdam(area)
    return rooms_on(criteria) and housing_area.touches_berlin(area)


# --- картка ---------------------------------------------------------------------------------------

def _t(key: str, lang: str, **kwargs) -> str:
    return i18n.t(f"housing.wgs.{key}", lang, **kwargs)


def _people(packed: Any) -> Dict[str, int]:
    return {key: int(number) for key, number in re.findall(r"(any|w|m|d)(\d+)", str(packed or ""))}


def _day(value: Any) -> str:
    return value.strftime("%d.%m.%Y") if isinstance(value, date) else ""


def _mates_line(listing: Dict[str, Any], lang: str) -> str:
    parts: List[str] = []
    if listing.get("wg_size"):
        parts.append(_t("wg_size", lang, n=listing["wg_size"]))
    living = _people(listing.get("living"))
    if living:
        parts.append(_t("living", lang, who=", ".join(_t(f"count_{key}", lang, n=n) for key, n in living.items())))
    wanted = _people(listing.get("wanted"))
    if wanted:
        total = sum(wanted.values())
        parts.append(_t("wanted", lang, who=_t("want_any" if len(wanted) > 1 else f"want_{next(iter(wanted))}", lang)))
        if total > 1:
            parts.append(_t("free_places", lang, n=total))
    return " · ".join(parts)


def format_card(listing: Dict[str, Any], lang: str = "uk", today: Optional[date] = None) -> str:
    today = today or date.today()
    room = listing.get("kind") == "room"
    head = _t("head_room", lang) if room else (
        _t("head_flat_rooms", lang, n=f"{listing['rooms']:g}") if listing.get("rooms") else _t("head_flat", lang))
    lines = [f"{'🛏' if room else '🏠'} <b>{html.escape(head)}</b> · {html.escape(str(listing.get('address') or ''))}", ""]
    if _num(listing.get("price_warm_eur")) is not None:
        lines.append(_t("price", lang, value=f"{listing['price_warm_eur']:g}"))
    if _num(listing.get("area_m2")) is not None:
        lines.append(_t("area_room" if room else "area_flat", lang, value=f"{listing['area_m2']:g}"))
    mates = _mates_line(listing, lang) if room else ""
    if mates:
        lines.append("👥 " + mates)
    start, end = listing.get("from_date"), listing.get("to_date")
    if end:
        lines.append(_t("temporary", lang, start=_day(start), end=_day(end)))
    elif start:
        lines.append(_t("free_now", lang) if start <= today else _t("free_from", lang, start=_day(start)))
    tags = [key for key in str(listing.get("tags") or "").split(",") if key]
    if tags:
        lines.append(_t("short", lang, value=", ".join(_t(f"tag.{key}", lang) for key in tags)))
    lines += ["", _t("source", lang)]
    return "\n".join(lines)
