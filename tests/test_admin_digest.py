"""Копилка ошибок админа: события копятся, сводка сворачивает одинаковые, тихий день без сообщения."""

import os
import tempfile
import unittest
from unittest import mock

from user_jobs import admin_digest


class AdminDigestTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patcher = mock.patch.dict(os.environ, {"ADMIN_DIGEST_PATH": os.path.join(self.dir.name, "q.jsonl")})
        patcher.start()
        self.addCleanup(patcher.stop)
        still = mock.patch.object(admin_digest, "_still_failing", side_effect=self._still)
        still.start()
        self.addCleanup(still.stop)
        self.failing = {}

    def _still(self, source):
        return self.failing.get(source)

    def test_empty_queue_gives_no_block(self):
        self.assertEqual(admin_digest.build(), ("", 0.0))

    def test_same_source_is_folded_with_count_and_first_last(self):
        for ts in (1000.0, 2000.0, 3000.0):
            with mock.patch.object(admin_digest, "_now", return_value=ts):
                admin_digest.queue("immoscout:fetch", "⚠️ <b>ImmoScout24: сбой</b>\n\nПричина: 504")
        text, upto = admin_digest.build()
        self.assertEqual(upto, 3000.0)
        self.assertIn("×3", text)
        self.assertIn("первая", text)
        self.assertIn("последняя", text)
        self.assertEqual(text.count("ImmoScout24: сбой"), 1)

    def test_not_yet_passed_come_first(self):
        with mock.patch.object(admin_digest, "_now", return_value=1000.0):
            admin_digest.queue("a:fetch", "⚠️ Старое, уже прошло")
        with mock.patch.object(admin_digest, "_now", return_value=2000.0):
            admin_digest.queue("b:fetch", "⚠️ Ещё сломано")
        self.failing = {"a:fetch": False, "b:fetch": True}
        text, _ = admin_digest.build()
        self.assertLess(text.index("Ещё не прошли"), text.index("Уже прошли"))
        self.assertLess(text.index("Ещё сломано"), text.index("Старое"))

    def test_ack_removes_sent_and_keeps_newer(self):
        with mock.patch.object(admin_digest, "_now", return_value=1000.0):
            admin_digest.queue("a", "x")
        with mock.patch.object(admin_digest, "_now", return_value=5000.0):
            admin_digest.queue("b", "y")
        with mock.patch.object(admin_digest, "_now", return_value=5001.0):
            admin_digest.ack(1000.0)
        self.assertEqual([e["source"] for e in admin_digest.pending()], ["b"])

    def test_old_unsent_events_are_dropped_on_ack(self):
        with mock.patch.object(admin_digest, "_now", return_value=1000.0):
            admin_digest.queue("old", "x")
        admin_digest.ack(0.0)   # сейчас >> 1000 + 3 суток
        self.assertEqual(admin_digest.pending(), [])

    def test_garbage_lines_are_skipped(self):
        path = os.environ["ADMIN_DIGEST_PATH"]
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("not json\n{\"x\": 1}\n")
        self.assertEqual(admin_digest.pending(), [])

    def test_block_fits_telegram_limit(self):
        for i in range(300):
            admin_digest.queue(f"s{i}:fetch", f"⚠️ Источник {i}\nПричина: " + "я" * 150)
        text, _ = admin_digest.build()
        self.assertLessEqual(len(text), admin_digest.MAX_BLOCK_CHARS + 40)

    def test_keep_body_is_shown(self):
        admin_digest.queue("send_audit", "🩺 <b>Самопроверка</b>\nКвартира N", kind="warn", keep_body=True)
        text, _ = admin_digest.build()
        self.assertIn("Квартира N", text)


