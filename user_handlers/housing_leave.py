"""07.11.2026 (Артём): у вечірньому зведенні фільтрів - хто за добу заблокував бота або вимкнув моніторинг житла.

Блок: Telegram сам надсилає my_chat_member, коли людина в особистому чаті блокує бота (статус kicked) або
повертається (member). Вимкнув моніторинг: видалив останній фільтр житла (`housing_monitor._delete_one_filter`).
Миттєво адміну нічого не йде - тільки в зведенні 21:00 (див. feedback: рутина - лише вечірні зведення).
"""
import html
import logging
from datetime import datetime
from typing import Dict, List, Optional

from telegram import Update
from telegram.ext import CallbackContext, ChatMemberHandler, TypeHandler

from database import DBSession, HousingAccessUser, HousingLeaveEvent

logger = logging.getLogger(__name__)
SHOWN = 10
ACCESS_EXPIRING = "access_expiring"   # 01.12.2026: за 3 дні кінець платного доступу (дата - з housing_access_user)
ACCESS_EXPIRED = "access_expired"     # 01.12.2026: платний доступ закінчився, людина на безкоштовному рівні


def _has_filters(user_id: int) -> bool:
    try:
        from user_handlers import housing_monitor  # noqa: PLC0415 - цикл імпортів
        return bool(housing_monitor.user_filters(int(user_id)))
    except Exception:
        logger.exception("Could not count filters of %s", user_id)
        return False


def record(user_id: int, kind: str, had_filters: Optional[bool] = None) -> None:
    session = DBSession()
    try:
        session.add(HousingLeaveEvent(
            user_id=int(user_id), kind=kind,
            had_filters=_has_filters(user_id) if had_filters is None else bool(had_filters),
            created_at=datetime.utcnow(),
        ))
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not record leave event %s of %s", kind, user_id)
    finally:
        session.close()


def on_my_chat_member(update: Update, context: CallbackContext) -> None:
    m = update.my_chat_member
    if not m or m.chat.type != "private":
        return
    old, new = m.old_chat_member.status, m.new_chat_member.status
    if new == "kicked" and old != "kicked":
        record(m.chat.id, "blocked")
    elif old == "kicked" and new == "member":
        record(m.chat.id, "unblocked")
    if new == "kicked":
        _tier().note_gone(m.chat.id, persist=False)   # подію «blocked» щойно записано
    elif new == "member":
        _tier().clear_gone(m.chat.id)


def _tier():
    from user_jobs import housing_tier  # noqa: PLC0415 - цикл імпортів
    return housing_tier


def on_any_update(update: Update, context: CallbackContext) -> None:
    """01.12.2026: людина сама написала боту в особисті - їй знову можна слати квартири."""
    user = update.effective_user
    chat = update.effective_chat
    if getattr(update, "my_chat_member", None) is not None:
        return   # блок/розблок веде on_my_chat_member
    if user and chat and chat.type == "private":
        # 23.12.2026: позначка тепер у базі - повернення теж записуємо, інакше після перезапуску знову «заблокував».
        _tier().returned(user.id)


any_update_handler = TypeHandler(Update, on_any_update)
my_chat_member_handler = ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER)


def after_filter_deleted(user_id: int) -> None:
    """Викликається після видалення фільтра людиною: не лишилось жодного - моніторинг вимкнено."""
    if not _has_filters(user_id):
        record(user_id, "stopped", had_filters=False)


def events(since: datetime, until: datetime) -> List[Dict]:
    session = DBSession()
    try:
        rows = (session.query(HousingLeaveEvent)
                .filter(HousingLeaveEvent.created_at >= since, HousingLeaveEvent.created_at < until)
                .order_by(HousingLeaveEvent.created_at).all())
        return [{"user_id": r.user_id, "kind": r.kind, "had_filters": bool(r.had_filters)} for r in rows]
    finally:
        session.close()


