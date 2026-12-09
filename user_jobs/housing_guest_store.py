"""Подписка на двоих (тариф max): приглашение второго аккаунта Telegram по ссылке.

Владелец (его подписка тарифа max активна) создаёт приглашение - код в ссылке t.me/<бот>?start=gs<код>.
Второй человек открывает ссылку и становится guest: те же квартиры, свои поиски. Подписка владельца
кончилась - второй аккаунт отключается сам (активность считается по владельцу, см. active_guest_ids).
У владельца одно приглашение или один гость за раз. Без зависимостей от housing_tiers (избегаем кругового импорта).
"""

import secrets
from datetime import datetime
from typing import Optional, Set

from database import DBSession, HousingAccessUser, HousingGuest

INVITED = "invited"
ACTIVE = "active"
REVOKED = "revoked"
CODE_PREFIX = "gs"


def utc_now() -> datetime:
    return datetime.utcnow()


def _owner_is_max(session, owner_id: int) -> bool:
    import os

    try:
        admin = int(os.getenv("ADMIN_ID", "0") or 0)
    except ValueError:
        admin = 0
    if admin and int(owner_id) == admin:
        return True
    row = session.query(HousingAccessUser).get(int(owner_id))
    if not (row and row.active):
        return False
    from user_jobs import housing_tiers

    return housing_tiers.effective_tier(row) == housing_tiers.MAX


def current_for_owner(owner_id: int) -> Optional[HousingGuest]:
    """Приглашение или гость владельца (не отозванный)."""
    session = DBSession()
    try:
        row = (
            session.query(HousingGuest)
            .filter(HousingGuest.owner_id == int(owner_id), HousingGuest.status.in_((INVITED, ACTIVE)))
            .order_by(HousingGuest.id.desc()).first()
        )
        if row is not None:
            session.expunge(row)
        return row
    finally:
        session.close()


def create_invite(owner_id: int) -> Optional[HousingGuest]:
    """Новое приглашение; None, если у владельца не тариф max. Прежнее неиспользованное заменяется новым,
    уже принятое - нет (сначала отозвать)."""
    session = DBSession()
    try:
        if not _owner_is_max(session, owner_id):
            return None
        existing = (
            session.query(HousingGuest)
            .filter(HousingGuest.owner_id == int(owner_id), HousingGuest.status.in_((INVITED, ACTIVE)))
            .order_by(HousingGuest.id.desc()).first()
        )
        if existing is not None and existing.status == ACTIVE:
            session.expunge(existing)
            return existing
        if existing is not None:
            existing.status = REVOKED
        row = HousingGuest(
            owner_id=int(owner_id), code=secrets.token_urlsafe(9).replace("-", "a").replace("_", "b"),
            status=INVITED, created_at=utc_now(),
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
        return row
    finally:
        session.close()


def accept(code: str, guest_id: int) -> str:
    """Принять приглашение: ok / unknown / own (владелец открыл свою ссылку) / paid (у человека уже своя подписка) /
    taken (занято другим) / owner_ended (подписка владельца кончилась)."""
    session = DBSession()
    try:
        row = session.query(HousingGuest).filter(HousingGuest.code == str(code)).first()
        if row is None or row.status == REVOKED:
            return "unknown"
        if int(row.owner_id) == int(guest_id):
            return "own"
        if row.status == ACTIVE:
            return "ok" if int(row.guest_id or 0) == int(guest_id) else "taken"
        if not _owner_is_max(session, row.owner_id):
            return "owner_ended"
        own = session.query(HousingAccessUser).get(int(guest_id))
        if own is not None and own.active:
            return "paid"
        row.guest_id = int(guest_id)
        row.status = ACTIVE
        row.accepted_at = utc_now()
        session.commit()
        return "ok"
    finally:
        session.close()


def revoke(owner_id: int) -> bool:
    session = DBSession()
    try:
        rows = session.query(HousingGuest).filter(
            HousingGuest.owner_id == int(owner_id), HousingGuest.status.in_((INVITED, ACTIVE))).all()
        for row in rows:
            row.status = REVOKED
        session.commit()
        return bool(rows)
    finally:
        session.close()


def guest_leave(guest_id: int) -> bool:
    session = DBSession()
    try:
        rows = session.query(HousingGuest).filter(
            HousingGuest.guest_id == int(guest_id), HousingGuest.status == ACTIVE).all()
        for row in rows:
            row.status = REVOKED
        session.commit()
        return bool(rows)
    finally:
        session.close()


def owner_of(guest_id: int) -> Optional[int]:
    session = DBSession()
    try:
        row = session.query(HousingGuest).filter(
            HousingGuest.guest_id == int(guest_id), HousingGuest.status == ACTIVE).first()
        if row is None or not _owner_is_max(session, row.owner_id):
            return None
        return int(row.owner_id)
    finally:
        session.close()


def is_active_guest(guest_id: int) -> bool:
    return owner_of(guest_id) is not None


def active_guest_ids() -> Set[int]:
    """Все гости, у которых подписка владельца (тариф max) активна."""
    session = DBSession()
    try:
        rows = session.query(HousingGuest).filter(HousingGuest.status == ACTIVE).all()
        return {int(r.guest_id) for r in rows if r.guest_id and _owner_is_max(session, r.owner_id)}
    finally:
        session.close()
