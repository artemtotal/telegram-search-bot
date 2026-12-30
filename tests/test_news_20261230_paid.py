"""tools/news_20261230_paid.py: кому, когда можно, без повторов, откат. Своя временная база, Telegram подставной."""

import importlib.util
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from telegram.error import BadRequest, TimedOut, Unauthorized

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("news_remind", os.path.join(_ROOT, "tools", "news_20261230_paid.py"))
news = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(news)

NOON_30 = datetime(2026, 12, 30, 11, 0)       # UTC
MORNING_1 = datetime(2027, 1, 1, 8, 0)
SCHEMA = """
CREATE TABLE housing_search (user_id INTEGER);
CREATE TABLE housing_user_journey (user_id INTEGER);
CREATE TABLE housing_send_log (user_id INTEGER, sent_at TEXT);
CREATE TABLE housing_access_user (user_id INTEGER, active INTEGER, expires_at TEXT);
CREATE TABLE housing_guest (guest_id INTEGER, status TEXT);
CREATE TABLE housing_payment (user_id INTEGER, status TEXT);
CREATE TABLE housing_leave_event (id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, created_at TEXT);
CREATE TABLE user_settings (user_id INTEGER, language TEXT, news_subscribed INTEGER);
"""


class FakeBot:
    def __init__(self, errors=None):
        self.errors, self.sent, self.deleted = errors or {}, [], []

    def send_message(self, chat_id, **kwargs):
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent.append(chat_id)
        return SimpleNamespace(message_id=1000 + chat_id)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = sqlite3.connect(os.path.join(self.tmp.name, "bot.db"))
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        env = {"HOUSING_TIERS": "1", "NEWS_EXCLUDE": "99", "ADMIN_ID": "98"}
        for key in ("HOUSING_FREE_END", "HOUSING_TIER_PRICE_BOT", "HOUSING_TIER_PRICE_PLUS", "HOUSING_TIER_PRICE_MAX",
                    "HOUSING_TIER_DISCOUNTS"):
            env[key] = ""
        for patch in (mock.patch.object(news, "CONFIG_DIR", self.tmp.name), mock.patch.dict(os.environ, env),
                      mock.patch.object(news, "SEND_PAUSE_SECONDS", 0)):
            patch.start()
            self.addCleanup(patch.stop)
        self.write(news.FIRST_LOG, "")

    def write(self, name, text):
        with open(os.path.join(self.tmp.name, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def people(self, *ids, lang="uk", news_on=1):
        for uid in ids:
            self.db.execute("INSERT INTO housing_search VALUES (?)", (uid,))
            self.db.execute("INSERT INTO user_settings VALUES (?, ?, ?)", (uid, lang, news_on))
        self.db.commit()

    def sql(self, text, *args):
        self.db.execute(text, args)
        self.db.commit()

    def run_main(self, *argv, bot=None, now=NOON_30):
        out = io.StringIO()
        with mock.patch.object(news, "make_bot", return_value=bot or FakeBot()), \
                mock.patch.object(news, "utc_now", return_value=now), redirect_stdout(out):
            code = news.main(list(argv))
        return code, out.getvalue()


class RecipientTests(Base):
    def ids(self, kind="remind", now=NOON_30):
        return set(news.recipients(kind, now)[0])

    def test_paid_and_unsubscribed_are_left_out(self):
        self.people(1, 2, 3, 4, 5, 6, 98, 99)
        self.people(7, news_on=0)
        self.sql("INSERT INTO housing_access_user VALUES (2, 1, '2027-02-01 00:00:00.000000')")
        self.sql("INSERT INTO housing_guest VALUES (3, 'active')")
        self.sql("INSERT INTO housing_payment VALUES (4, 'sent')")
        self.sql("INSERT INTO housing_access_user VALUES (5, 0, '2026-12-29 00:00:00.000000')")   # кончилась вчера
        self.sql("INSERT INTO housing_access_user VALUES (6, 0, '2026-11-29 00:00:00.000000')")   # давно не платит
        self.assertEqual(self.ids(), {1, 6})

    def test_unreachable_are_left_out_until_they_return(self):
        self.people(1, 2, 3, 4, 5)
        self.write(news.FIRST_LOG, "".join("2026-12-10T08:07:0%d %d fail Unauthorized: x\n" % (u, u) for u in (1, 2, 3)))
        self.sql("INSERT INTO housing_send_log VALUES (2, '2026-12-10 09:00:00.000000')")          # потом дошла квартира
        self.sql("INSERT INTO housing_leave_event VALUES (1, 3, 'unblocked', '2026-12-11 00:00:00.000000')")
        self.sql("INSERT INTO housing_leave_event VALUES (2, 4, 'blocked', '2026-12-20 00:00:00.000000')")
        self.sql("INSERT INTO housing_leave_event VALUES (3, 5, 'blocked', '2026-12-20 00:00:00.000000')")
        self.sql("INSERT INTO housing_send_log VALUES (5, '2026-12-21 00:00:00.000000')")
        self.assertEqual(self.ids(), {2, 3, 5})

    def test_off_skips_those_the_reminder_did_not_reach(self):
        self.people(1, 2)
        self.run_main("remind", "--send", bot=FakeBot({1: Unauthorized("Forbidden: bot was blocked by the user")}))
        self.assertEqual(self.ids("off", MORNING_1), {2})


class SendTests(Base):
    def test_dry_run_sends_and_writes_nothing(self):
        self.people(1)
        before = sorted(os.listdir(self.tmp.name))
        bot = FakeBot()
        code, out = self.run_main("remind", bot=bot)
        self.assertEqual((code, bot.sent, sorted(os.listdir(self.tmp.name))), (0, [], before))
        self.assertIn("адресатов: 1", out)

    def test_second_send_refuses(self):
        self.people(1, 2)
        bot = FakeBot()
        self.assertEqual(self.run_main("remind", "--send", bot=bot)[0], 0)
        self.assertEqual(self.run_main("remind", "--send", bot=bot)[0], 3)
        self.assertEqual(bot.sent, [1, 2])

    def test_interrupted_send_continues_without_repeats(self):
        self.people(1, 2, 3, 4)
        self.write(os.path.basename(news.done_file("remind")) + ".log",
                   "2026-12-30T11:00:00 1 ok 5\n2026-12-30T11:00:01 2 try\n2026-12-30T11:00:02 3 retry RetryAfter\n")
        bot = FakeBot()
        self.run_main("remind", "--send", bot=bot)
        self.assertEqual(bot.sent, [3, 4])            # 2 могло дойти: второй раз не шлём

    def test_stops_when_everything_fails_and_can_go_on(self):
        self.people(*range(1, 9))
        code, _ = self.run_main("remind", "--send", bot=FakeBot({u: BadRequest("x") for u in range(1, 9)}))
        self.assertEqual(code, 4)
        self.assertFalse(os.path.exists(news.done_file("remind")))
        bot = FakeBot()
        self.assertEqual(self.run_main("remind", "--send", bot=bot)[0], 0)
        self.assertEqual(bot.sent, list(range(1, 9)))

    def test_timeout_is_not_repeated_and_key_does_not_reach_the_log(self):
        self.people(1, 2)
        self.run_main("remind", "--send", bot=FakeBot({1: TimedOut()}))
        self.assertEqual(news.read_log(news.done_file("remind") + ".log")[1][1], "unknown")
        from telegram.error import NetworkError
        self.assertEqual(news.error_label(NetworkError("url: /bot123:SECRET/sendMessage")), "NetworkError")

    def test_undo_deletes_messages_and_allows_a_new_send(self):
        self.people(1, 2)
        bot = FakeBot()
        self.run_main("remind", "--send", bot=bot)
        self.run_main("remind", "--undo", bot=bot)
        self.assertEqual(bot.deleted, [(1, 1001), (2, 1002)])
        self.run_main("remind", "--send", bot=bot)
        self.assertEqual(bot.sent, [1, 2, 1, 2])

    def test_lock_stops_a_parallel_run(self):
        self.people(1)
        open(news.done_file("remind") + ".lock", "w").close()
        self.assertEqual(self.run_main("remind", "--send")[0], 5)


class GuardTests(Base):
    def test_dates_and_hours(self):
        self.assertEqual(news.why_not("remind", NOON_30), [])
        self.assertEqual(news.why_not("off", MORNING_1), [])
        self.assertTrue(news.why_not("off", NOON_30))
        self.assertTrue(news.why_not("remind", MORNING_1))
        self.assertTrue(news.why_not("remind", datetime(2026, 12, 30, 19, 0)))      # 20:00 по Берлину
        self.assertTrue(news.why_not("off", datetime(2027, 1, 1, 6, 59)))           # 07:59 по Берлину

    def test_settings_must_match_the_text(self):
        for name, value in (("HOUSING_TIERS", "0"), ("HOUSING_FREE_END", "2027-02-01"),
                            ("HOUSING_TIER_PRICE_PLUS", "12"), ("HOUSING_TIER_DISCOUNTS", "1:0,3:10")):
            with mock.patch.dict(os.environ, {name: value}):
                self.assertTrue(news.why_not("remind", NOON_30), name)

    def test_text_numbers_match_the_tier_defaults(self):
        from user_jobs import housing_tiers

        self.assertEqual({k.upper(): str(v) for k, v in housing_tiers.DEFAULT_PRICES.items()}, news.PRICES)
        self.assertEqual(housing_tiers.DEFAULT_DISCOUNTS, "1:0,3:20,6:25,12:30")
        for kind in ("remind", "off"):
            for lang in news.LANGS:
                text = news.compose(kind, lang)
                for number in ("5 €", "10 €", "15 €", "30 %"):
                    self.assertIn(number, text)


if __name__ == "__main__":
    unittest.main()