@mock.patch.dict("os.environ", {"QUIET_RULES": "0"})   # 23.12.2026: тут перевіряється стара поведінка; правила тиші — test_evening_quiet.py
class DailyJobTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patcher = mock.patch.dict(os.environ, {"ADMIN_DIGEST_PATH": os.path.join(self.dir.name, "q.jsonl")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, summary):
        from types import SimpleNamespace
        from user_handlers import housing_monitor

        bot = mock.Mock()
        with mock.patch.object(housing_monitor, "ADMIN_ID", 312029534), \
             mock.patch.object(housing_monitor, "filter_summary_text", return_value=summary), \
             mock.patch("user_handlers.ad_shadow.summary_text", return_value=""), \
             mock.patch.object(admin_digest, "_still_failing", return_value=True):
            housing_monitor.daily_filter_summary_job(SimpleNamespace(bot=bot))
        return bot

    def test_quiet_day_sends_nothing(self):
        self.assertEqual(self._run("").send_message.call_count, 0)

    def test_errors_ride_with_the_evening_summary_in_one_message_and_are_cleared(self):
        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        bot = self._run("📊 сводка фильтров")
        self.assertEqual(bot.send_message.call_count, 1)
        text = bot.send_message.call_args.kwargs["text"]
        self.assertIn("сводка фильтров", text)
        self.assertIn("Сбой А", text)
        self.assertEqual(admin_digest.pending(), [])

    def test_errors_alone_are_sent_on_a_day_without_filter_news(self):
        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        bot = self._run("")
        self.assertEqual(bot.send_message.call_count, 1)

    def test_failed_send_keeps_the_events_for_tomorrow(self):
        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        from types import SimpleNamespace
        from user_handlers import housing_monitor

        bot = mock.Mock()
        bot.send_message.side_effect = RuntimeError("telegram down")
        with mock.patch("user_jobs.admin_digest.time.sleep") as slept, \
             mock.patch.object(housing_monitor, "ADMIN_ID", 312029534), \
             mock.patch.object(housing_monitor, "filter_summary_text", return_value=""), \
             mock.patch("user_handlers.ad_shadow.summary_text", return_value=""):
            housing_monitor.daily_filter_summary_job(SimpleNamespace(bot=bot))
        self.assertEqual(len(admin_digest.pending()), 1)
        self.assertEqual([c.args[0] for c in slept.call_args_list], [5, 20, 60])
        self.assertEqual(bot.send_message.call_count, 4)
        self.assertEqual(admin_digest.last_ok_until(), 0.0)

    def _job(self, bot, summary="", utcnow=None):
        from types import SimpleNamespace
        from user_handlers import housing_monitor

        with mock.patch("user_jobs.admin_digest.time.sleep"), \
             mock.patch.object(housing_monitor, "ADMIN_ID", 312029534), \
             mock.patch.object(housing_monitor, "filter_summary_text", return_value=summary) as fst, \
             mock.patch("user_handlers.ad_shadow.summary_text", return_value=""), \
             mock.patch.object(admin_digest, "_still_failing", return_value=True):
            housing_monitor.daily_filter_summary_job(SimpleNamespace(bot=bot))
        return fst

    def test_network_error_is_retried_and_events_cleared_only_after_delivery(self):
        from telegram.error import NetworkError

        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        bot = mock.Mock()
        bot.send_message.side_effect = [NetworkError("Connection reset by peer"), None]
        self._job(bot, "📊 сводка")
        self.assertEqual(bot.send_message.call_count, 2)
        self.assertEqual(admin_digest.pending(), [])
        self.assertGreater(admin_digest.last_ok_until(), 0)

    def test_bad_markup_goes_plain_at_once_without_pause(self):
        from telegram.error import BadRequest

        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        bot = mock.Mock()
        bot.send_message.side_effect = [BadRequest("Can't parse entities: unclosed start tag"), None]
        with mock.patch("user_jobs.admin_digest.time.sleep") as slept:
            ok, _ = admin_digest.send_with_retry(bot, 1, "<b>Сбой <i>А</b>")
        self.assertTrue(ok)
        slept.assert_not_called()
        self.assertIsNone(bot.send_message.call_args.kwargs["parse_mode"])
        self.assertNotIn("<", bot.send_message.call_args.kwargs["text"])

    def test_delivered_mark_prevents_duplicates_even_if_cleanup_fails(self):
        with mock.patch.object(admin_digest, "_now", return_value=1000.0):
            admin_digest.queue("a", "x")
        admin_digest.mark_delivered(1000.0)
        self.assertEqual(admin_digest.pending(), [])

    def test_missed_evening_extends_the_window_and_is_labelled(self):
        from datetime import datetime, timedelta, timezone

        admin_digest.queue("a:fetch", "⚠️ <b>Сбой А</b>\nПричина: x")
        two_days_ago = (datetime.utcnow() - timedelta(days=2)).replace(tzinfo=timezone.utc).timestamp()
        admin_digest.set_last_ok(two_days_ago)
        bot = mock.Mock()
        fst = self._job(bot, "📊 сводка")
        since = fst.call_args.args[1]
        self.assertGreater(datetime.utcnow() - since, timedelta(days=1, hours=23))
        self.assertIn("за два дня", bot.send_message.call_args.kwargs["text"])


class SafeCutTests(unittest.TestCase):
    def test_cut_never_leaves_open_tag(self):
        text = "<b>заголовок</b>\n" + "<a href=\"https://example.com/x\">ссылка</a> " * 50
        for limit in range(20, 200, 7):
            out = admin_digest.safe_html_cut(text, limit)
            self.assertEqual(out.count("<a "), out.count("</a>"))
            self.assertEqual(out.count("<"), out.count(">"))


class NoInstantAdminAlertsTests(unittest.TestCase):
    def test_monitors_do_not_message_the_admin_directly(self):
        import glob
        import re

        bad = []
        for path in glob.glob("user_jobs/*_monitor.py"):
            if path.endswith("coop_watchdog.py"):
                continue
            with open(path, encoding="utf-8") as fh:
                if re.search(r"send_message\(\s*(chat_id=)?ADMIN_ID", fh.read()):
                    bad.append(path)
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
