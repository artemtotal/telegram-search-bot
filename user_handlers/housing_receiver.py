"""Local HTTP receiver for Immowelt notifications from the shared browser service."""

import html
import json
import logging
import os
import re
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlparse

import requests
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import NetworkError

import i18n
from database import DBSession, HousingDelivery, HousingPendingDelivery, ImmoweltListing
from user_jobs import housing_letter_store, housing_links, housing_pay_store, housing_site_buttons, housing_tier, housing_tiers, sublet


logger = logging.getLogger(__name__)
HOST = os.getenv("HOUSING_RECEIVER_HOST", "0.0.0.0")
PORT = int(os.getenv("HOUSING_RECEIVER_PORT", "5012") or 5012)
# Telegram кладёт в один альбом не больше 10 фото, сколько бы их ни было на карточке.
GALLERY_ALBUM_MAX = 10
# Подпись к фото Telegram обрезает жёстче обычного текста (1024 против 4096
# символов) — раньше этого лимита текст уходит подписью, дальше отдельным сообщением.
CAPTION_LIMIT = 1024
# Отложенное для бесплатного уровня, которое никак не уходит (человек
# заблокировал бота и т.п.), после стольких попыток выбрасывается.
PENDING_MAX_ATTEMPTS = 5
# Подписи ошибок, при которых запрос до Telegram заведомо не дошёл: соединение
# не открылось, значит сообщения человек не видел и повтор безопасен. Всё
# остальное (оборванный ответ, таймаут чтения) неоднозначно — там запрос уже
# ушёл, и повтор рискует прислать вторую копию одной квартиры.
_NOT_SENT_MARKERS = (
    "connect timeout",
    "connecttimeout",
    "timed out. (connect timeout",
    "failed to establish a new connection",
    "name or service not known",
    "temporary failure in name resolution",
)


def _text(value):
    return html.escape(str(value or "").strip())


def _already_delivered(user_id, listing_id):
    session = DBSession()
    try:
        return session.query(HousingDelivery).filter(
            HousingDelivery.user_id == int(user_id),
            HousingDelivery.listing_id == str(listing_id),
        ).first() is not None
    finally:
        session.close()


def _mark_delivered(user_id, listing_id):
    session = DBSession()
    try:
        exists = session.query(HousingDelivery).filter(
            HousingDelivery.user_id == int(user_id),
            HousingDelivery.listing_id == str(listing_id),
        ).first()
        if exists is None:
            session.add(HousingDelivery(
                user_id=int(user_id),
                listing_id=str(listing_id),
                sent_at=datetime.utcnow(),
            ))
            session.commit()
    finally:
        session.close()


def _request_never_left(exc):
    """Точно ли сообщение не ушло — только тогда повтор не создаст дубликат."""
    text = str(exc).casefold()
    return any(marker in text for marker in _NOT_SENT_MARKERS)


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def _parse_number(raw):
    """Best-effort extraction of a number from the relay's free-text fields
    (e.g. "950 €", "3 Zimmer", "75 m²", "1.200,50 €") — German formatting uses
    '.' as a thousands separator and ',' as the decimal point."""
    if raw is None:
        return None
    text = str(raw).strip().replace(".", "").replace(",", ".")
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group())
    except ValueError:
        return None


def _numbers(listing):
    return {
        "rooms": _parse_number(listing.get("rooms")),
        "area_m2": _parse_number(listing.get("area")),
        "price_eur": _parse_number(listing.get("price")),
    }


def _snapshot(listing):
    """Числа саме цієї відправки — для вечірньої самоперевірки."""
    snapshot = housing_tier.listing_snapshot(_numbers(listing))
    # 28.11.2026: у Immowelt нет своей таблицы фото; первое фото кладём в снимок, чтобы лента и карточка сайта его показали.
    first = next((str(u).strip() for u in (listing.get("images") or []) if str(u).strip().lower().startswith("http")), "")
    if not first:
        return snapshot
    try:
        data = json.loads(snapshot) if snapshot else {}
        data["img"] = first[:1000]
        return json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError):
        return snapshot


