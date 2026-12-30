"""WG-Gesucht: розбір сторінки списку (30.12.2026).

Читаємо лише сторінку списку, яку robots.txt роботам не закриває; сторінок самих оголошень не відкриваємо.
Беремо тільки факти: тип, ціну, площу, район, строк, склад WG, адресу однієї картинки. НЕ беремо: ім'я
автора, вулицю з номером, заголовок і текст оголошення. Із заголовка лишаються тільки позначки
(«мебльована», «балкон») — з них бот складає короткий переказ своїми словами мовою людини.

Ціна в списку — повна оренда за місяць (оголошення з «950 € all inclusive» у заголовку стоять саме з 950 €),
але сайт цього в списку не підписує, тож у картці чесно пишемо «зазвичай з усіма витратами».
"""

from __future__ import annotations

import html
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

BASE_URL = "https://www.wg-gesucht.de"
PAGE_SIZE = 20
# 0 — кімната в WG, 1 — однокімнатна, 2 — квартира: один запит на місто замість трьох.
REGION_PATHS = {
    "potsdam": "/wg-zimmer-und-1-zimmer-wohnungen-und-wohnungen-in-Potsdam.107.0+1+2.1.{page}.html",
    "berlin": "/wg-zimmer-und-1-zimmer-wohnungen-und-wohnungen-in-Berlin.8.0+1+2.1.{page}.html",
}
IMAGE_HOST = "img.wg-gesucht.de"
# «На кілька днів» — не житло. Довші тимчасові показуємо з датами.
MIN_STAY_DAYS = 14

_CARD_RE = re.compile(r'<a\s+id="liste-details-ad-(\d+)"')
_CLASS_RE = re.compile(r'\bclass="([^"]*)"')
_HREF_RE = re.compile(r'\bhref="(/[^"]+)"')
_OFFER_PATH_RE = re.compile(r"^/(wg-zimmer|1-zimmer-wohnungen|wohnungen)-in-[^/?#]+\.(\d+)\.html$")
_IMAGE_RE = re.compile(r'data-src="(https://[^"]+)"')
_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_TAG_RE = re.compile(r"<[^>]+>")
_ICON_RE = re.compile(r'<span class="material-symbols-outlined[^>]*>.*?</span>', re.S)
_PERSONS_RE = re.compile(r"(\d+)\s+(Fraue?n?|M[äa]nner|Mann|Divers\w*|Geschlecht egal)")

# Обмін і «шукаю житло» у списку пропозицій трапляються; ліжко в спільній кімнаті — не кімната.
_SWAP_RE = re.compile(r"tausch|swap", re.I)
_WANTED_RE = re.compile(
    r"\b(?:ich|wir|paar|student(?:in)?|familie)\s+such(?:e|en|t)\b(?!.{0,20}(?:nach|mit|unter)(?:mieter|bewohn))"
    r"|\bsuche(?:n)?\s+(?:(?:ein|eine|nach|ab|dringend|m[öo]blierte[sr]?)\s+){0,3}(?:wg|zimmer|wohnung)\b"
    r"|\blooking\s+for\s+(?:a\s+)?(?:room|flat|apartment)\b", re.I)
_BED_RE = re.compile(r"\bbed\s?space|\bschlafplatz|^\W*(?:ein\s+)?bett\b|\bshared\s+room\b", re.I)
_RESERVED_RE = re.compile(r"\breserviert\b|\bvergeben\b|\breserved\b", re.I)

