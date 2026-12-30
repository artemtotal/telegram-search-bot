"""WG-Gesucht: що зберігаємо (30.12.2026).

Лише номер, посилання й короткі поля для захисту від повторів. Імен авторів, вулиць, заголовків і
текстів оголошень тут немає; фото не зберігаємо, тільки його адресу на сервері площадки.
Рядок, якого давно не видно в списку, видаляється разом із позначками доставки (KEEP).

Таблиці живуть тут, а не в database.py: джерело окреме, за вимикачем, і не має своїх записів-фільтрів
у «Моїх фільтрах» — умови бере прямо з пошуку людини (housing_search).
"""

from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import BOOLEAN, DATE, DATETIME, FLOAT, INTEGER, TEXT, Column

from database import Base, DBSession, engine

SOURCE = "wggesucht"
LABEL = "WG-Gesucht"
KEEP = timedelta(days=60)


class WgGesuchtListing(Base):
    __tablename__ = 'wggesucht_listing'

    listing_key = Column(TEXT, primary_key=True)
    # Назва складена ботом («WG-Zimmer, 3er WG»), а не заголовок оголошення.
    title = Column(TEXT, nullable=False)
    address = Column(TEXT)
    region = Column(TEXT, nullable=False)
    kind = Column(TEXT, nullable=False)
    district = Column(TEXT)
    rooms = Column(FLOAT)
    area_m2 = Column(FLOAT)
    price_eur = Column(FLOAT)
    price_warm_eur = Column(FLOAT)
    wg_size = Column(INTEGER)
    living = Column(TEXT)
    wanted = Column(TEXT)
    from_date = Column(DATE)
    to_date = Column(DATE)
    tags = Column(TEXT)
    wbs = Column(TEXT)
    detail_url = Column(TEXT, nullable=False)
    cover_image_url = Column(TEXT)
    # True — вже висіло на першому проході: нікому не надсилаємо.
    baseline = Column(BOOLEAN, nullable=False, default=False)
    first_seen_at = Column(DATETIME, nullable=False)
    last_seen_at = Column(DATETIME, nullable=False)


class WgGesuchtDelivery(Base):
    __tablename__ = 'wggesucht_delivery'

    user_id = Column(INTEGER, primary_key=True)
    listing_key = Column(TEXT, primary_key=True)
    sent_at = Column(DATETIME, nullable=False)


class WgGesuchtUser(Base):
    """З якої миті людині надсилаємо: усе, що бот побачив раніше, для неї старе."""

    __tablename__ = 'wggesucht_user'

    user_id = Column(INTEGER, primary_key=True)
    started_at = Column(DATETIME, nullable=False)


class WgGesuchtStatus(Base):
    """Рядки: global — обхід, potsdam / berlin — останній вдалий обхід міста, pause — зупинка після відмови."""

    __tablename__ = 'wggesucht_status'

    key = Column(TEXT, primary_key=True)
    last_checked_at = Column(DATETIME)
    last_status = Column(TEXT)
    last_error = Column(TEXT)
    listings_count = Column(INTEGER, default=0)


TABLES = [model.__table__ for model in (WgGesuchtListing, WgGesuchtDelivery, WgGesuchtUser, WgGesuchtStatus)]
Base.metadata.create_all(engine, tables=TABLES)

FIELDS = (
    "region", "kind", "district", "rooms", "area_m2", "price_warm_eur", "wg_size", "living", "wanted",
    "from_date", "to_date", "tags", "wbs", "detail_url", "cover_image_url",
)


def utc_now() -> datetime:
    return datetime.utcnow()


def neutral_title(item: Dict) -> str:
    if item.get("kind") == "room":
        return "WG-Zimmer" + (f", {item['wg_size']}er WG" if item.get("wg_size") else "")
    return f"{item['rooms']:g}-Zimmer-Wohnung" if item.get("rooms") else "Wohnung"


def neutral_address(item: Dict) -> str:
    city = "Potsdam" if item.get("region") == "potsdam" else "Berlin"
    district = str(item.get("district") or "")
    if district.startswith(city):       # «Potsdam West» — назва району, місто двічі не пишемо
        return district
    return f"{city}, {district}" if district else city


def listing_to_dict(row: WgGesuchtListing) -> Dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def known_keys() -> Set[str]:
    session = DBSession()
    try:
        return {str(key) for (key,) in session.query(WgGesuchtListing.listing_key)}
    finally:
        session.close()