def _record_listing_for_stats(listing_id, listing):
    """Immowelt has no full-catalogue scan of its own in this bot — a
    separate relay service just forwards matches. So this is the only place
    we ever see an Immowelt listing; recording it here is what the housing
    stats dashboard (housing:stats) and the evening send audit draw on.

    Later deliveries refresh the numbers: the relay re-reads a card, and
    the audit has to judge a send by what was sent. Kept from the first
    one, a flat Immowelt first showed as 63 m² and then as 95 m² looked
    like it had gone to "from 80 m²" filters by mistake (audit 20.10.2026)."""
    fields = {
        "title": str(listing.get("title") or "").strip() or None,
        "address": str(listing.get("address") or "").strip() or None,
        "detail_url": str(listing.get("url") or "").strip() or None,
    }
    fields.update(_numbers(listing))
    session = DBSession()
    try:
        row = session.query(ImmoweltListing).get(listing_id)
        if row is None:
            session.add(ImmoweltListing(listing_key=listing_id, first_seen_at=datetime.utcnow(), **fields))
        else:
            for name, value in fields.items():
                if value is not None:
                    setattr(row, name, value)
        session.commit()
    finally:
        session.close()


def _queue_for_later(user_id, listing_id, payload, delay=None):
    """Free tier: keeps the flat and sends it once FREE_DELAY has passed
    (see `send_due_immowelt`). Returns False if it was already queued."""
    session = DBSession()
    try:
        exists = session.query(HousingPendingDelivery).filter(
            HousingPendingDelivery.user_id == int(user_id),
            HousingPendingDelivery.listing_id == str(listing_id),
        ).first()
        if exists is not None:
            return False
        now = datetime.utcnow()
        session.add(HousingPendingDelivery(
            user_id=int(user_id),
            listing_id=str(listing_id),
            payload=json.dumps(payload, ensure_ascii=False),
            due_at=now + (housing_tier.FREE_DELAY if delay is None else delay),
            attempts=0,
            created_at=now,
        ))
        session.commit()
        return True
    finally:
        session.close()


def immowelt_alive(listing_id):
    """True/False - is the flat still on Immowelt according to the latest
    wide pass of check-Wohnung; None - can't tell (receiver down, no recent
    pass, flat too old to judge). Only False holds a flat back."""
    try:
        response = requests.get(
            f"{housing_tier.CHECK_WOHNUNG_BASE_URL}/api/housing/immowelt/alive",
            params={"listing_id": str(listing_id)}, timeout=5,
        )
        response.raise_for_status()
        alive = response.json().get("alive")
    except Exception as exc:
        logger.warning("Could not ask whether Immowelt %s is still online: %s", listing_id, exc)
        return None
    return alive if isinstance(alive, bool) else None


def _immowelt_summary(payload):
    listing = payload.get("listing") if isinstance(payload, dict) else None
    listing = listing if isinstance(listing, dict) else {}
    parts = [
        _text(listing.get("title")), _text(listing.get("address")),
        _text(listing.get("rooms")), _text(listing.get("area")), _text(listing.get("price")),
    ]
    return " · ".join(part for part in parts if part)


def _tell_taken_down(bot, user_id, raw):
    """The free-tier flat waited out its delay but is gone from Immowelt:
    a short note instead of a dead link (25.10.2026)."""
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}
    listing_id = str(((payload.get("listing") if isinstance(payload, dict) else None) or {}).get("listing_id") or "")
    text, keyboard = housing_tier.missed_notice(
        user_id, "Immowelt", html.unescape(_immowelt_summary(payload)), listing_key=listing_id, source="immowelt",
    )
    bot.send_message(chat_id=int(user_id), text=text, parse_mode="HTML", reply_markup=keyboard)
    # Журнал «квартиру вже зняли» (повернення ушедших, housing_winback).
    housing_pay_store.log_missed(user_id, "immowelt", listing_id)