def summary_lines(bot, since: datetime, until: datetime, display_name) -> List[str]:
    """Рядки для зведення: заблокували (і скільки з них мали фільтри), повернулись, вимкнули моніторинг."""
    evs = events(since, until)
    if not evs:
        return []
    last: Dict[int, Dict] = {}
    for ev in evs:   # за добу міг заблокувати й повернутись - рахуємо останній стан
        if ev["kind"] in ("blocked", "unblocked"):
            last[ev["user_id"]] = ev
    blocked = [e for e in last.values() if e["kind"] == "blocked"]
    back = [e for e in last.values() if e["kind"] == "unblocked"]
    stopped = list({e["user_id"]: e for e in evs if e["kind"] == "stopped"}.values())
    lines = []

    def names(items) -> str:
        out = []
        for e in items[:SHOWN]:
            try:
                name = display_name(bot.get_chat(e["user_id"]))
            except Exception:
                name = str(e["user_id"])
            out.append(f"{html.escape(name)} · <code>{e['user_id']}</code>" + (" (мав фільтри)" if e.get("had_filters") else ""))
        if len(items) > SHOWN:
            out.append(f"…і ще {len(items) - SHOWN}")
        return "\n".join("   " + x for x in out)

    if blocked:
        with_f = sum(1 for e in blocked if e["had_filters"])
        lines.append(f"🚫 Заблокували бота: <b>{len(blocked)}</b> (з фільтрами житла: {with_f})")
        lines.append(names(blocked))
    if stopped:
        lines.append(f"🔕 Вимкнули моніторинг (видалили всі фільтри): <b>{len(stopped)}</b>")
        lines.append(names(stopped))
    found = list({e["user_id"]: e for e in evs if e["kind"] == "found"}.values())
    if found:
        lines.append(f"🏠 Знайшли житло (позначили в боті): <b>{len(found)}</b>")
        lines.append(names(found))
    if back:
        lines.append(f"↩️ Повернулись (розблокували): <b>{len(back)}</b>")
    lines += access_lines(bot, evs, display_name)
    return lines


def _access_expires_at(user_id: int) -> Optional[datetime]:
    session = DBSession()
    try:
        row = session.query(HousingAccessUser).filter(HousingAccessUser.user_id == int(user_id)).first()
        return row.expires_at if row else None
    except Exception:
        logger.exception("Could not read the access expiry of %s", user_id)
        return None
    finally:
        session.close()


def access_lines(bot, evs: List[Dict], display_name) -> List[str]:
    """01.12.2026 (Артём): розділ «Доступ» - кінець платного доступу та попередження за 3 дні.

    Раніше обидва йшли адміну окремими повідомленнями. Людям їхні повідомлення йдуть як і йшли.
    """
    ended = list({e["user_id"]: e for e in evs if e["kind"] == ACCESS_EXPIRED}.values())
    soon = list({e["user_id"]: e for e in evs if e["kind"] == ACCESS_EXPIRING}.values())
    if not ended and not soon:
        return []

    def label(e, with_date: bool) -> str:
        try:
            name = display_name(bot.get_chat(e["user_id"]))
        except Exception:
            name = str(e["user_id"])
        text = f"   {html.escape(name)} · <code>{e['user_id']}</code>"
        if with_date:
            until = _access_expires_at(e["user_id"])
            if until:
                text += f" (до {until.strftime('%d.%m.%Y')})"
        return text

    lines = ["", "💎 <b>Доступ</b>"]
    if ended:
        lines.append(f"🆓 Платний доступ закінчився (тепер безкоштовний рівень): <b>{len(ended)}</b>")
        lines += [label(e, False) for e in ended[:SHOWN]]
        if len(ended) > SHOWN:
            lines.append(f"   …і ще {len(ended) - SHOWN}")
    if soon:
        lines.append(f"⏳ Закінчується за 3 дні: <b>{len(soon)}</b>")
        lines += [label(e, True) for e in soon[:SHOWN]]
        if len(soon) > SHOWN:
            lines.append(f"   …і ще {len(soon) - SHOWN}")
    return lines
