"""Платные тарифы мониторинга жилья с 01.01.2027 (решение Артёма 09.12.2026).

Всё под выключателем HOUSING_TIERS=1 (по умолчанию 0: поведение бота не меняется). Состав тарифов,
цены, сроки и скидки собраны ЗДЕСЬ, чтобы их легко было менять.

    bot   (5 € / мес)  квартиры сразу, один поиск, тихая ночь. Только в боте: без сайта и фотографий
                       в Mini App, без письма, без «я подался».
    plus  (10 € / мес) всё из bot + сайт (объявления с фотографиями, «я подался», список своих),
                       до трёх поисков, письмо арендодателю на немецком, подсказки «расширь фильтр».
    max   (15 € / мес) всё из plus + подписка на двоих (guest), папка заявителя (mappe),
                       перевод ответа арендодателя и черновик ответа (reply), проверка объявления
                       на признаки мошенничества (scam), поисков без ограничения.
    legacy             оплатили до тарифов (поле tier пустое): срок до конца, все функции, что были
                       (plus + папка заявителя), поисков без ограничения. Про max им не обещаем.
    guest              второй аккаунт подписки «max»: всё, что в max, до конца срока владельца; пригласить третьего нельзя.

Переменные окружения (умолчание):
    HOUSING_TIERS=0                       включает тарифы
    HOUSING_FREE_END=2027-01-01           с этой даты (полночь по Берлину) бесплатным квартиры не приходят
    HOUSING_FREE_END_HINT=1               до этой даты бесплатному раз в 3 дня строка под квартирой «с даты бесплатной не будет»
    HOUSING_TIER_PRICE_BOT=5, _PLUS=10, _MAX=15
    HOUSING_TIER_DISCOUNTS=1:0,3:20,6:25,12:30   «месяцы:скидка %», это же список сроков
    HOUSING_MAX_GUEST / _MAPPE / _REPLY / _SCAM = 1   выключатели функций тарифа max
"""

import math
import os
from datetime import datetime
from typing import Dict, FrozenSet, List, Optional, Tuple

import pytz

from database import DBSession, HousingAccessUser, HousingEndHint

BERLIN = pytz.timezone("Europe/Berlin")

BOT = "bot"
PLUS = "plus"
MAX = "max"
LEGACY = "legacy"
GUEST = "guest"
TIER_CODES = (BOT, PLUS, MAX)

# Функции (ключи для can()).
NIGHT = "night"       # тихая ночь
SITE = "site"         # сайт / Mini App с фотографиями, «я подался», список своих объявлений
LETTER = "letter"     # письмо арендодателю на немецком
TRACKER = "tracker"   # «я подался» и «мои заявки» (в боте и на сайте)
RELAX = "relax"       # подсказки «расширь фильтр»
INVITE = "guest"      # подписка на двоих (приглашать второго)
MAPPE = "mappe"       # папка заявителя одним PDF
REPLY = "reply"       # перевод ответа арендодателя + черновик ответа
SCAM = "scam"         # проверка объявления на признаки мошенничества

_PLUS_FEATURES = frozenset({NIGHT, SITE, LETTER, TRACKER, RELAX})
_MAX_ONLY = frozenset({INVITE, MAPPE, REPLY, SCAM})
FEATURES: Dict[str, FrozenSet[str]] = {
    BOT: frozenset({NIGHT}),
    PLUS: _PLUS_FEATURES,
    MAX: _PLUS_FEATURES | _MAX_ONLY,
    LEGACY: _PLUS_FEATURES | {MAPPE},
    GUEST: _PLUS_FEATURES | {MAPPE, REPLY, SCAM},      # второй аккаунт max: всё, кроме приглашения третьего
}
# Поисков на тариф (None - без ограничения). Бесплатный (до конца бесплатной версии): один.
SEARCH_LIMIT: Dict[str, Optional[int]] = {BOT: 1, PLUS: 3, MAX: None, LEGACY: None, GUEST: None}
FREE_SEARCH_LIMIT = 1
# Выключатели функций max: переменная окружения -> функция.
_SWITCHES = {
    INVITE: "HOUSING_MAX_GUEST",
    MAPPE: "HOUSING_MAX_MAPPE",
    REPLY: "HOUSING_MAX_REPLY",
    SCAM: "HOUSING_MAX_SCAM",
}
# Функции, которых нет у нынешних платных вообще: при выключенных тарифах недоступны всем.
_NEW_ONLY = frozenset({INVITE, REPLY, SCAM})

