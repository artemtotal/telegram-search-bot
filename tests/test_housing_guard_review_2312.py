"""23.12.2026, независимая проверка ветки housing-guard-2312.

* 429 на карточке после удачных карточек больше не снимает только что поставленную паузу;
* Потсдам и карточки не уходят в паузу дольше часа (регионы - до 4 ч);
* «заблокировал бота» из базы: не действует, если после пометки квартира дошла; давняя пометка
  даёт одну попытку; неудачная попытка - не новый «Заблокували бота» в сводке;
* 401 (беда с токеном) - не «человек ушёл»;
* человек вернулся: любое сообщение в личку, оплата на сайте - снова получает;
* строка «Истекло» в сводку по умолчанию не идёт.
"""

import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from telegram.error import Unauthorized

from database import HousingLeaveEvent, HousingSendLog
from tests.test_housing_guard_2312 import T0, _Base
from user_jobs import admin_digest, housing_stale_states, housing_tier, immoscout_monitor, immoscout_parser


class ExposeAndPriorityTests(_Base):
    def test_a_429_after_some_cards_keeps_the_card_pause(self):
        answers = iter([SimpleNamespace(status_code=200, json=lambda: {}, raise_for_status=lambda: None),
                        SimpleNamespace(status_code=429, headers={}, json=lambda: {}, raise_for_status=lambda: None)])
        listings = [{"listing_key": "a"}, {"listing_key": "b"}, {"listing_key": "c"}]
        with mock.patch("requests.get", side_effect=lambda *a, **k: next(answers)), \
                mock.patch.object(immoscout_parser, "parse_expose", return_value={}), \
                mock.patch.object(immoscout_monitor.time, "sleep"):
            filled = immoscout_monitor._add_details(listings)
        self.assertEqual(filled, 1)
        self.assertTrue(immoscout_monitor.paused("expose"))
        self.assertEqual(immoscout_monitor.paused_until("expose") - self.clock.now, timedelta(minutes=30))

    def test_potsdam_and_cards_pause_at_most_an_hour_regions_up_to_four(self):
        def steps(kind):
            out = []
            for _ in range(4):
                until = immoscout_monitor._back_off(kind)
                out.append(int((until - self.clock.now).total_seconds() // 60))
                self.clock.now = until + timedelta(minutes=1)
            return out

        self.assertEqual(steps("potsdam"), [30, 60, 60, 60])
        self.assertEqual(steps("expose"), [30, 60, 60, 60])
        self.assertEqual(steps("berlin"), [30, 60, 120, 240])
        # Retry-After сервиса длиннее часа соблюдается и для Потсдама
        immoscout_monitor._succeeded("potsdam")
        until = immoscout_monitor._back_off("potsdam", timedelta(hours=3))
        self.assertEqual(until - self.clock.now, timedelta(hours=3))


class GoneMarksTests(_Base):
    def setUp(self):
        super().setUp()
        for name in ("_GONE_USERS", "_EVER_GONE"):
            getattr(housing_tier, name).clear()
            self.addCleanup(getattr(housing_tier, name).clear)
        housing_tier._GONE_AT.clear()
        self.addCleanup(housing_tier._GONE_AT.clear)
        self.addCleanup(setattr, housing_tier, "_gone_persist", False)
        self.addCleanup(setattr, housing_tier, "_gone_loaded", False)
        self.now = datetime.utcnow()

    def _event(self, user_id, kind, ago):
        session = self.Session()
        session.add(HousingLeaveEvent(user_id=user_id, kind=kind, had_filters=True, created_at=self.now - ago))
        session.commit()
        session.close()

    def _sent(self, user_id, ago):
        session = self.Session()
        session.add(HousingSendLog(user_id=user_id, source="kleinanzeigen", listing_key="k", delayed=False,
                                   sent_at=self.now - ago))
        session.commit()
        session.close()

    def _restart(self):
        housing_tier._GONE_USERS.clear()
        housing_tier._GONE_AT.clear()
        housing_tier._EVER_GONE.clear()
        housing_tier._gone_loaded = False
        housing_tier.enable_gone_persistence()

    def _kinds(self, user_id):
        session = self.Session()
        try:
            return [row.kind for row in session.query(HousingLeaveEvent).filter(HousingLeaveEvent.user_id == user_id)
                    .order_by(HousingLeaveEvent.id)]
        finally:
            session.close()

    def test_load_trusts_a_later_successful_send_and_retries_old_marks(self):
        self._event(1, "blocked", timedelta(days=3))                       # заблокировал, ничего не доходило
        self._event(2, "blocked", timedelta(days=3))
        self._sent(2, timedelta(days=1))                                    # «unblocked» потерялся, квартира дошла
        self._sent(1, timedelta(days=4))                                    # отправка ДО пометки не в счёт
        self._event(3, "blocked", timedelta(days=20))                       # давняя пометка
        self._event(4, "blocked", timedelta(days=5))
        self._event(4, "unblocked", timedelta(days=4))
        self._restart()
        self.assertTrue(housing_tier.is_gone(1))
        self.assertFalse(housing_tier.is_gone(2))
        self.assertFalse(housing_tier.ever_gone(2))
        self.assertFalse(housing_tier.is_gone(3))
        self.assertTrue(housing_tier.ever_gone(3))
        self.assertFalse(housing_tier.is_gone(4))

    def test_a_mark_expires_inside_a_running_bot_too(self):
        housing_tier._gone_loaded = True
        housing_tier.note_gone(7, persist=False)
        self.assertTrue(housing_tier.is_gone(7))
        with mock.patch.object(housing_tier, "utc_now", return_value=self.now + timedelta(days=15)):
            self.assertFalse(housing_tier.is_gone(7))

    def test_a_failed_retry_is_not_a_new_block_in_the_evening_digest(self):
        from user_handlers import housing_receiver

        self._event(3, "blocked", timedelta(days=20))
        self._restart()
        with mock.patch("user_handlers.housing_receiver.DBSession", self.Session), \
                mock.patch("user_handlers.housing_leave.DBSession", self.Session):
            housing_receiver._drop_gone_user(3)       # повторная попытка не удалась
            self.assertEqual(self._kinds(3), ["blocked", "blocked_send"])
            self.assertTrue(housing_tier.is_gone(3))
            housing_receiver._drop_gone_user(9)       # новый человек - как раньше, «blocked» в сводку
            self.assertIn("blocked", self._kinds(9))

    def test_a_bad_token_is_not_people_leaving(self):
        self.assertFalse(housing_tier.recipient_gone(Unauthorized("Unauthorized")))
        self.assertTrue(housing_tier.recipient_gone(Unauthorized("Forbidden: bot was blocked by the user")))
        self.assertTrue(housing_tier.recipient_gone(Unauthorized("Forbidden: user is deactivated")))

    def test_any_private_message_brings_a_blocked_person_back_and_it_survives_a_restart(self):
        from user_handlers import housing_leave

        self._event(5, "blocked", timedelta(days=1))
        self._restart()
        self.assertTrue(housing_tier.is_gone(5))
        update = SimpleNamespace(effective_user=SimpleNamespace(id=5), effective_chat=SimpleNamespace(type="private"),
                                 my_chat_member=None)
        housing_leave.on_any_update(update, None)
        self.assertFalse(housing_tier.is_gone(5))
        self._restart()
        self.assertFalse(housing_tier.is_gone(5))
        # в группе - не считается
        self._event(6, "blocked", timedelta(days=1))
        self._restart()
        group = SimpleNamespace(effective_user=SimpleNamespace(id=6), effective_chat=SimpleNamespace(type="supergroup"),
                                my_chat_member=None)
        housing_leave.on_any_update(group, None)
        self.assertTrue(housing_tier.is_gone(6))

    def test_unblock_from_telegram_brings_the_person_back(self):
        from user_handlers import housing_leave

        self._event(8, "blocked", timedelta(days=1))
        self._restart()
        member = SimpleNamespace(chat=SimpleNamespace(id=8, type="private"),
                                 old_chat_member=SimpleNamespace(status="kicked"),
                                 new_chat_member=SimpleNamespace(status="member"))
        with mock.patch("user_handlers.housing_leave.DBSession", self.Session), \
                mock.patch.object(housing_leave, "_has_filters", return_value=True):
            housing_leave.on_my_chat_member(SimpleNamespace(my_chat_member=member), None)
        self.assertFalse(housing_tier.is_gone(8))
        self._restart()
        self.assertFalse(housing_tier.is_gone(8))

    def test_paying_on_the_site_brings_the_person_back(self):
        from site_bridge import pay

        self._event(11, "blocked", timedelta(days=1))
        self._restart()
        with mock.patch.object(pay, "_hp", return_value=SimpleNamespace(enabled=lambda: False)):
            with self.assertRaises(pay.Refuse):
                pay.create(11, "uk", {})          # выключенная оплата - ничего не трогаем
        self.assertTrue(housing_tier.is_gone(11))
        with mock.patch.object(pay, "_hp", return_value=SimpleNamespace(enabled=lambda: True)), \
                mock.patch.object(pay, "_tiers_on", side_effect=RuntimeError("stop here")):
            with self.assertRaises(RuntimeError):
                pay.create(11, "uk", {})
        self.assertFalse(housing_tier.is_gone(11))


class ExpiredLineTests(_Base):
    def test_no_expired_line_in_the_digest_by_default(self):
        self.assertFalse(housing_stale_states.DIGEST_LINE)
        with mock.patch.object(housing_stale_states, "expire_payments", return_value=3), \
                mock.patch.object(housing_stale_states, "expire_drafts", return_value=1):
            self.assertEqual(housing_stale_states.run(T0), {"payments": 3, "drafts": 1})
        self.assertEqual([e for e in admin_digest.pending() if e["source"] == "housing:expired"], [])


if __name__ == "__main__":
    import unittest

    unittest.main()