# Заголовок → позначка. Порядок — порядок у картці.
_TAGS = [
    ("women", re.compile(r"(?:nur|only)\s+(?:f(?:ü|ue)r\s+|for\s+)?(?:frauen|women|female|girls)|female\s+only"
                         r"|frauen[\s-]*wg|studentinnen[\s-]*wg|weibliche\s+wg", re.I)),
    ("unfurnished", re.compile(r"unm[öo]bliert|unfurnished", re.I)),
    ("part_furnished", re.compile(r"teil(?:weise)?[\s-]*m[öo]bliert|partly\s+furnished", re.I)),
    ("furnished", re.compile(r"(?<!un)(?<!teil)(?<!teil-)(?<!teilweise )m[öo]blier|\b(?:fully[\s-]*)?furnished", re.I)),
    ("all_inclusive", re.compile(r"all[\s-]*in(?:cl|kl)|alles\s+inkl|\bwarmmiete\b|\d\s*€?\s*warm\b", re.I)),
    ("no_registration", re.compile(r"(?:kein\w*|ohne|no)\s+(?:anmeldung|registration)", re.I)),
    ("renovated", re.compile(r"erstbezug|(?:frisch\s+)?(?:renoviert|saniert)|newly\s+renovated", re.I)),
    ("own_bath", re.compile(r"eigene\w*\s+bad|private\s+bath|en-?suite", re.I)),
    ("balcony", re.compile(r"balkon|balcony|terrasse|terrace", re.I)),
    ("garden", re.compile(r"garten|garden", re.I)),
    ("bright", re.compile(r"\bhell\w*\b|\bbright\b", re.I)),
    ("quiet", re.compile(r"\bruhig\w*\b|\bquiet\b", re.I)),
    ("central", re.compile(r"\bzentral\w*\b|\bzentrum\b|\bcentral\b|\binnenstadt\b|city\s?center", re.I)),
    ("near_uni", re.compile(r"\buni\b|universit|campus|\bhtw\b|\bhochschule\b", re.I)),
    ("students", re.compile(r"studier|student|\bstudi|azubi", re.I)),
]
TAG_KEYS = tuple(key for key, _pattern in _TAGS)
MAX_TAGS = 6

_WBS_RE = re.compile(r"\bWBS\b(?:[\s-]*\d{3})?", re.I)


class PageError(ValueError):
    """Сторінка не схожа на список: змінилась розмітка."""


def page_url(region: str, page: int = 0) -> str:
    return BASE_URL + REGION_PATHS[region].format(page=int(page))


def is_human_check(text: str) -> bool:
    """Замість списку показали перевірку «підтвердьте, що ви людина»."""
    if _CARD_RE.search(text or ""):
        return False
    return bool(re.search(r"dass Sie ein Mensch sind|you are (?:a )?human|/cuba\.html|<title>[^<]*Überprüfung", text or "", re.I))


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", _ICON_RE.sub(" ", fragment)))).strip()


def _number(raw: str) -> Optional[float]:
    match = re.search(r"\d+(?:[.,]\d+)*", raw or "")
    if not match:
        return None
    digits = match.group(0)
    # «1.130 €» — тисячі, «12,5 m²» — дробова частина.
    digits = re.sub(r"[.](?=\d{3}(?:\D|$))", "", digits).replace(",", ".")
    try:
        return float(digits)
    except ValueError:
        return None


def _block(card: str, start: str, end: str) -> str:
    match = re.search(start + r"(.*?)" + end, card, re.S)
    return match.group(1) if match else ""


def _persons(text: str) -> Dict[str, int]:
    result = {"w": 0, "m": 0, "d": 0, "any": 0}
    for count, word in _PERSONS_RE.findall(text):
        key = "w" if word.startswith("Frau") else "d" if word.startswith("Divers") else "any" if "egal" in word else "m"
        result[key] += int(count)
    return result


def _flatmates(card: str) -> Dict[str, str]:
    """Хто живе й кого шукають: «w2m1» і «any1». Порожньо — сайт не вказав."""
    block = _block(card, r'<div id="flatmates-\d+"[^>]*>', r'<div class="(?:asset_favourite|card-image-features)')
    parts = re.split(r"Freie[r]?\s+Pl(?:atz|ätze)", _text(block), maxsplit=1)
    living = _persons(parts[0]) if len(parts) == 2 else {}
    free = _persons(parts[-1]) if block else {}

    def pack(counts):
        return "".join(f"{key}{value}" for key, value in counts.items() if value)
    return {"living": pack(living), "wanted": pack(free)}


def _dates(card: str) -> List[date]:
    result = []
    for day, month, year in _DATE_RE.findall(_text(_block(card, r'<div id="card-\d+-dates"[^>]*>', r"</div>"))):
        try:
            result.append(date(int(year), int(month), int(day)))
        except ValueError:
            continue
    return result


def title_tags(title: str) -> List[str]:
    found = [key for key, pattern in _TAGS if pattern.search(title or "")]
    if "students" in found and "near_uni" in found:
        found.remove("students")
    if "furnished" in found and ("unfurnished" in found or "part_furnished" in found):
        # «möbliert oder unmöbliert» — заголовок неоднозначний, не вгадуємо.
        found = [key for key in found if key not in ("furnished", "unfurnished")]
    return found[:MAX_TAGS]


