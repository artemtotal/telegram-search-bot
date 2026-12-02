import json
import os
import unittest

import digest_capture
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import user_handlers.econsul_monitor as monitor
from database import (
    DBSession,
    EconsulDay,
    EconsulService,
    EconsulSnapshot,
    EconsulState,
    EqueueAvailableSighting,
    EqueueSubscription,
)


ADMIN = 900100001
USER_ALL = 900100002
USER_PASSPORT = 900100003
USER_OTHER = 900100004


def _payload(days_by_code, status="ok"):
    return {
        "source": "econsul_berlin",
        "status": status,
        "institution": {"code": "u1", "name": "Посольство України у ФРН"},
        "services": [
            {"code": code, "name": name, "minutes": 20, "served": True, "days": days}
            for code, (name, days) in days_by_code.items()
        ],
    }


def _day(date, count, first="09:00"):
    return {"date": date, "count": count, "first": first}


class EconsulMonitorTest(unittest.TestCase):
    def setUp(self):
        self._clean()
        self.bot = mock.Mock()
        digest_capture.route(self, self.bot, admin=ADMIN)
        patcher = mock.patch.object(monitor, "ADMIN_ID", ADMIN)
        patcher.start()
        self.addCleanup(patcher.stop)
        lang = mock.patch.object(monitor.i18n, "get_lang", return_value="uk")
        lang.start()
        self.addCleanup(lang.stop)
        # Без підписників бот не кличе адміна входити (див. test_support).
        people = mock.patch.object(monitor, "active_people", return_value=1)
        people.start()
        self.addCleanup(people.stop)
        self.addCleanup(self._clean)

    def _clean(self):
        session = DBSession()
        try:
            session.query(EconsulState).delete()
            session.query(EconsulService).delete()
            session.query(EconsulDay).delete()
            session.query(EconsulSnapshot).delete()
            session.query(EqueueAvailableSighting).filter(
                EqueueAvailableSighting.service == monitor.SOURCE
            ).delete(synchronize_session=False)
            session.query(EqueueSubscription).filter(
                EqueueSubscription.service.like(monitor.SUB_PREFIX + "%")
            ).delete(synchronize_session=False)
            session.commit()
        finally:
            session.close()

    def _subscribe(self, user_id, action):
        session = DBSession()
        try:
            monitor._subscribe(session, SimpleNamespace(id=user_id, username="", full_name=""), {"*"} if action == "all" else {action})
            session.commit()
        finally:
            session.close()

    def _sent_to(self):
        return [call.args[0] for call in self.bot.send_message.call_args_list]

    def test_first_result_is_a_baseline_without_notifications(self):
        self._subscribe(USER_ALL, "all")

        result = monitor.handle_browser_result(
            self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 5)])})
        )

        self.assertTrue(result["baseline"])
        self.bot.send_message.assert_not_called()

    def test_new_date_notifies_only_matching_subscribers(self):
        monitor.handle_browser_result(self.bot, _payload({
            "7": ("Паспорт", [_day("2026-10-14", 5)]),
            "8": ("Облік", []),
        }))
        self._subscribe(USER_ALL, "all")
        self._subscribe(USER_PASSPORT, "7")
        self._subscribe(USER_OTHER, "8")

        result = monitor.handle_browser_result(self.bot, _payload({
            "7": ("Паспорт", [_day("2026-10-14", 5), _day("2026-10-21", 12, "10:40")]),
            "8": ("Облік", []),
        }))

        self.assertEqual(result["new_days"], 1)
        self.assertCountEqual(self._sent_to(), [USER_ALL, USER_PASSPORT])
        text = self.bot.send_message.call_args_list[0].args[1]
        self.assertIn("21.10.2026", text)
        self.assertIn("10:40", text)
        self.assertNotIn("14.10.2026", text)

    def test_more_free_times_on_a_known_date_notify_but_flicker_does_not(self):
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 5)])}))
        self._subscribe(USER_ALL, "all")

        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 4)])}))
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 5)])}))
        self.bot.send_message.assert_not_called()

        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 7)])}))
        self.assertEqual(self._sent_to(), [USER_ALL])

    def test_a_date_that_was_taken_and_freed_again_is_news(self):
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 1)])}))
        self._subscribe(USER_ALL, "all")

        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [])}))
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 1)])}))

        self.assertEqual(self._sent_to(), [USER_ALL])

    def test_auth_problem_alerts_admin_once_then_reports_recovery(self):
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [])}))

        broken = {"source": "econsul_berlin", "status": "auth_required", "reason": "токена нет"}
        monitor.handle_browser_result(self.bot, broken)
        monitor.handle_browser_result(self.bot, broken)
        self.assertEqual(self._sent_to(), [ADMIN])
        self.assertIn("потрібен вхід", self.bot.send_message.call_args.args[1])

        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [])}))
        self.assertEqual(self._sent_to(), [ADMIN])   # «знову працює» админу больше не шлём


    def test_a_new_breakage_is_reported_even_within_the_cooldown(self):
        ok = _payload({"7": ("Паспорт", [])})
        broken = {"source": "econsul_berlin", "status": "auth_required", "reason": "401"}
        monitor.handle_browser_result(self.bot, ok)
        monitor.handle_browser_result(self.bot, broken)
        monitor.handle_browser_result(self.bot, ok)
        monitor.handle_browser_result(self.bot, broken)

        # тревога, а «снова работает» в сводку не пишем (02.12.2026), и снова тревога - без молчания из-за кулдауна
        self.assertEqual(self._sent_to(), [ADMIN, ADMIN])
        self.assertIn("потрібен вхід", self.bot.send_message.call_args.args[1])

    def test_unsubscribing_one_service_keeps_the_rest(self):
        monitor.handle_browser_result(self.bot, _payload({
            "7": ("Паспорт", []),
            "8": ("Облік", []),
            "9": ("Довіреність", []),
        }))
        self._subscribe(USER_PASSPORT, "7")
        self._subscribe(USER_PASSPORT, "8")

        session = DBSession()
        try:
            monitor._unsubscribe(session, SimpleNamespace(id=USER_PASSPORT, username="", full_name=""), "8")
            session.commit()
            codes = monitor._active_codes(monitor._user_subscriptions(session, USER_PASSPORT))
        finally:
            session.close()
        self.assertEqual(codes, {"7"})

        text, keyboard = monitor.render_manage(USER_PASSPORT, "uk")
        callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]
        self.assertEqual(callbacks, ["econsul:u:7", "econsul:menu"])
        self.assertIn("❌", keyboard.inline_keyboard[0][0].text)

    def test_subscribing_to_all_replaces_single_services(self):
        self._subscribe(USER_ALL, "7")
        self._subscribe(USER_ALL, "all")

        session = DBSession()
        try:
            codes = monitor._active_codes(monitor._user_subscriptions(session, USER_ALL))
        finally:
            session.close()
        self.assertEqual(codes, {"*"})

    def test_typical_lifetime_ignores_dates_that_simply_arrived(self):
        now = datetime(2026, 10, 1, 12, 0)
        session = DBSession()
        try:
            for hours in (1, 2, 3):
                session.add(EconsulDay(
                    service_code="7", date="2026-10-20", count=0,
                    first_seen_at=now - timedelta(hours=hours + 1), gone_at=now - timedelta(hours=1),
                ))
            # Дата настала - її не розбирали, просто перевірка вже рахує від завтра.
            session.add(EconsulDay(
                service_code="7", date="2026-10-01", count=0,
                first_seen_at=now - timedelta(days=5), gone_at=now - timedelta(hours=1),
            ))
            session.commit()

            lifetime = monitor.typical_lifetime(session, now=now)
        finally:
            session.close()

        self.assertEqual(lifetime, timedelta(hours=2))

    def test_menu_is_admin_only_until_made_public(self):
        with mock.patch.object(monitor, "PUBLIC", False), \
                mock.patch.dict(os.environ, {"ECONSUL_ALLOWED_USER_IDS": str(USER_PASSPORT)}):
            self.assertTrue(monitor.is_allowed(ADMIN))
            self.assertTrue(monitor.is_allowed(USER_PASSPORT))
            self.assertFalse(monitor.is_allowed(USER_OTHER))
        with mock.patch.object(monitor, "PUBLIC", True):
            self.assertTrue(monitor.is_allowed(USER_OTHER))
            self.assertFalse(monitor.is_allowed(None))

    def test_main_menu_lists_only_own_subscriptions(self):
        monitor.handle_browser_result(self.bot, _payload({
            "7": ("Паспорт", [_day("2026-10-21", 3, "11:20"), _day("2026-10-14", 5)]),
            "8": ("Облік", []),
        }))
        self._subscribe(USER_PASSPORT, "7")

        text, keyboard = monitor.render_menu(USER_PASSPORT, "uk")

        self.assertIn("<b>Паспорт</b> — найближчий вільний 14.10.2026 09:00", text)
        self.assertNotIn("Облік", text)
        self.assertNotIn("Вхід e-Consul", text)
        callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]
        self.assertEqual(callbacks[:3], ["econsul:add", "econsul:manage", "econsul:free"])

    def test_menu_without_subscriptions_invites_to_subscribe(self):
        text, keyboard = monitor.render_menu(USER_OTHER, "uk")

        self.assertIn("ще немає підписок", text)
        callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]
        self.assertNotIn("econsul:manage", callbacks)

    def test_picker_hides_taken_services_and_shows_subscribe_only_after_a_pick(self):
        monitor.handle_browser_result(self.bot, _payload({
            "7": ("Паспорт", []),
            "8": ("Облік", []),
            "9": ("Довіреність", []),
        }))
        self._subscribe(USER_PASSPORT, "7")

        _text, keyboard = monitor.render_picker(USER_PASSPORT, "uk", set())
        callbacks = [row[0].callback_data for row in keyboard.inline_keyboard]
        self.assertEqual(callbacks, ["econsul:add_all", "econsul:p:9", "econsul:p:8", "econsul:menu"])

        _text, keyboard = monitor.render_picker(USER_PASSPORT, "uk", {"8"})
        labels = [row[0].text for row in keyboard.inline_keyboard]
        self.assertIn("✅ Облік", labels)
        self.assertIn("✅ Підписатися (1)", labels)

    def test_login_starts_with_a_request_button_and_the_link_comes_on_demand(self):
        self.bot.send_message.return_value = SimpleNamespace(message_id=9)
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_needed",
                                                 "login_id": "c3", "wait_minutes": 40})

        [sent] = self.bot.send_message.call_args_list
        self.assertIn("Потрібен вхід", sent.args[1])
        button = sent.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "econsul:login:c3")

        with mock.patch.object(monitor.requests, "post") as post:
            post.return_value = SimpleNamespace(ok=True)
            self.assertTrue(monitor.request_login_link("c3"))
        self.assertTrue(post.call_args.args[0].endswith("/api/econsul/login-request"))
        self.assertEqual(post.call_args.kwargs["json"], {"login_id": "c3"})

        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_link",
                                                 "login_id": "c3", "link": "https://mbnk.app/nbi"})
        # готове посилання - нове повідомлення (зі сповіщенням), а не правка старого
        self.bot.edit_message_text.assert_not_called()
        rows = self.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(rows[0][0].url, "https://mbnk.app/nbi")
        self.assertEqual(rows[1][0].callback_data, "econsul:login:c3")

    def test_login_reminder_replaces_the_old_message_with_a_fresh_one(self):
        self.bot.send_message.side_effect = [SimpleNamespace(message_id=11), SimpleNamespace(message_id=12),
                                             SimpleNamespace(message_id=13)]
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_needed",
                                                 "login_id": "r1"})
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_reminder",
                                                 "login_id": "r1", "since": "2026-10-05T14:01:21Z"})

        self.bot.delete_message.assert_called_once_with(ADMIN, 11)
        reminder = self.bot.send_message.call_args_list[1]
        self.assertIn("Нагадування", reminder.args[1])
        self.assertIn("05.10.2026 16:01", reminder.args[1])
        self.assertEqual(reminder.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "econsul:login:r1")
        self.bot.edit_message_text.assert_not_called()

        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_link",
                                                 "login_id": "r1", "link": "https://mbnk.app/x"})
        self.bot.delete_message.assert_called_with(ADMIN, 12)
        self.assertEqual(self.bot.send_message.call_count, 3)
        self.bot.edit_message_text.assert_not_called()

    def test_login_reminder_strips_buttons_when_the_old_message_cannot_be_deleted(self):
        self.bot.send_message.side_effect = [SimpleNamespace(message_id=21), SimpleNamespace(message_id=22)]
        self.bot.delete_message.side_effect = Exception("Message can't be deleted for everyone")
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_needed",
                                                 "login_id": "r2"})
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_reminder",
                                                 "login_id": "r2"})

        self.bot.edit_message_reply_markup.assert_called_once_with(ADMIN, 21, reply_markup=None)
        self.assertEqual(self.bot.send_message.call_count, 2)

    def test_each_login_link_is_a_new_message_and_the_last_one_gets_closed(self):
        self.bot.send_message.side_effect = [SimpleNamespace(message_id=77), SimpleNamespace(message_id=78)]
        link = {"source": "econsul_berlin", "status": "login_link", "login_id": "a1",
                "link": "https://mbnk.app/nbi123", "wait_minutes": 30}

        monitor.handle_browser_result(self.bot, link)
        monitor.handle_browser_result(self.bot, dict(link, link="https://mbnk.app/nbi456"))
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_done", "login_id": "a1"})

        first, second = self.bot.send_message.call_args_list
        self.assertEqual(first.args[0], ADMIN)
        self.assertEqual(first.kwargs["reply_markup"].inline_keyboard[0][0].url, "https://mbnk.app/nbi123")
        self.assertEqual(second.kwargs["reply_markup"].inline_keyboard[0][0].url, "https://mbnk.app/nbi456")
        self.bot.delete_message.assert_called_once_with(ADMIN, 77)
        [closed] = self.bot.edit_message_text.call_args_list
        self.assertIn("підтверджено", closed.args[0])
        self.assertEqual(closed.kwargs["message_id"], 78)

    def test_login_messages_do_not_touch_the_check_status(self):
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [])}))
        self.bot.send_message.return_value = SimpleNamespace(message_id=5)
        monitor.handle_browser_result(self.bot, {"source": "econsul_berlin", "status": "login_link",
                                                 "login_id": "b", "link": "monobank://x"})

        session = DBSession()
        try:
            state = session.query(EconsulState).first()
            self.assertEqual(state.last_status, "ok")
        finally:
            session.close()
        # не-http посилання Telegram не прийме кнопкою - воно йде текстом
        self.assertIn("monobank://x", self.bot.send_message.call_args.args[1])

    def test_every_successful_check_is_kept_for_statistics(self):
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [_day("2026-10-14", 5)])}))
        monitor.handle_browser_result(self.bot, _payload({"7": ("Паспорт", [])}))

        session = DBSession()
        try:
            rows = session.query(EconsulSnapshot).order_by(EconsulSnapshot.id).all()
            data = [json.loads(row.services) for row in rows]
        finally:
            session.close()
        self.assertEqual(data[-2:], [[{"code": "7", "days": [["2026-10-14", 5, "09:00"]]}],
                                     [{"code": "7", "days": []}]])

if __name__ == "__main__":
    unittest.main()