def _drop_pending_free(user_id: int) -> None:
    session = DBSession()
    try:
        session.query(HousingPendingDelivery).filter(HousingPendingDelivery.user_id == int(user_id)).delete()
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Could not drop the pending Immowelt flats of free user %s", user_id)
    finally:
        session.close()


def _drop_gone_user(user_id: int) -> int:
    """02.12.2026: человек заблокировал бота (403) - отложенные Immowelt-квартиры ему снимаем и не повторяем.

    Пометка та же, что у остальных источников (housing_tier.note_gone), плюс событие "blocked" в
    housing_leave - оно попадает в вечернюю сводку строкой «Заблокували бота: N».
    """
    from user_handlers import housing_leave

    if housing_tier.is_gone(user_id):
        pass
    elif housing_tier.ever_gone(user_id):
        # 23.12.2026: повторна спроба після давньої позначки (housing_tier.GONE_RETRY) не вдалась -
        # це не новий «Заблокували бота» у зведенні, лише «blocked_send».
        housing_tier.note_gone(user_id)
    else:
        housing_leave.record(user_id, "blocked")
        housing_tier.note_gone(user_id, persist=False)
    session = DBSession()
    try:
        removed = session.query(HousingPendingDelivery).filter(HousingPendingDelivery.user_id == user_id).delete()
        session.commit()
        return int(removed or 0)
    except Exception:
        session.rollback()
        logger.exception("Could not drop pending Immowelt flats of %s", user_id)
        return 0
    finally:
        session.close()


def send_due_immowelt(context):
    """Job: sends the free tier's Immowelt flats whose delay has run out.

    Someone who subscribed in the meantime gets theirs right away too - the
    delay is only for people who are still on the free tier. At night
    (housing_tier.night_hold) the flat waits for the morning instead.
    """
    bot = context.bot
    premium = housing_tier.premium_user_ids()
    now = datetime.utcnow()
    session = DBSession()
    try:
        rows = session.query(HousingPendingDelivery).order_by(HousingPendingDelivery.due_at.asc()).all()
        pending = [
            (row.id, int(row.user_id), row.payload, int(row.attempts or 0))
            for row in rows if row.due_at <= now or int(row.user_id) in premium
        ]
    finally:
        session.close()
    if housing_tiers.free_over(now):
        # Конец бесплатной версии: отложенное бесплатным не отправляем и убираем.
        for user_id in sorted({uid for _r, uid, _raw, _a in pending if uid not in premium}):
            _drop_pending_free(user_id)
        pending = [item for item in pending if item[1] in premium]
    held = {}
    for _row_id, user_id, _raw, _attempts in pending:
        if user_id not in held:
            held[user_id] = housing_tier.night_hold(user_id, user_id in premium, now)
    pending = [item for item in pending if not held[item[1]]]
    sent = 0
    for row_id, user_id, raw, attempts in pending:
        done = True
        if housing_tier.is_gone(user_id):
            _drop_gone_user(user_id)
            continue
        try:
            listing_id = str((json.loads(raw).get("listing") or {}).get("listing_id") or "")
            alive = immowelt_alive(listing_id) if listing_id else None
            if alive is False and user_id not in premium:
                _tell_taken_down(bot, user_id, raw)
                logger.info("Immowelt %s was taken down before the free delay ran out; told %s", listing_id, user_id)
                result = {}
            elif alive is False:
                # Підписка, квартира чекала тихої ночі й зникла: мертве посилання не шлемо.
                logger.info("Immowelt %s was taken down during %s's quiet night; dropped", listing_id, user_id)
                result = {}
            else:
                result = handle_immowelt_result(bot, json.loads(raw), release=True)
            sent += int(bool(result.get("ok")) and not result.get("duplicate") and not result.get("skipped"))
        except Exception as exc:
            if housing_tier.recipient_gone(exc) or housing_tier.is_gone(user_id):
                logger.info("Immowelt: %s blocked the bot, delayed flats dropped (%s)", user_id, exc)
                _drop_gone_user(user_id)
                continue
            logger.exception("Could not send a delayed Immowelt flat to %s", user_id)
            done = attempts + 1 >= PENDING_MAX_ATTEMPTS
        session = DBSession()
        try:
            row = session.query(HousingPendingDelivery).get(row_id)
            if row is not None:
                if done:
                    session.delete(row)
                else:
                    row.attempts = attempts + 1
                    row.due_at = now + timedelta(minutes=15)
                session.commit()
        finally:
            session.close()
    return {"sent": sent, "due": len(pending)}