DEFAULT_PRICES = {BOT: 5, PLUS: 10, MAX: 15}
DEFAULT_DISCOUNTS = "1:0,3:20,6:25,12:30"
UAH_ROUND_TO = 10


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name, "") or default).strip()


def tiers_on() -> bool:
    return _env("HOUSING_TIERS", "0") == "1"


def old_packs_hidden() -> bool:
    """Старые пакеты («3 месяца», «пока не найду») при тарифах из покупки скрыты всегда."""
    return tiers_on()


def _admin_id() -> int:
    try:
        return int(_env("ADMIN_ID", "0") or 0)
    except ValueError:
        return 0


# --- конец бесплатной версии ----------------------------------------------------

def free_end_utc() -> Optional[datetime]:
    """HOUSING_FREE_END (дата, полночь по Берлину) как naive UTC; None, если дата не задана или неверна."""
    raw = _env("HOUSING_FREE_END", "2027-01-01")
    try:
        day = datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        return None
    return BERLIN.localize(day).astimezone(pytz.utc).replace(tzinfo=None)


def free_over(now: Optional[datetime] = None) -> bool:
    """Бесплатной версии больше нет: тарифы включены и дата прошла. `now` - naive UTC."""
    if not tiers_on():
        return False
    end = free_end_utc()
    if end is None:
        return False
    return (now or datetime.utcnow()) >= end


def free_end_label() -> str:
    """Дата конца бесплатной версии для текстов: «01.01.2027» (по Берлину); "" без даты."""
    end = free_end_utc()
    return pytz.utc.localize(end).astimezone(BERLIN).strftime("%d.%m.%Y") if end else ""


END_HINT_GAP_DAYS = 3


def end_hint_enabled() -> bool:
    return _env("HOUSING_FREE_END_HINT", "1") != "0"


def end_hint(user_id: int, lang: str, now: Optional[datetime] = None) -> str:
    """Одна строка бесплатному под квартирой: с такой-то даты бесплатной версии не будет. Тарифы включены,
    дата не прошла, выключатель не 0, в этом человеке не показывали последние 3 дня. Возвращает "" или
    "

<строка>" и запоминает показ. `now` - naive UTC."""
    if not tiers_on() or not end_hint_enabled():
        return ""
    end = free_end_utc()
    now = now or datetime.utcnow()
    if end is None or now >= end:
        return ""
    from datetime import timedelta

    import i18n

    session = DBSession()
    try:
        row = session.query(HousingEndHint).get(int(user_id))
        if row is not None and now - row.last_shown_at < timedelta(days=END_HINT_GAP_DAYS):
            return ""
        if row is None:
            session.add(HousingEndHint(user_id=int(user_id), last_shown_at=now))
        else:
            row.last_shown_at = now
        session.commit()
    except Exception:  # noqa: BLE001 - подсказка не должна мешать доставке квартиры
        session.rollback()
        return ""
    finally:
        session.close()
    return "\n\n" + i18n.t("tier.hint.free_end", lang, date=free_end_label())


# --- цены, сроки, скидки --------------------------------------------------------

def tier_price(tier: str) -> int:
    raw = _env("HOUSING_TIER_PRICE_" + tier.upper())
    try:
        value = int(float(raw.replace(",", "."))) if raw else DEFAULT_PRICES[tier]
    except ValueError:
        value = DEFAULT_PRICES[tier]
    return value if value > 0 else DEFAULT_PRICES[tier]


