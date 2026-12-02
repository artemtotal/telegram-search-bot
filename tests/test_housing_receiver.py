import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from telegram.error import NetworkError

from database import Base, HousingPendingDelivery, HousingSendLog, ImmoweltListing
from user_handlers import housing_receiver
from user_jobs import housing_tier


class FakeBot:
    def __init__(self, error=None):
        self.messages = []
        self.photos = []
        self.albums = []
        self.calls = []
        self.error = error

    def send_message(self, **kwargs):
        self.calls.append("message")
        if self.error is not None:
            raise self.error
        self.messages.append(kwargs)

    def send_photo(self, **kwargs):
        self.calls.append("photo")
        if self.error is not None:
            raise self.error
        self.photos.append(kwargs)

    def send_media_group(self, **kwargs):
        self.calls.append("album")
        if self.error is not None:
            raise self.error
        self.albums.append(kwargs)


def _payload(listing_id="abc", user_id=544675510, images=None, price_basis=None):
    listing = {
        "listing_id": listing_id,
        "url": "https://www.immowelt.de/expose/%s" % listing_id,
        "title": "Wohnung zur Miete",
        "price": "1.119 €",
        "rooms": "3 Zimmer",
        "address": "Brunnenallee 3 a, Waldstadt I, Potsdam (14478)",
    }
    if price_basis is not None:
        listing["price_basis"] = price_basis
    if images is not None:
        listing["images"] = images
    return {
        "source": "immowelt",
        "user_id": user_id,
        "filter_title": "Пошук Каті",
        "listing": listing,
    }


class HousingReceiverTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            'sqlite://',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self._original_session = housing_receiver.DBSession
        housing_receiver.DBSession = sessionmaker(bind=self.engine)
        self._original_tier_session = housing_tier.DBSession
        housing_tier.DBSession = sessionmaker(bind=self.engine)
        self._premium = mock.patch.object(housing_tier, 'is_premium', return_value=True)
        self._premium.start()
        # Без живого приёмника: «не знаю» - квартира уходит як звичайно.
        self._alive = mock.patch.object(housing_receiver, 'immowelt_alive', return_value=None)
        self._alive.start()

    def tearDown(self):
        self._alive.stop()
        self._premium.stop()
        housing_tier.DBSession = self._original_tier_session
        housing_receiver.DBSession = self._original_session
        self.engine.dispose()
    def test_immowelt_payload_is_sent_to_filter_owner(self):
        bot = FakeBot()
        payload = {
            "source": "immowelt",
            "user_id": 544675510,
            "filter_title": "Пошук Каті",
            "listing": {
                "listing_id": "abc",
                "url": "https://www.immowelt.de/expose/abc",
                "title": "Wohnung zur Miete",
                "price": "1.119 €",
                "rooms": "3 Zimmer",
                "area": "75,7 m²",
                "floor": "1. Geschoss",
                "availability": "frei ab 02.08.2026",
                "address": "Brunnenallee 3 a, Waldstadt I, Potsdam (14478)",
            },
        }

        result = housing_receiver.handle_immowelt_result(bot, payload)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(bot.messages[0]["chat_id"], 544675510)
        self.assertIn("Нове житло на Immowelt", bot.messages[0]["text"])
        self.assertIn("Пошук Каті", bot.messages[0]["text"])
        self.assertEqual(
            bot.messages[0]["reply_markup"].inline_keyboard[0][0].url,
            "https://www.immowelt.de/expose/abc",
        )

    def test_immowelt_listing_is_recorded_with_parsed_numbers_for_stats(self):
        bot = FakeBot()

        housing_receiver.handle_immowelt_result(bot, {
            "source": "immowelt",
            "user_id": 544675510,
            "filter_title": "Пошук Каті",
            "listing": {
                "listing_id": "abc",
                "url": "https://www.immowelt.de/expose/abc",
                "title": "Wohnung zur Miete",
                "price": "1.119 €",
                "rooms": "3 Zimmer",
                "area": "75,7 m²",
                "address": "Brunnenallee 3 a, Waldstadt I, Potsdam (14478)",
            },
        })

        session = housing_receiver.DBSession()
        try:
            row = session.query(ImmoweltListing).get("abc")
        finally:
            session.close()
        self.assertIsNotNone(row)
        self.assertEqual(row.rooms, 3.0)
        self.assertEqual(row.area_m2, 75.7)
        self.assertEqual(row.price_eur, 1119.0)

    def test_immowelt_listing_is_recorded_once_across_duplicate_deliveries(self):
        bot = FakeBot()

        housing_receiver.handle_immowelt_result(bot, _payload())
        housing_receiver.handle_immowelt_result(bot, _payload())

        session = housing_receiver.DBSession()
        try:
            count = session.query(ImmoweltListing).count()
        finally:
            session.close()
        self.assertEqual(count, 1)

    def test_a_later_delivery_refreshes_the_recorded_numbers(self):
        """Immowelt показав 63 м², потім 95 м²: аудит міряє тим, що пішло."""
        bot = FakeBot()
        first, later = _payload(), _payload(user_id=1)
        first["listing"]["area"] = "63 m²"
        later["listing"]["area"] = "95 m²"
        del later["listing"]["price"]

        housing_receiver.handle_immowelt_result(bot, first)
        housing_receiver.handle_immowelt_result(bot, later)

        session = housing_receiver.DBSession()
        try:
            row = session.query(ImmoweltListing).get("abc")
        finally:
            session.close()
        self.assertEqual(row.area_m2, 95.0)
        self.assertEqual(row.price_eur, 1119.0)  # не прийшло — лишається

    def test_parse_number_handles_missing_and_unparseable_values(self):
        self.assertIsNone(housing_receiver._parse_number(None))
        self.assertIsNone(housing_receiver._parse_number(""))
        self.assertIsNone(housing_receiver._parse_number("keine Angabe"))
        self.assertEqual(housing_receiver._parse_number("3,5 Zimmer"), 3.5)

    def test_immowelt_payload_rejects_non_immowelt_url(self):
        bot = FakeBot()
        payload = {
            "source": "immowelt",
            "user_id": 544675510,
            "filter_title": "Пошук Каті",
            "listing": {
                "listing_id": "abc",
                "url": "https://example.com/abc",
                "title": "Wohnung zur Miete",
                "address": "Potsdam",
            },
        }

        with self.assertRaisesRegex(ValueError, "Immowelt"):
            housing_receiver.handle_immowelt_result(bot, payload)

        self.assertEqual(bot.messages, [])

    def test_same_listing_is_not_sent_to_the_same_person_twice(self):
        bot = FakeBot()

        first = housing_receiver.handle_immowelt_result(bot, _payload())
        second = housing_receiver.handle_immowelt_result(bot, _payload())

        self.assertEqual(first, {"ok": True})
        self.assertEqual(second, {"ok": True, "duplicate": True})
        self.assertEqual(len(bot.messages), 1)

    def test_other_person_still_gets_the_same_listing(self):
        bot = FakeBot()

        housing_receiver.handle_immowelt_result(bot, _payload(user_id=1))
        housing_receiver.handle_immowelt_result(bot, _payload(user_id=2))

        self.assertEqual([m["chat_id"] for m in bot.messages], [1, 2])

    def test_lost_response_counts_as_delivered_and_blocks_the_retry(self):
        # Telegram доставляет сообщение и обрывает ответ: отправитель повторит,
        # и без этой ветки человек получил бы вторую копию.
        broken = FakeBot(error=NetworkError(
            "urllib3 HTTPError ('Connection aborted.', "
            "RemoteDisconnected('Remote end closed connection without response'))"
        ))

        result = housing_receiver.handle_immowelt_result(broken, _payload())

        self.assertEqual(result, {"ok": True, "assumed_delivered": True})

        retry = FakeBot()
        self.assertEqual(
            housing_receiver.handle_immowelt_result(retry, _payload()),
            {"ok": True, "duplicate": True},
        )
        self.assertEqual(retry.messages, [])

    def test_connect_timeout_stays_retryable(self):
        # Соединение не открылось — сообщения человек не видел, повтор обязан
        # состояться, иначе объявление потеряется совсем.
        broken = FakeBot(error=NetworkError(
            "urllib3 HTTPError HTTPSConnectionPool(host='api.telegram.org', port=443): "
            "Max retries exceeded (Caused by ConnectTimeoutError("
            "'Connection to api.telegram.org timed out. (connect timeout=5.0)'))"
        ))

        with self.assertRaises(NetworkError):
            housing_receiver.handle_immowelt_result(broken, _payload())

        retry = FakeBot()
        self.assertEqual(housing_receiver.handle_immowelt_result(retry, _payload()), {"ok": True})
        self.assertEqual(len(retry.messages), 1)

    def test_a_single_image_goes_out_as_a_photo_with_the_button(self):
        bot = FakeBot()

        result = housing_receiver.handle_immowelt_result(
            bot, _payload(images=["https://mms.immowelt.de/a.jpg"]),
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(bot.calls, ["photo"])
        self.assertEqual(bot.photos[0]["chat_id"], 544675510)
        self.assertEqual(bot.photos[0]["photo"], "https://mms.immowelt.de/a.jpg")
        self.assertIn("Нове житло на Immowelt", bot.photos[0]["caption"])
        self.assertEqual(
            bot.photos[0]["reply_markup"].inline_keyboard[0][0].url,
            "https://www.immowelt.de/expose/abc",
        )

    def test_several_images_go_out_as_one_album_with_the_link_in_the_caption(self):
        bot = FakeBot()

        result = housing_receiver.handle_immowelt_result(
            bot, _payload(images=["https://mms.immowelt.de/a.jpg", "https://mms.immowelt.de/b.jpg"]),
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(bot.calls, ["album"])
        media = bot.albums[0]["media"]
        self.assertEqual(len(media), 2)
        self.assertIn("Нове житло на Immowelt", media[0].caption)
        # Кнопки на альбоме Telegram не показывает — ссылка идёт в тексте подписи.
        self.assertIn("https://www.immowelt.de/expose/abc", media[0].caption)
        self.assertIsNone(getattr(media[1], "caption", None))

    def test_more_images_than_an_album_holds_are_trimmed(self):
        bot = FakeBot()
        images = ["https://mms.immowelt.de/%s.jpg" % i for i in range(14)]

        housing_receiver.handle_immowelt_result(bot, _payload(images=images))

        self.assertEqual(len(bot.albums[0]["media"]), housing_receiver.GALLERY_ALBUM_MAX)

    def test_a_listing_without_images_still_uses_text_and_the_button(self):
        bot = FakeBot()

        result = housing_receiver.handle_immowelt_result(bot, _payload(images=[]))

        self.assertEqual(result, {"ok": True})
        self.assertEqual(bot.calls, ["message"])

    def test_an_oversized_single_photo_caption_falls_back_to_photo_plus_text(self):
        bot = FakeBot()
        payload = _payload(images=["https://mms.immowelt.de/a.jpg"])
        payload["filter_title"] = "x" * (housing_receiver.CAPTION_LIMIT + 1)

        housing_receiver.handle_immowelt_result(bot, payload)

        self.assertEqual(bot.calls, ["photo", "message"])
        self.assertNotIn("caption", bot.photos[0])
        self.assertEqual(
            bot.messages[0]["reply_markup"].inline_keyboard[0][0].url,
            "https://www.immowelt.de/expose/abc",
        )

    def test_an_oversized_album_caption_falls_back_to_album_plus_text(self):
        bot = FakeBot()
        payload = _payload(images=["https://mms.immowelt.de/a.jpg", "https://mms.immowelt.de/b.jpg"])
        payload["filter_title"] = "x" * (housing_receiver.CAPTION_LIMIT + 1)

        housing_receiver.handle_immowelt_result(bot, payload)

        self.assertEqual(bot.calls, ["album", "message"])
        self.assertIsNone(getattr(bot.albums[0]["media"][0], "caption", None))

    def test_system_message_is_sent_as_html(self):
        bot = FakeBot()

        result = housing_receiver.handle_system_message(bot, {"user_id": 312029534, "text": "🟡 <b>Тест</b>"})

        self.assertEqual(result, {"ok": True})
        self.assertEqual(bot.messages[0]["chat_id"], 312029534)
        self.assertEqual(bot.messages[0]["text"], "🟡 <b>Тест</b>")
        self.assertEqual(bot.messages[0]["parse_mode"], "HTML")

    def test_system_message_requires_user_id_and_text(self):
        bot = FakeBot()

        with self.assertRaisesRegex(ValueError, "user_id"):
            housing_receiver.handle_system_message(bot, {"text": "hi"})
        with self.assertRaisesRegex(ValueError, "text"):
            housing_receiver.handle_system_message(bot, {"user_id": 1})
        self.assertEqual(bot.messages, [])

    def test_system_message_lost_response_counts_as_delivered(self):
        broken = FakeBot(error=NetworkError(
            "urllib3 HTTPError ('Connection aborted.', "
            "RemoteDisconnected('Remote end closed connection without response'))"
        ))

        result = housing_receiver.handle_system_message(broken, {"user_id": 1, "text": "hi"})

        self.assertEqual(result, {"ok": True, "assumed_delivered": True})

    def test_system_message_connect_timeout_stays_retryable(self):
        broken = FakeBot(error=NetworkError(
            "urllib3 HTTPError HTTPSConnectionPool(host='api.telegram.org', port=443): "
            "Max retries exceeded (Caused by ConnectTimeoutError("
            "'Connection to api.telegram.org timed out. (connect timeout=5.0)'))"
        ))

        with self.assertRaises(NetworkError):
            housing_receiver.handle_system_message(broken, {"user_id": 1, "text": "hi"})


if __name__ == "__main__":
    unittest.main()


class ImmoweltPriceLabelTests(unittest.TestCase):
    """Підпис під ціною має відповідати тому, що написано в картці.

    Раніше до будь-якої ціни дописувалось «Kaltmiete», тож приблизно кожне
    п'ятнадцяте оголошення — те, яке Immowelt публікує теплою ціною —
    приходило людині з чужим підписом.
    """

    def setUp(self):
        self.engine = create_engine(
            'sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self._original_session = housing_receiver.DBSession
        housing_receiver.DBSession = sessionmaker(bind=self.engine)
        self._original_i18n_session = housing_receiver.i18n.user_settings_store.DBSession
        housing_receiver.i18n.user_settings_store.DBSession = sessionmaker(bind=self.engine)
        self._original_tier_session = housing_tier.DBSession
        housing_tier.DBSession = sessionmaker(bind=self.engine)
        self._premium = mock.patch.object(housing_tier, 'is_premium', return_value=True)
        self._premium.start()
        # Без живого приёмника: «не знаю» - квартира уходит як звичайно.
        self._alive = mock.patch.object(housing_receiver, 'immowelt_alive', return_value=None)
        self._alive.start()

    def tearDown(self):
        self._alive.stop()
        self._premium.stop()
        housing_tier.DBSession = self._original_tier_session
        housing_receiver.DBSession = self._original_session
        housing_receiver.i18n.user_settings_store.DBSession = self._original_i18n_session
        self.engine.dispose()

    def _text_for(self, **kwargs):
        bot = FakeBot()
        housing_receiver.handle_immowelt_result(bot, _payload(**kwargs))
        return bot.messages[-1]['text']

    def test_site_button_is_added_above_the_portal_button_and_text_is_unchanged(self):
        """28.11.2026 (H5a): «🏠 Відкрити в Потсдамботі» над «Відкрити на Immowelt»; текст уведомления тот же."""
        from user_handlers import masters_hint
        plain = FakeBot()
        housing_receiver.handle_immowelt_result(plain, _payload(listing_id='site-plain'))
        marked = FakeBot()
        with mock.patch.multiple(masters_hint, APP_LINK='https://t.me/Potsdambot/potsdam', SITE_BUTTONS=True), \
                mock.patch('user_jobs.housing_letter_store.ref_for', return_value=321):
            housing_receiver.handle_immowelt_result(marked, _payload(listing_id='site-marked'))
        sent_plain = (plain.messages or plain.photos)[-1]
        sent_marked = (marked.messages or marked.photos)[-1]
        self.assertEqual(sent_plain.get('text', sent_plain.get('caption')).replace('site-plain', 'X'),
                         sent_marked.get('text', sent_marked.get('caption')).replace('site-marked', 'X'))
        rows = sent_marked['reply_markup'].inline_keyboard
        self.assertEqual(rows[0][0].url, 'https://t.me/Potsdambot/potsdam?startapp=go_housing_listing_321')
        self.assertEqual(rows[1][0].text, 'Відкрити на Immowelt')
        self.assertEqual(len(sent_plain['reply_markup'].inline_keyboard), 1)

    def test_a_cold_price_is_labelled_cold(self):
        self.assertIn('Kaltmiete', self._text_for(price_basis='kalt'))

    def test_a_warm_price_is_labelled_warm(self):
        text = self._text_for(listing_id='warm', price_basis='warm')

        self.assertIn('Warmmiete', text)
        self.assertNotIn('Kaltmiete', text)

    def test_an_unlabelled_price_gets_no_label_at_all(self):
        text = self._text_for(listing_id='plain')

        self.assertIn('1.119', text)
        self.assertNotIn('Kaltmiete', text)
        self.assertNotIn('Warmmiete', text)


class ImmoweltFreeTierTests(unittest.TestCase):
    """Free tier: an Immowelt flat is held for FREE_DELAY, then sent."""

    PAYLOAD = {
        "source": "immowelt",
        "user_id": 777,
        "filter_title": "2 кімнати",
        "listing": {
            "listing_id": "iw-1",
            "url": "https://www.immowelt.de/expose/iw-1",
            "title": "Wohnung",
            "address": "Potsdam",
            "price": "600 €",
        },
    }

    def setUp(self):
        self.engine = create_engine(
            'sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self._sessions = []
        for module in (housing_receiver, housing_tier, housing_receiver.i18n.user_settings_store):
            self._sessions.append((module, module.DBSession))
            module.DBSession = sessionmaker(bind=self.engine)
        self.premium_ids = set()
        self._premium = mock.patch.object(housing_tier, 'premium_user_ids', side_effect=lambda: set(self.premium_ids))
        self._premium.start()
        # Без живого приёмника: «не знаю» - квартира уходит як звичайно.
        self._alive = mock.patch.object(housing_receiver, 'immowelt_alive', return_value=None)
        self._alive.start()

    def tearDown(self):
        self._alive.stop()
        self._premium.stop()
        for module, session in self._sessions:
            module.DBSession = session
        self.engine.dispose()

    def _pending(self):
        session = housing_receiver.DBSession()
        try:
            return session.query(HousingPendingDelivery).all()
        finally:
            session.close()

    def _logged(self):
        session = housing_receiver.DBSession()
        try:
            return [(row.user_id, row.source, row.listing_key, row.delayed) for row in session.query(HousingSendLog).all()]
        finally:
            session.close()

    def test_a_free_user_gets_nothing_right_away_and_the_flat_is_queued(self):
        bot = FakeBot()

        result = housing_receiver.handle_immowelt_result(bot, dict(self.PAYLOAD))

        self.assertTrue(result['queued'])
        self.assertEqual(bot.messages, [])
        [row] = self._pending()
        self.assertEqual((row.user_id, row.listing_id), (777, 'iw-1'))
        self.assertAlmostEqual(row.due_at, datetime.utcnow() + housing_tier.FREE_DELAY, delta=timedelta(minutes=1))

    def test_the_same_flat_is_queued_once(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        result = housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))

        self.assertTrue(result['duplicate'])
        self.assertEqual(len(self._pending()), 1)

    def test_nothing_goes_out_before_the_delay_is_over(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        bot = FakeBot()

        housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(bot.messages, [])
        self.assertEqual(len(self._pending()), 1)

    def test_once_due_it_goes_out_with_the_free_tier_note_and_is_logged(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()

        housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(len(bot.messages), 1)
        self.assertIn('5 €', bot.messages[0]['text'])
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._logged(), [(777, 'immowelt', 'iw-1', True)])

    def test_someone_who_subscribed_meanwhile_gets_it_right_away(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        self.premium_ids.add(777)
        bot = FakeBot()

        housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(len(bot.messages), 1)
        self.assertNotIn('5 €', bot.messages[0]['text'])
        self.assertEqual(self._logged(), [(777, 'immowelt', 'iw-1', False)])

    def test_a_subscriber_gets_it_at_once(self):
        self.premium_ids.add(777)
        bot = FakeBot()

        housing_receiver.handle_immowelt_result(bot, dict(self.PAYLOAD))

        self.assertEqual(len(bot.messages), 1)
        self.assertEqual(self._pending(), [])

    def test_a_user_who_blocked_the_bot_gets_no_retries_and_is_marked(self):
        from telegram.error import Unauthorized

        self.addCleanup(housing_tier.clear_gone, 777)
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()
        bot.send_message = mock.Mock(side_effect=Unauthorized("Forbidden: bot was blocked by the user"))

        with mock.patch('user_handlers.housing_leave.record') as record:
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))
            first_calls = bot.send_message.call_count
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(self._pending(), [])
        self.assertTrue(housing_tier.is_gone(777))
        record.assert_called_once_with(777, "blocked")
        self.assertEqual(bot.send_message.call_count, first_calls)   # второго захода к тому же человеку нет

    def test_a_gone_user_does_not_get_new_delayed_flats_tried(self):
        self.addCleanup(housing_tier.clear_gone, 777)
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        housing_tier.note_gone(777)
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()
        with mock.patch('user_handlers.housing_leave.record'):
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))
        self.assertEqual(bot.messages, [])
        self.assertEqual(self._pending(), [])

    def test_a_flat_taken_down_meanwhile_brings_a_note_instead_of_a_dead_link(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()

        with mock.patch.object(housing_receiver, 'immowelt_alive', return_value=False):
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        [message] = bot.messages
        self.assertIn('вже зняли', message['text'])
        self.assertIn('Immowelt', message['text'])
        self.assertEqual(self._pending(), [])
        self.assertEqual(self._logged(), [])

    def test_when_the_receiver_cannot_tell_the_flat_goes_out_as_usual(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()

        with mock.patch.object(housing_receiver, 'immowelt_alive', return_value=None):
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(len(bot.messages), 1)
        self.assertNotIn('вже зняли', bot.messages[0]['text'])

    def test_a_due_free_flat_goes_out_at_night_too(self):
        housing_receiver.handle_immowelt_result(FakeBot(), dict(self.PAYLOAD))
        session = housing_receiver.DBSession()
        session.query(HousingPendingDelivery).update({"due_at": datetime.utcnow() - timedelta(minutes=1)})
        session.commit()
        session.close()
        bot = FakeBot()

        with mock.patch.object(housing_tier, 'is_quiet_hours', return_value=True):
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))

        self.assertEqual(len(bot.messages), 1)

    def test_a_subscriber_flat_at_night_waits_for_the_morning(self):
        self.premium_ids.add(777)
        bot = FakeBot()
        with mock.patch.object(housing_tier, 'is_quiet_hours', return_value=True), \
                mock.patch.object(housing_tier, 'wants_quiet_night', return_value=True):
            result = housing_receiver.handle_immowelt_result(bot, dict(self.PAYLOAD))
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))
        self.assertTrue(result['queued'])
        self.assertEqual(bot.messages, [])
        self.assertEqual(len(self._pending()), 1)

        with mock.patch.object(housing_tier, 'is_quiet_hours', return_value=False):
            housing_receiver.send_due_immowelt(SimpleNamespace(bot=bot))
        self.assertEqual(len(bot.messages), 1)
        self.assertNotIn('5 €', bot.messages[0]['text'])
        self.assertEqual(self._pending(), [])

if __name__ == '__main__':
    unittest.main()