def handle_immowelt_result(bot, payload, release=False):
    """`release=True` is the delayed send from `send_due_immowelt`: the
    free-tier hold has already been served, so it goes out now."""
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")
    if payload.get("source") != "immowelt":
        raise ValueError("unsupported housing source")

    user_id = int(payload.get("user_id") or 0)
    if user_id <= 0:
        raise ValueError("user_id is required")
    filter_title = str(payload.get("filter_title") or "").strip()
    if not filter_title:
        raise ValueError("filter_title is required")

    listing = payload.get("listing")
    if not isinstance(listing, dict):
        raise ValueError("listing must be an object")
    url = str(listing.get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc.casefold().endswith("immowelt.de"):
        raise ValueError("listing URL must be an Immowelt HTTPS URL")

    listing_id = str(listing.get("listing_id") or "").strip() or url
    _record_listing_for_stats(listing_id, listing)
    if _already_delivered(user_id, listing_id):
        # Отправитель повторяет объявление, когда не дождался ответа. Само
        # сообщение при этом уже у человека, так что второй раз слать нечего.
        logger.info("Immowelt listing %s already delivered to %s; skipping", listing_id, user_id)
        return {"ok": True, "duplicate": True}
    if (sublet.is_sublet(listing.get("title")) or sublet.is_room_sized(listing.get("area_m2"))) \
            and not sublet.wants_rooms(user_id):
        # «WG-Zimmer zur Miete auf Zeit» тощо — лише тим, хто шукає кімнату.
        logger.info("Immowelt listing %s is a sublet; %s is not looking for a room", listing_id, user_id)
        return {"ok": True, "skipped": "sublet"}

    premium = housing_tier.is_premium(user_id)
    if not premium and housing_tiers.free_over():
        # С HOUSING_FREE_END бесплатной версии нет: Immowelt-квартиры бесплатному не идут и не копятся.
        return {"ok": True, "skipped": "free_ended"}
    if not premium and not release:
        queued = _queue_for_later(user_id, listing_id, payload)
        return {"ok": True, "queued": True, "duplicate": not queued}
    if premium and not release and housing_tier.night_hold(user_id, True):
        # Тиха ніч підписки: квартира чекає в черзі до ранку (send_due_immowelt).
        queued = _queue_for_later(user_id, listing_id, payload, delay=timedelta(0))
        return {"ok": True, "queued": True, "duplicate": not queued}

    lang = i18n.get_lang(user_id)
    lines = [
        "🏠 <b>Нове житло на Immowelt</b>",
        "",
        "🔎 Фільтр: " + _text(filter_title),
        "<b>" + (_text(listing.get("title")) or "Mietwohnung") + "</b>",
        "📍 " + (_text(listing.get("address")) or "Adresse unbekannt"),
    ]
    if listing.get("price"):
        # Раніше до будь-якої ціни дописувалось «Kaltmiete». Приблизно кожне
        # п'ятнадцяте оголошення Immowelt публікують теплою ціною — і людина
        # бачила чужий підпис, тобто суму, більшу за холодну оренду, під виглядом
        # холодної. Тепер підпис ставиться лише тоді, коли картка сама його назвала.
        basis = str(listing.get("price_basis") or "").strip()
        label = i18n.t(f"housing.price.basis.{basis}", lang) if basis in ("kalt", "warm") else ""
        lines.append("💶 " + _text(listing["price"]) + (" " + label if label else ""))
    details = [
        _text(listing.get("rooms")),
        _text(listing.get("area")),
        _text(listing.get("floor")),
    ]
    details = [item for item in details if item]
    if details:
        lines.append("📐 " + " · ".join(details))
    if listing.get("availability"):
        lines.append("📅 " + _text(listing["availability"]))

    # Посилання через наш перехід (HOUSING_LINK_REDIRECT); будь-яка проблема - пряме.
    shown_url = housing_links.link_for(user_id, "immowelt", listing_id, url)
    rows = [[InlineKeyboardButton("Відкрити на Immowelt", url=shown_url)]]
    site = None
    try:
        # 28.11.2026 (H5a): над кнопкой портала — «🏠 Відкрити в Потсдамботі» (карточка этой квартиры на сайте внутри Telegram).
        site = housing_site_buttons.listing_keyboard(user_id, "immowelt", listing_id, "")
        if site is not None:
            rows = [list(row) for row in site.inline_keyboard] + rows
    except Exception:
        logger.exception("Could not add the site button to the Immowelt notification")
    keyboard = InlineKeyboardMarkup(rows)
    album_buttons = keyboard if site is not None else None
    text = "\n".join(lines)
    if not premium:
        text += housing_tier.free_footer(user_id)
        text += housing_links.free_social_footer(user_id, "immowelt", listing_id)
    text += housing_letter_store.letter_link(user_id, "immowelt", listing_id, premium)
    images = [str(u).strip() for u in (listing.get("images") or []) if str(u).strip()][:GALLERY_ALBUM_MAX]

    try:
        _send_immowelt_post(bot, user_id, images, text, keyboard, shown_url, album_buttons=album_buttons)
    except NetworkError as exc:
        if _request_never_left(exc):
            raise
        # Запрос ушёл, но ответ потерялся. На практике Telegram в этом случае
        # сообщение доставляет, поэтому отмечаем его отправленным: повтор
        # прислал бы человеку вторую копию той же квартиры.
        _mark_delivered(user_id, listing_id)
        housing_tier.log_sent(user_id, "immowelt", listing_id, delayed=not premium, snapshot=_snapshot(listing))
        logger.warning(
            "Immowelt listing %s to %s: response lost, assuming delivered (%s)",
            listing_id, user_id, exc,
        )
        return {"ok": True, "assumed_delivered": True}

    _mark_delivered(user_id, listing_id)
    housing_tier.log_sent(user_id, "immowelt", listing_id, delayed=not premium, snapshot=_snapshot(listing))
    return {"ok": True}


def _send_text_with_button(bot, chat_id, text, keyboard):
    bot.send_message(
        chat_id=chat_id, text=text, parse_mode="HTML",
        reply_markup=keyboard, disable_web_page_preview=True,
    )


def _send_immowelt_post(bot, chat_id, images, text, keyboard, url, album_buttons=None):
    """Шлёт квартиру фото с подписью, если фото есть, и текстом с кнопкой — если нет.

    Кнопка "Відкрити на Immowelt" остаётся на одиночном фото и на голом тексте
    (`send_photo`/`send_message` её поддерживают), но на альбоме
    (`send_media_group`) Telegram кнопок вообще не показывает — ссылка тогда
    идёт строкой в подписи. Если подпись всё равно не влезает в лимит фото
    (1024 против 4096 у обычного текста), фото уходят без неё, а тот же текст
    с кнопкой — отдельным сообщением следом, иначе объявление осталось бы
    вовсе без текста.
    """
    if not images:
        _send_text_with_button(bot, chat_id, text, keyboard)
        return
    if len(images) == 1:
        if len(text) <= CAPTION_LIMIT:
            bot.send_photo(chat_id=chat_id, photo=images[0], caption=text, parse_mode="HTML", reply_markup=keyboard)
        else:
            bot.send_photo(chat_id=chat_id, photo=images[0])
            _send_text_with_button(bot, chat_id, text, keyboard)
        return
    album_caption = text + "\n\n🔗 " + _text(url)
    if len(album_caption) <= CAPTION_LIMIT:
        media = [InputMediaPhoto(media=images[0], caption=album_caption, parse_mode="HTML")]
        media.extend(InputMediaPhoto(media=photo_url) for photo_url in images[1:])
        bot.send_media_group(chat_id=chat_id, media=media)
        housing_site_buttons.after_album(bot, chat_id, album_buttons)      # у альбома кнопок нет: 28.11.2026, H5a
    else:
        bot.send_media_group(chat_id=chat_id, media=[InputMediaPhoto(media=photo_url) for photo_url in images])
        _send_text_with_button(bot, chat_id, text, keyboard)


def handle_system_message(bot, payload):
    """Пересылает готовый HTML-текст одному человеку.

    Для heartbeat-алертов, денного дайджеста та зведення про перевищений
    ліміт — усе, що check-Wohnung раніше слав напряму зі свого окремого бота.
    Дедуплікації тут немає: на відміну від оголошень, ці повідомлення не
    мають стабільного ключа, а повторюються рідко й самі по собі ідемпотентні.
    """
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")
    user_id = int(payload.get("user_id") or 0)
    if user_id <= 0:
        raise ValueError("user_id is required")
    text = str(payload.get("text") or "").strip()
    if not text:
        raise ValueError("text is required")

    try:
        bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except NetworkError as exc:
        if _request_never_left(exc):
            raise
        logger.warning("System message to %s: response lost, assuming delivered (%s)", user_id, exc)
        return {"ok": True, "assumed_delivered": True}

    return {"ok": True}


def start_receiver(bot):
    server = ThreadingHTTPServer((HOST, PORT), _handler_factory(bot))
    thread = Thread(target=server.serve_forever, name="Thread-housing-receiver", daemon=True)
    thread.start()
    logger.info("Housing receiver started at http://%s:%s/housing/immowelt", HOST, PORT)
    return server


def _handler_factory(bot):
    class HousingReceiverHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            logger.info("Housing receiver: " + fmt, *args)

        def _json_response(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/health":
                self._json_response(404, {"ok": False, "error": "not found"})
                return
            self._json_response(200, {"ok": True})

        def do_POST(self):
            if self.path == "/housing/immowelt":
                handler, label = handle_immowelt_result, "Immowelt notification"
            elif self.path == "/housing/system":
                handler, label = handle_system_message, "system message"
            else:
                self._json_response(404, {"ok": False, "error": "not found"})
                return
            payload = None
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(min(length, 1024 * 1024))
                payload = json.loads(raw.decode("utf-8"))
                result = handler(bot, payload)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                logger.warning("Rejected %s: %s", label, exc)
                self._json_response(400, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                if housing_tier.recipient_gone(exc) and isinstance(payload, dict):
                    try:
                        uid = int(payload.get("user_id") or 0)
                    except (TypeError, ValueError):
                        uid = 0
                    if uid > 0:
                        logger.info("Immowelt: %s blocked the bot, notification dropped (%s)", uid, exc)
                        _drop_gone_user(uid)
                        self._json_response(200, {"ok": True, "skipped": True, "reason": "recipient_gone"})
                        return
                logger.exception("Could not process %s", label)
                self._json_response(500, {"ok": False, "error": "internal error"})
                return
            self._json_response(200, result)

    return HousingReceiverHandler