def discounts() -> Dict[int, int]:
    """{месяцы: скидка %}, в порядке возрастания; неверная запись пропускается."""
    result: Dict[int, int] = {}
    for part in _env("HOUSING_TIER_DISCOUNTS", DEFAULT_DISCOUNTS).split(","):
        try:
            months_raw, percent_raw = part.split(":")
            months, percent = int(months_raw), int(percent_raw)
        except ValueError:
            continue
        if months > 0 and 0 <= percent < 100:
            result[months] = percent
    return dict(sorted(result.items())) or {1: 0}


def terms() -> List[int]:
    return list(discounts())


def valid_tier(code: Optional[str]) -> bool:
    return code in TIER_CODES


def valid_term(months: int) -> bool:
    return int(months) in discounts()


def amount_eur(tier: str, months: int) -> int:
    """Сумма в целых евро, округление вниз (в пользу покупателя)."""
    percent = discounts()[int(months)]
    return tier_price(tier) * int(months) * (100 - percent) // 100


def saving_eur(tier: str, months: int) -> int:
    return tier_price(tier) * int(months) - amount_eur(tier, months)


def amount_uah(tier: str, months: int, rate: float) -> int:
    """Гривны как в прежнем потоке: курс из HOUSING_EUR_UAH_RATE, вверх до 10 грн."""
    raw = amount_eur(tier, months) * float(rate)
    return int(math.ceil(raw / UAH_ROUND_TO) * UAH_ROUND_TO)


# --- кто какого тарифа ------------------------------------------------------------

# Порядок «выше/ниже» для перехода на другой тариф: legacy (plus + папка, поиски без ограничений) между plus и max.
RANK = {BOT: 1, PLUS: 2, LEGACY: 3, MAX: 4}


def effective_tier(row, now: Optional[datetime] = None) -> Optional[str]:
    """Тариф строки подписки на момент `now` (naive UTC) с учётом отложенного перехода (tier_next)."""
    code = row.tier
    nxt = getattr(row, "tier_next", None)
    switch = getattr(row, "tier_switch_at", None)
    if nxt and switch and (now or datetime.utcnow()) >= switch:
        code = nxt
    return code if code in TIER_CODES else LEGACY


def row_tier(user_id: int) -> Optional[str]:
    """Тариф по строке подписки: bot/plus/max, legacy (оплатил до тарифов, подарок, пробный) или None."""
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).get(int(user_id))
        if row is None or not row.active:
            return None
        return effective_tier(row)
    finally:
        session.close()


def plan_purchase(cur: str, nxt: Optional[str], switch: Optional[datetime], old_expiry: Optional[datetime],
                  new: str, months: int, now: datetime, add_months) -> Tuple[str, Optional[str], Optional[datetime]]:
    """Правило перехода на другой тариф при покупке, пока прежний срок не кончился (09.12.2026):
    остаток прежнего срока сохраняется целиком, срок покупки просто добавляется (сумма сроков, как при
    продлении). Что идёт раньше: выше тариф - новый начинается сразу, затем остаток прежнего; ниже -
    прежний доходит до конца, затем новый. Тот же тариф - обычное продление.
    Возвращает (tier, tier_next, tier_switch_at). `add_months(datetime, n)` - как в grant_paid_months."""
    if not old_expiry or old_expiry <= now:
        return new, None, None
    if nxt and switch and switch > now:                 # переход уже запланирован
        if new == nxt:
            return cur, nxt, switch                     # продлён хвост
        if new == cur:
            return cur, nxt, add_months(switch, months)  # продлена первая часть
        cur = cur if RANK[cur] <= RANK[nxt] else nxt     # третий тариф: остаток сводим к младшему
    if cur == new:
        return new, None, None
    if RANK[new] > RANK[cur]:
        return new, cur, add_months(now, months)
    return cur, new, old_expiry


def tier_state(user_id: int, now: Optional[datetime] = None) -> Tuple[Optional[str], Optional[str], Optional[datetime]]:
    """(tier, tier_next, switch_at) строки подписки как есть на `now`: уже наступивший переход сведён в tier."""
    now = now or datetime.utcnow()
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).get(int(user_id))
        if row is None:
            return None, None, None
        cur = effective_tier(row, now)
        if row.tier_next and row.tier_switch_at and row.tier_switch_at > now:
            return (row.tier if row.tier in TIER_CODES else LEGACY), (
                row.tier_next if row.tier_next in TIER_CODES else LEGACY), row.tier_switch_at
        return cur, None, None
    finally:
        session.close()


