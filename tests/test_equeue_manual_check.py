"""Кнопка «Я пройшов перевірку» в сповіщенні про Cloudflare.

Бот не бачить, коли адмін пройшов капчу, тож після натискання розширення
робить позачергову перевірку, а бот показує, що саме воно побачило: Cloudflare
досі не пускає чи сторінка відкрилась, але прочитана неправильно.
"""

import unittest

import digest_capture
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
from database import Base

ADMIN = 312029534


class EqueueManualCheckTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        Session = sessionmaker(bind=self.engine)
        import user_handlers.equeue_monitor as monitor

        self.monitor = monitor
        self.patches = [
            mock.patch.object(database, 'DBSession', Session),
            mock.patch.object(monitor, 'DBSession', Session),
            mock.patch.object(monitor, 'ADMIN_ID', ADMIN),
            mock.patch.object(monitor.i18n, 'get_lang', lambda _user_id: 'uk'),
            mock.patch.dict(monitor._pending_manual_checks, clear=True),
            mock.patch.object(monitor, "_last_autoclick_notice_at", None),
        ]
        for patch in self.patches:
            patch.start()
        self.bot = mock.Mock()
        digest_capture.route(self, self.bot)
        import os, tempfile
        self._cf_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._cf_dir.cleanup)
        env = mock.patch.dict(os.environ, {'EQUEUE_CF_ALERT_PATH': os.path.join(self._cf_dir.name, 'cf.json')})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        for patch in self.patches:
            patch.stop()

    def _payload(self, status, **extra):
        payload = {
            'source': 'dp_document_berlin',
            'status': status,
            'reason': 'причина',
            'title': 'Заголовок',
            'text_sample': 'Наразі всі місця зайняті <b>',
        }
        payload.update(extra)
        return payload

    def test_blocked_alert_has_done_button(self):
        self.monitor.handle_browser_result(self.bot, self._payload('blocked'))
        _args, kwargs = self.bot.send_message.call_args
        button = kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, 'equeue:cf_done')

    def test_button_sends_request_to_receiver(self):
        query = mock.Mock()
        query.message.chat_id = ADMIN
        context = mock.Mock()
        with mock.patch.object(self.monitor.requests, 'post') as post:
            post.return_value.ok = True
            self.monitor._request_manual_check(query, context, 'uk')
        url = post.call_args[0][0]
        self.assertTrue(url.endswith('/api/dp-document/check-request'))
        request_id = post.call_args[1]['json']['request_id']
        self.assertEqual(self.monitor._pending_manual_checks[request_id], ADMIN)
        context.job_queue.run_once.assert_called_once()

    def test_receiver_down_keeps_nothing_pending(self):
        query = mock.Mock()
        with mock.patch.object(self.monitor.requests, 'post', side_effect=self.monitor.requests.ConnectionError()):
            self.monitor._request_manual_check(query, mock.Mock(), 'uk')
        self.assertEqual(self.monitor._pending_manual_checks, {})
        self.assertTrue(query.answer.call_args[1].get('show_alert'))

    def test_answer_reports_what_extension_saw_instead_of_alert(self):
        self.monitor._pending_manual_checks['abc'] = ADMIN
        self.monitor.handle_browser_result(self.bot, self._payload('blocked', request_id='abc'))
        self.assertEqual(self.bot.send_message.call_count, 1)
        args, kwargs = self.bot.send_message.call_args
        self.assertEqual(args[0], ADMIN)
        self.assertIn('Позачергова перевірка', args[1])
        self.assertIn('&lt;b&gt;', args[1])
        self.assertIsNotNone(kwargs['reply_markup'])
        self.assertEqual(self.monitor._pending_manual_checks, {})

    def test_successful_answer_has_no_button(self):
        self.monitor._pending_manual_checks['abc'] = ADMIN
        self.monitor.handle_browser_result(self.bot, self._payload('none', request_id='abc'))
        report = [c for c in self.bot.send_message.call_args_list if 'Позачергова' in c[0][1]]
        self.assertEqual(len(report), 1)
        self.assertIsNone(report[0][1]['reply_markup'])
        # Зрозумілий результат - без простирадла тексту сторінки.
        self.assertNotIn('<pre>', report[0][0][1])

    def test_false_sightings_before_the_fix_stay_hidden(self):
        from datetime import datetime
        from database import EqueueAvailableSighting

        session = database.DBSession()
        session.add(EqueueAvailableSighting(service='dp_document_berlin', found_at=datetime(2026, 10, 8, 15, 0)))
        session.add(EqueueAvailableSighting(service='dp_document_berlin', found_at=datetime(2026, 10, 11, 6, 48)))
        session.commit()
        session.close()
        self.assertEqual(self.monitor.recent_sightings(), [datetime(2026, 10, 11, 6, 48)])

    def test_users_never_see_cloudflare_in_status(self):
        for status in ('blocked', 'unknown'):
            self.monitor.handle_browser_result(self.bot, self._payload(status))
            text = self.monitor._latest_status_text(111, 'uk')
            self.assertIn('не вдалося перевірити', text)
            self.assertNotIn('Cloudflare', text)
            self.assertNotIn(status, text)

    def test_subscribers_get_short_message_without_technical_reason(self):
        sent = self.monitor._notify_available(
            self.bot, [(111, None, None)],
            {'reason': 'після вибору послуги сайт за 25 с не написав, що всі місця зайняті'},
        )
        self.assertEqual(sent, 1)
        text = self.bot.send_message.call_args[0][1]
        self.assertIn('Є вільні місця', text)
        self.assertNotIn('25 с', text)
        self.assertNotIn('Причина', text)

    def test_unselected_service_warns_admin_instead_of_counting_as_slots(self):
        # Без вибору послуги сайт не пише «всі місця зайняті», тож така
        # перевірка - поломка збирача, а не новина для підписників.
        result = self.monitor.handle_browser_result(
            self.bot, self._payload('unknown', reason='на сторінці немає поля «Послуга»'),
        )
        self.assertNotIn('notified', result)
        self.assertEqual(self.monitor.recent_sightings(), [])
        args, _kwargs = self.bot.send_message.call_args
        self.assertEqual(args[0], ADMIN)
        self.assertIn('Послуга', args[1])

    def test_timeout_only_when_no_answer(self):
        context = mock.Mock()
        context.job.context = 'abc'
        self.monitor._manual_check_timeout(context)
        context.bot.send_message.assert_not_called()
        self.monitor._pending_manual_checks['abc'] = ADMIN
        self.monitor._manual_check_timeout(context)
        context.bot.send_message.assert_called_once()

    def test_blocked_alert_says_auto_click_did_not_help(self):
        click = {"seen": True, "clicks": 3, "cleared": False, "error": None}
        self.monitor.handle_browser_result(self.bot, self._payload("blocked", cloudflare_click=click))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("натискало галочку (3×)", text)
        self.assertNotIn("само капчу не пройде", text)

    def test_auto_click_success_is_reported_once_per_cooldown(self):
        click = {"seen": True, "clicks": 1, "cleared": True, "error": None}
        for _ in range(2):
            self.monitor.handle_browser_result(self.bot, self._payload("none", cloudflare_click=click))
        notices = [c for c in self.bot.send_message.call_args_list if "автоматично" in c[0][1]]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][0][0], ADMIN)

    def test_no_auto_click_notice_without_cloudflare(self):
        self.monitor.handle_browser_result(self.bot, self._payload("none"))
        texts = [c[0][1] for c in self.bot.send_message.call_args_list]
        self.assertFalse(any("автоматично" in text for text in texts))

    def test_manual_report_shows_auto_click_result(self):
        self.monitor._pending_manual_checks["abc"] = ADMIN
        click = {"seen": True, "clicks": 0, "cleared": False, "error": "Another debugger is already attached"}
        self.monitor.handle_browser_result(self.bot, self._payload("blocked", request_id="abc", cloudflare_click=click))
        text = self.bot.send_message.call_args[0][1]
        self.assertIn("Автонатискання галочки не вдалося", text)


if __name__ == '__main__':
    unittest.main()