def _image(card: str) -> Optional[str]:
    for url in _IMAGE_RE.findall(card):
        url = html.unescape(url)
        if urlsplit(url).hostname == IMAGE_HOST:
            return url
    return None


def _parse_card(key: str, card: str, region: str) -> Optional[Dict[str, Any]]:
    head = card[:card.find(">")]
    classes = (_CLASS_RE.search(head) or [None, ""])[1]
    # Реклама інших платформ (HousingAnywhere, Wunderflats, Spacest): подаватись треба не на WG-Gesucht.
    if "campaign_click" in classes:
        return None
    href = _HREF_RE.search(head)
    path = _OFFER_PATH_RE.match(html.unescape(href.group(1))) if href else None
    if not path or path.group(2) != key:
        return None
    title = _text(_block(card, r'<span class="card-main-text card-offer-title-text"[^>]*>', r"</span>"))
    if not title or _SWAP_RE.search(title) or _WANTED_RE.search(title) or _BED_RE.search(title) or _RESERVED_RE.search(title):
        return None
    price_block = _block(card, r'<div id="card-\d+-price">', r"</div>")
    price = _number(_text(_block(price_block, r'<span class="card-main-text">', r"</span>")))
    size = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", _text(price_block))
    details_block = _block(card, r'<div id="card-\d+-details"[^>]*>', r"</div>")
    details = _text(details_block)
    wg_size = re.search(r"(\d+)er\s+WG", details)
    rooms = re.search(r"(\d+(?:[.,]\d+)?)-Zimmer-Wohnung", details)
    # Район — текст між містом (значок map) і вулицею (значок location_on). Вулицю не беремо.
    district = _text(re.split(r">\s*location_on\s*<", re.split(r">\s*map\s*</span>", details_block)[-1])[0].rsplit("<span", 2)[0]
                     if "location_on" in details_block else re.split(r">\s*map\s*</span>", details_block)[-1])
    city = "Potsdam" if region == "potsdam" else "Berlin"
    district = re.sub(rf"^{city}\s+(?=\S)", "", district).strip()
    # Район автор вписує сам: крапку, номер телефону чи ціле речення районом не вважаємо.
    if district == city or not re.search(r"[^\W\d_]{3}", district) or re.search(r"\d{3}|@", district) or len(district) > 40:
        district = ""
    dates = _dates(card)
    kind = "room" if path.group(1) == "wg-zimmer" else "flat"
    from_date = dates[0] if dates else None
    to_date = dates[1] if len(dates) > 1 else None
    if from_date and to_date and to_date - from_date < timedelta(days=MIN_STAY_DAYS):
        return None
    if price is None and size is None:
        return None
    mates = _flatmates(card) if kind == "room" else {"living": "", "wanted": ""}
    wbs = _WBS_RE.search(title)
    return {
        "listing_key": key,
        "region": region,
        "kind": kind,
        "district": district,
        "price_warm_eur": price,
        "area_m2": _number(size.group(1)) if size else None,
        "rooms": _number(rooms.group(1)) if rooms and kind == "flat" else None,
        "wg_size": int(wg_size.group(1)) if wg_size and kind == "room" else None,
        "living": mates["living"],
        "wanted": mates["wanted"],
        "from_date": from_date,
        "to_date": to_date,
        "tags": ",".join(title_tags(title)),
        "wbs": wbs.group(0) if wbs else None,
        "cover_image_url": _image(card),
        "detail_url": BASE_URL + html.unescape(href.group(1)),
    }


def parse_page(text: str, region: str) -> Dict[str, Any]:
    """{"seen": скільки карток на сторінці, "keys": їхні номери, "listings": придатні}.
    Жодної картки — PageError: порожнього списку Потсдам і Берлін не дають."""
    marks = list(_CARD_RE.finditer(text or ""))
    if not marks:
        raise PageError("на сторінці списку немає жодної картки")
    listings: List[Dict[str, Any]] = []
    keys: List[str] = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        close = text.find("</a>", mark.start(), end)
        key = mark.group(1)
        item = _parse_card(key, text[mark.start():close if close > 0 else end], region)
        if key not in keys:
            keys.append(key)
        if item and key not in {known["listing_key"] for known in listings}:
            listings.append(item)
    return {"seen": len(keys), "keys": keys, "listings": listings}