def upsert(listings: Iterable[Dict], baseline: bool = False, old_below: int = 0) -> int:
    """Скільки нових, які можна надсилати. Позначка «старе» ставиться лише новим рядкам і вже не знімається.
    `old_below`: номер не більший за цей — оголошення старе, його просто підняли нагору."""
    session = DBSession()
    try:
        now, new = utc_now(), 0
        for item in listings:
            key = str(item["listing_key"])
            row = session.query(WgGesuchtListing).get(key)
            if row is None:
                old = bool(baseline) or int(key) <= old_below
                row = WgGesuchtListing(listing_key=key, first_seen_at=now, baseline=old)
                session.add(row)
                new += not old
            for name in FIELDS:
                setattr(row, name, item.get(name))
            row.title = neutral_title(item)
            row.address = neutral_address(item)
            row.last_seen_at = now
        session.commit()
        return new
    finally:
        session.close()


def fresh_listings(since: datetime) -> List[Dict]:
    session = DBSession()
    try:
        rows = session.query(WgGesuchtListing).filter(
            WgGesuchtListing.baseline.is_(False), WgGesuchtListing.first_seen_at >= since,
        ).order_by(WgGesuchtListing.first_seen_at.desc(), WgGesuchtListing.listing_key.desc()).all()
        return [listing_to_dict(row) for row in rows]
    finally:
        session.close()


def drop_old(now: Optional[datetime] = None) -> int:
    session = DBSession()
    try:
        cutoff = (now or utc_now()) - KEEP
        old = [key for (key,) in session.query(WgGesuchtListing.listing_key).filter(WgGesuchtListing.last_seen_at < cutoff)]
        for start in range(0, len(old), 500):
            part = old[start:start + 500]
            for model in (WgGesuchtDelivery, WgGesuchtListing):
                session.query(model).filter(model.listing_key.in_(part)).delete(synchronize_session=False)
        session.commit()
        return len(old)
    finally:
        session.close()


def sync_users(enabled: Iterable[int]) -> Dict[int, datetime]:
    """Кому надсилаємо → з якої миті. Кого прибрали зі списку, починає заново, коли його повернуть."""
    wanted = {int(user_id) for user_id in enabled}
    session = DBSession()
    try:
        rows = {int(row.user_id): row for row in session.query(WgGesuchtUser)}
        for user_id, row in rows.items():
            if user_id not in wanted:
                session.delete(row)
        now = utc_now()
        for user_id in wanted - set(rows):
            session.add(WgGesuchtUser(user_id=user_id, started_at=now))
        session.commit()
        return {user_id: rows[user_id].started_at if user_id in rows else now for user_id in wanted}
    finally:
        session.close()


def delivered(user_id: int) -> Set[str]:
    session = DBSession()
    try:
        return {str(key) for (key,) in session.query(WgGesuchtDelivery.listing_key).filter(
            WgGesuchtDelivery.user_id == int(user_id))}
    finally:
        session.close()


def sent_since(user_id: int, since: datetime) -> int:
    session = DBSession()
    try:
        return session.query(WgGesuchtDelivery).filter(
            WgGesuchtDelivery.user_id == int(user_id), WgGesuchtDelivery.sent_at >= since).count()
    finally:
        session.close()


def mark_delivered(user_id: int, listing_key: str) -> None:
    session = DBSession()
    try:
        session.merge(WgGesuchtDelivery(user_id=int(user_id), listing_key=str(listing_key), sent_at=utc_now()))
        session.commit()
    finally:
        session.close()


def record_status(key: str, status: str, count: int = 0, error: str = "", at: Optional[datetime] = None) -> None:
    session = DBSession()
    try:
        session.merge(WgGesuchtStatus(
            key=key, last_checked_at=at or utc_now(), last_status=status, last_error=str(error or "")[:300],
            listings_count=int(count or 0),
        ))
        session.commit()
    finally:
        session.close()


def status(key: str) -> Dict:
    session = DBSession()
    try:
        row = session.query(WgGesuchtStatus).get(key)
        return {
            "at": row.last_checked_at, "status": row.last_status, "error": row.last_error, "count": row.listings_count or 0,
        } if row is not None else {}
    finally:
        session.close()


def pause() -> Tuple[Optional[datetime], int]:
    """(до якої миті мовчимо, котра відмова поспіль)."""
    row = status("pause")
    return (row.get("at"), int(row.get("count") or 0)) if row.get("status") == "paused" else (None, 0)
