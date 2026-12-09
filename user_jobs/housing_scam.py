"""Проверка объявления на признаки мошенничества (тариф max, HOUSING_MAX_SCAM).

Без ИИ и без гарантий: по тексту объявления или сообщения «арендодателя» ищем типичные признаки обмана и
называем их словами. Нет признаков не значит «безопасно»; есть признаки не значит «точно обман».
Возвращает коды признаков (в порядке важности); тексты признаков живут в translations/tiers.*.json
(ключи tier.scam.flag.<код>).
"""

import re
from typing import List, Optional

# Порог «слишком дёшево»: холодная аренда за м² ниже этого числа (€) для Берлина и Бранденбурга подозрительна.
CHEAP_PER_SQM = 6.0

_RULES = (
    ("prepay", (
        "vorkasse", "anzahlung", "kaution vorab", "kaution im voraus", "vor der besichtigung überweis",
        "vor besichtigung überweis", "vor dem besichtigungstermin zahlen", "reservierungsgebühr",
        "reservierungsgebuehr", "bearbeitungsgebühr", "bearbeitungsgebuehr",
        "предоплат", "перед просмотром оплат", "залог заранее", "задаток", "передоплат", "завдаток",
    )),
    ("transfer", (
        "western union", "moneygram", "paysafe", "gift card", "geschenkkarte", "amazon-gutschein",
        "bitcoin", "krypto", "usdt", "вестерн юнион", "подарочн", "биткоин", "біткоїн",
    )),
    ("abroad", (
        "im ausland", "nicht vor ort", "kann nicht besichtigen", "keine besichtigung möglich",
        "besichtigung nicht möglich", "schlüssel per post", "schlüssel per dhl", "schlüssel per kurier",
        "schlüsselübergabe per post", "schlüssel wird ihnen zugeschickt", "wohne derzeit in",
        "находится за границей", "нахожусь за границей", "ключи почтой", "ключи вышлю", "ключі поштою",
        "перебуваю за кордоном", "за кордоном",
    )),
    ("platform", (
        "airbnb", "treuhand", "escrow", "zahlung über die plattform", "zahlung über unsere plattform",
        "sicherheitsgarantie", "mietgarantie", "эскроу", "гарантия оплаты", "гарантія оплати",
    )),
    ("outside", (
        "nur per whatsapp", "nur über whatsapp", "schreiben sie mir auf whatsapp", "melden sie sich per whatsapp",
        "nur per telegram", "nur per e-mail", "kein telefon", "nicht telefonisch",
        "только в whatsapp", "только в телеграм", "тільки у whatsapp", "тільки в телеграм",
    )),
    ("documents", (
        "ausweiskopie", "kopie ihres ausweises", "kopie personalausweis", "reisepass", "kopie des reisepasses",
        "selbstauskunft vorab", "schufa vorab", "копию паспорта", "копию удостоверения", "копію паспорта",
    )),
    ("pressure", (
        "nur heute", "sofort entscheiden", "sehr viele interessenten", "viele anfragen", "entscheiden sie schnell",
        "wer zuerst zahlt", "wer zuerst kommt", "только сегодня", "срочно решайте", "много желающих",
        "тільки сьогодні", "багато охочих", "терміново вирішуйте",
    )),
)
_FOREIGN_IBAN = re.compile(r"\b(?!DE)[A-Z]{2}\d{2}[ ]?[A-Z0-9]{4}[ ]?[A-Z0-9 ]{8,30}\b")
_PRICE = re.compile(r"(\d{2,4}(?:[.,]\d{1,2})?)\s*(?:€|eur|euro|євро|евро)", re.IGNORECASE)
_AREA = re.compile(r"(\d{2,3}(?:[.,]\d{1,2})?)\s*(?:m²|m2|qm|кв\.? ?м|м²)", re.IGNORECASE)


def _number(raw: str) -> Optional[float]:
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        return None


def too_cheap(text: str) -> bool:
    """Холодная аренда за м² заметно ниже рынка (берём первую цену и первую площадь в тексте)."""
    price, area = _PRICE.search(text), _AREA.search(text)
    if not price or not area:
        return False
    rent, sqm = _number(price.group(1)), _number(area.group(1))
    if not rent or not sqm or sqm < 10 or rent < 50:
        return False
    return rent / sqm < CHEAP_PER_SQM


def check(text: str) -> List[str]:
    """Коды найденных признаков."""
    lowered = " ".join((text or "").lower().split())
    found = []
    for code, phrases in _RULES:
        if any(phrase in lowered for phrase in phrases):
            found.append(code)
    if _FOREIGN_IBAN.search((text or "").upper()):
        found.append("iban")
    if too_cheap(text or ""):
        found.append("cheap")
    return found
