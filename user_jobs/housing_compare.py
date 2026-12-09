"""Блок сравнения на экране тарифов: сколько стоит платный доступ для ищущих жильё на других площадках и сколько у нас.

Цифры только настоящие, из официальных страниц цен (user_jobs/housing_compare.json или config/housing_compare.json в томе бота,
env HOUSING_TIER_COMPARE_FILE). Нет подтверждённой цены (null) - у этой площадки строки нет; нет ни одной цены или нет даты -
блока нет совсем. Выключатель HOUSING_TIER_COMPARE (по умолчанию 1; 0 - блока нет). Без уничижительных слов о площадках.
"""

import json
import os
from typing import Dict, List, Optional

import i18n

HERE = os.path.dirname(os.path.abspath(__file__))
PACKED = os.path.join(HERE, "housing_compare.json")
VOLUME = os.path.join(os.path.dirname(HERE), "config", "housing_compare.json")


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


def _lowest(portal: Dict) -> Optional[float]:
    prices = []
    for value in (portal.get("eur_month") or {}).values():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) and value > 0:
            prices.append(float(value))
    return min(prices) if prices else None


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else ("%.2f" % value).rstrip("0").rstrip(".")


def enabled() -> bool:
    return (os.getenv("HOUSING_TIER_COMPARE", "1") or "1").strip() != "0"


def portal_count() -> int:
    from user_handlers import housing_monitor

    return len(housing_monitor.AVAILABLE_SOURCE_KEYS)


def lines(lang: str) -> Optional[Dict]:
    """{"lines": [...], "note": "цены площадок на ДД.ММ.ГГГГ"} или None, если показывать нечего."""
    if not enabled():
        return None
    data = load()
    checked = str(data.get("checked") or "").strip()
    rows = []
    for portal in data.get("portals") or []:
        low = _lowest(portal)
        if low is not None and portal.get("name"):
            rows.append(i18n.t("tier.compare.other", lang, name=portal["name"], eur=_fmt(low)))
    if not rows or not checked:
        return None
    from user_jobs import housing_tiers

    rows.append(i18n.t("tier.compare.ours", lang, eur=housing_tiers.tier_price(housing_tiers.BOT), n=portal_count()))
    return {"title": i18n.t("tier.compare.title", lang), "lines": rows, "note": i18n.t("tier.compare.note", lang, date=checked)}


def text(lang: str) -> str:
    block = lines(lang)
    if not block:
        return ""
    return "\n\n<b>%s</b>\n%s\n<i>%s</i>" % (block["title"], "\n".join("▫️ " + line for line in block["lines"]), block["note"])