def store_tier(user_id: int, tier: str, tier_next: Optional[str], switch: Optional[datetime]) -> None:
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).get(int(user_id))
        if row is None:
            return
        row.tier, row.tier_next, row.tier_switch_at = tier, tier_next, switch
        row.updated_at = datetime.utcnow()
        session.commit()
    finally:
        session.close()


def apply_purchase(user_id: int, new: str, months: int, before: Tuple, old_expiry: Optional[datetime],
                   add_months, now: Optional[datetime] = None) -> Tuple[str, Optional[str], Optional[datetime]]:
    """Записывает тариф после оплаты. `before` - tier_state() ДО продления срока, `old_expiry` - конец
    оплаченного срока до продления (None, если ничего не шло)."""
    now = now or datetime.utcnow()
    cur, nxt, switch = before
    plan = plan_purchase(cur or LEGACY, nxt, switch, old_expiry, new, months, now, add_months)
    store_tier(user_id, *plan)
    return plan


def tier_of(user_id: int) -> Optional[str]:
    """Тариф человека: админ = max, своя подписка, второй аккаунт «max», иначе None (бесплатный)."""
    uid = int(user_id)
    admin = _admin_id()
    if admin and uid == admin:
        return MAX
    own = row_tier(uid)
    if own:
        return own
    from user_jobs import housing_guest_store

    if feature_enabled(INVITE) and housing_guest_store.is_active_guest(uid):
        return GUEST
    return None


def feature_enabled(feature: str) -> bool:
    """Выключатель функции max (по умолчанию включены)."""
    name = _SWITCHES.get(feature)
    return True if name is None else _env(name, "1") != "0"


def can(user_id: int, feature: str) -> bool:
    """Есть ли у человека функция. Тарифы выключены: как раньше (платный = всё, что уже было),
    новых функций (guest, reply, scam) нет ни у кого."""
    if not tiers_on():
        if feature in _NEW_ONLY:
            return False
        from user_jobs import housing_tier

        return housing_tier.is_premium(int(user_id))
    tier = tier_of(user_id)
    if tier is None:
        return False
    if feature not in FEATURES[tier]:
        return False
    # Выключатель применяется к тарифам, для которых функция новая; у legacy папка заявителя
    # остаётся (она у них уже есть).
    if tier == LEGACY:
        return True
    return feature_enabled(feature)


def allowed(user_id: int, feature: str) -> bool:
    """Для мест, где функция раньше была у всех с доступом или у платных: тарифы выключены - True
    (прежнее поведение остаётся на месте вызова); включены - по тарифу, а бесплатному до конца
    бесплатной версии как сейчас (True), после неё False."""
    if not tiers_on():
        return True
    tier = tier_of(user_id)
    if tier is None:
        return not free_over()
    return can(user_id, feature)


def search_limit(user_id: int) -> Optional[int]:
    """Сколько поисков можно держать (None - без ограничения)."""
    if not tiers_on():
        from user_jobs import housing_tier

        return None if housing_tier.is_premium(int(user_id)) or int(user_id) == _admin_id() else FREE_SEARCH_LIMIT
    tier = tier_of(user_id)
    if tier is None:
        return FREE_SEARCH_LIMIT
    return SEARCH_LIMIT[tier]


def bridge_feature(domain: str, op_name: str) -> Optional[str]:
    """Какая функция нужна операции моста сайта (None - открыта всем с доступом).
    Сайт (Mini App с жильём) начинается с тарифа plus; письмо - plus; папка заявителя - max/legacy."""
    if domain == "letter":
        return LETTER
    if domain != "housing":
        return None
    if op_name in ("me", "status", "help", "plan"):
        return None
    if op_name.startswith("mappe_"):
        return MAPPE
    return SITE


def tier_label_key(tier: Optional[str]) -> str:
    return "tier.name." + (tier if tier in TIER_CODES else "legacy")
