"""tools/news_20261230_wg.py: кому, что обещаем, без повторов, откат. Своя временная база, Telegram подставной."""

import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from telegram.error import TimedOut, Unauthorized

from user_handlers import housing_wg_rooms
from user_jobs import wggesucht_matching

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("news_wg", os.path.join(_ROOT, "tools", "news_20261230_wg.py"))
news = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(news)

NOON = datetime(2026, 12, 30, 11, 0)       # UTC
SCHEMA = """
CREATE TABLE housing_search (user_id INTEGER, criteria TEXT);
CREATE TABLE housing_send_log (user_id INTEGER, sent_at TEXT);
CREATE TABLE housing_access_user (user_id INTEGER, active INTEGER);
CREATE TABLE housing_guest (guest_id INTEGER, status TEXT);
CREATE TABLE housing_leave_event (id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, created_at TEXT);
CREATE TABLE user_settings (user_id INTEGER, language TEXT, news_subscribed INTEGER);
INSERT INTO housing_access_user VALUES (1, 1), (2, 1), (3, 0), (4, 1), (5, 1), (6, 1);
INSERT INTO housing_guest VALUES (7, 'active'), (8, 'revoked');
INSERT INTO user_settings VALUES (1, 'ru', 1), (2, 'de', 1), (3, 'ru', 1), (4, 'ru', 1), (5, 'ru', 0), (6, 'fr', 1), (98, 'ru', 1);
INSERT INTO housing_leave_event VALUES (1, 4, 'blocked', '2026-12-20 10:00:00');
"""


class FakeBot:
    def __init__(self, errors=None):
        self.errors, self.sent, self.deleted = errors or {}, {}, []

    def send_message(self, chat_id, **kwargs):
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent[chat_id] = kwargs
        return SimpleNamespace(message_id=1000 + chat_id)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class NewsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = sqlite3.connect(os.path.join(self.tmp.name, "bot.db"))
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO housing_search VALUES (1, ?)", (json.dumps({"property_types": []}),))
        self.db.execute("INSERT INTO housing_search VALUES (2, ?)", (json.dumps({"property_types": ["room"]}),))
        self.db.commit()
        self.switch("paid")
        env = {"HOUSING_TIERS": "1", "HOUSING_MAX_GUEST": "", "ADMIN_ID": "98", "HOUSING_WG_SOURCE": ""}
        for patch in (mock.patch.object(news.base, "CONFIG_DIR", self.tmp.name), mock.patch.dict(os.environ, env),
                      mock.patch.object(news.base, "SEND_PAUSE_SECONDS", 0),
                      mock.patch.object(news.base, "utc_now", return_value=NOON)):
            patch.start()
            self.addCleanup(patch.stop)

    def switch(self, value):
        with open(os.path.join(self.tmp.name, "bot_switches.json"), "w", encoding="utf-8") as handle:
            json.dump({"housing_wg_source": value}, handle)

    def run_main(self, *args, bot=None):
        self.bot, out = bot or FakeBot(), io.StringIO()
        with mock.patch.object(news.base, "make_bot", return_value=self.bot), redirect_stdout(out):
            code = news.main(list(args))
        return code, out.getvalue()

    def test_paid_guest_and_admin_without_blocked_and_muted(self):
        users, counts = news.recipients()
        self.assertEqual(users, {1: ("ru", False), 2: ("de", True), 6: ("uk", False), 7: ("uk", False), 98: ("ru", False)})
        self.assertEqual(counts, {"платных": 7, "недоступные": 1, "выключили новости": 1})
        self.assertIn(5, news.recipients(with_muted=True)[0])

    def test_offer_with_buttons_or_already_on_without(self):
        self.assertEqual(self.run_main("--send")[0], 0)
        offer, already = self.bot.sent[1], self.bot.sent[2]
        self.assertIn("нажмите кнопку", offer["text"])
        self.assertEqual([row[0].callback_data for row in offer["reply_markup"].inline_keyboard], list(news.CALLBACKS))
        self.assertIn("schon eingeschaltet", already["text"])
        self.assertIsNone(already["reply_markup"])

    def test_buttons_are_the_ones_the_bot_understands(self):
        self.assertEqual([data.split(":")[1] for data in news.CALLBACKS], [housing_wg_rooms.ON, housing_wg_rooms.DISMISS])
        self.assertEqual(news.CALLBACKS[0].split(":")[2], housing_wg_rooms.FROM_NEWS)
        for criteria in ({}, {"property_types": ["room"]}, {"wg_rooms": True}, {"property_types": ["room"], "wg_rooms": False}):
            self.assertEqual(news._rooms_on(json.dumps(criteria)), wggesucht_matching.rooms_on(criteria))

    def test_dry_run_sends_nothing(self):
        code, out = self.run_main()
        self.assertEqual((code, self.bot.sent), (0, {}))
        self.assertIn("адресатов: 5", out)

    def test_nobody_gets_it_twice_and_undo_deletes(self):
        self.run_main("--send", bot=FakeBot({1: TimedOut(), 6: Unauthorized("bot was blocked by the user")}))
        self.assertEqual(set(self.bot.sent), {2, 7, 98})
        self.assertEqual(self.run_main("--send")[0], 3)
        os.remove(news.done_file())
        self.run_main("--send")
        self.assertEqual(self.bot.sent, {})
        self.run_main("--undo")
        self.assertEqual({uid for uid, _message in self.bot.deleted}, {2, 7, 98})
        self.assertFalse(os.path.exists(news.done_file()))

    def test_nothing_is_promised_while_the_source_is_not_on_for_all(self):
        for value in (False, None, [1, 2]):
            self.switch(value)
            self.assertEqual(self.run_main("--send")[0], 3, value)
            self.assertEqual(self.bot.sent, {})
        self.switch([1, 2, 6, 7, 98])
        self.assertEqual(self.run_main("--send")[0], 0)

    def test_not_in_the_evening(self):
        self.assertTrue(news.why_not([1], datetime(2026, 12, 30, 19, 0)))
        self.assertEqual(news.why_not([1], NOON), [])


if __name__ == "__main__":
    unittest.main()
