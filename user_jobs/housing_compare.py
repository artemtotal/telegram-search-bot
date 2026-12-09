"""Блок сравнения на экране тарифов: цены платного доступа для ищущих жильё на других площадках и наши.

Данные: user_jobs/housing_compare.json (или config/housing_compare.json в томе бота, или файл из HOUSING_TIER_COMPARE_FILE).
У каждой площадки есть источник, дата проверки и надёжность. Цены только настоящие: нет цены или она не число - площадки нет;
дата проверки не скрывает площадку (она только выводится в сноске); нет площадок с ценами - блока нет совсем.
Выключатель HOUSING_TIER_COMPARE (по умолчанию 1; 0 - блока нет). Числа в немецком формате (запятая). Наши цены считаются из
настроек тарифов (housing_tiers), не зашиты.
"""

import json
import os
from datetime import datetime
from typing import Dict, List, Optional

import i18n

HERE = os.path.dirname(os.path.abspath(__file__))
PACKED = os.path.join(HERE, "housing_compare.json")
VOLUME = os.path.join(os.path.dirname(HERE), "config", "housing_compare.json")
SHOWN_TERMS = (1, 3, 6, 12)


def _paths() -> List[str]:
    custom = (os.getenv("HOUSING_TIER_COMPARE_FILE", "") or "").strip()
    return [p for p in (custom, VOLUME, PACKED) if p]


def load() -> Dict:
    for path in _paths():
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            continue
    return {}


def enabled() -> bool:
    return (os.getenv("HOUSING_TIER_COMPARE", "1") or "1").strip() != "0"


def fmt(value: float) -> str:
    """Немецкий формат: 5, 3,50, 12,99, 13,90."""
    return str(int(value)) if float(value).is_integer() else ("%.2f" % value).replace(".", ",")


def _price(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _checked(raw) -> Optional[datetime]:
    try:
        return datetime.strptime(str(raw or "").strip(), "%d.%m.%Y")
    except ValueError:
        return None


def portal_count() -> int:
    from user_handlers import housing_monitor

    return len(housing_monitor.AVAILABLE_SOURCE_KEYS)


def fresh_portals(now: Optional[datetime] = None) -> List[Dict]:
    """Площадки с подтверждёнными ценами по всем показываемым срокам и датой проверки (старая дата не скрывает)."""
    now = now or datetime.utcnow()
    result = []
    for portal in load().get("portals") or []:
        if not isinstance(portal, dict) or not portal.get("name"):
            continue
        checked = _checked(portal.get("checked"))
        if checked is None:      # дата нужна для сноски; без неё строки нет
            continue
        prices = portal.get("eur_month") or {}
        shown = [m for m in (portal.get("show") or []) if m in SHOWN_TERMS]
        values = [(m, _price(prices.get(str(m)))) for m in shown]
        if len(values) < 1 or any(p is None for _, p in values):
            continue
        result.append(dict(portal, _checked=checked, _values=values))
    return result


def _line(portal: Dict, lang: str) -> str:
    values = portal["_values"]
    first_m, first_p = values[0]
    parts = [i18n.t("tier.compare.first", lang, p=fmt(first_p)) if first_m == 12
             else i18n.t("tier.compare.p%d" % first_m, lang, p=fmt(first_p))]
    for months, price in values[1:]:
        parts.append(i18n.t("tier.compare.p%d" % months, lang, p=fmt(price)))
    return i18n.t("tier.compare.other", lang, name=portal["name"], parts=", ".join(parts))


def _ours(lang: str) -> str:
    from user_jobs import housing_tiers as ht

    low = ht.tier_price(ht.BOT)
    year = ht.amount_eur(ht.BOT, 12) / 12.0 if 12 in ht.terms() else None
    key = "tier.compare.ours" if year is not None and year < low else "tier.compare.ours_flat"
    return i18n.t(key, lang, eur=fmt(low), year=fmt(round(year, 2)) if year is not None else "", n=portal_count())


def _note(portals: List[Dict], lang: str) -> str:
    latest = max(p["_checked"] for p in portals)
    portals = sorted(portals, key=lambda p: p.get("source_kind") != "official")      # сначала те, что по официальной странице
    months = i18n.t("tier.compare.months", lang).split("|")
    kinds = ", ".join(
        "%s %s" % (p["name"].split(" ")[0], i18n.t("tier.compare.src." + ("official" if p.get("source_kind") == "official" else "reviews"), lang))
        for p in portals
    )
    return i18n.t("tier.compare.note", lang, month=months[latest.month - 1], year=latest.year, kinds=kinds)


def lines(lang: str, now: Optional[datetime] = None) -> Optional[Dict]:
    """{"title", "lines": [...], "note"} или None, если показывать нечего."""
    if not enabled():
        return None
    portals = fresh_portals(now)
    if not portals:
        return None
    rows = [_line(p, lang) for p in portals] + [_ours(lang)]
    return {"title": i18n.t("tier.compare.title", lang), "lines": rows, "note": _note(portals, lang)}


def text(lang: str, now: Optional[datetime] = None, lead: bool = False) -> str:
    """HTML-блок для сообщения бота. lead=True: блок в начале сообщения (после него пустая строка), иначе в конце (перед ним пустая строка)."""
    block = lines(lang, now)
    if not block:
        return ""
    body = "<b>%s</b>\n%s\n<i>%s</i>" % (block["title"], "\n".join("▫️ " + line for line in block["lines"]), block["note"])
    return body + "\n\n" if lead else "\n\n" + body
