"""tools/news_20261230_fix.py: только неверно предупреждённым платным, один раз. Своя база, Telegram подставной."""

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

from telegram.error import BadRequest, Unauthorized

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("news_fix", os.path.join(_ROOT, "tools", "news_20261230_fix.py"))
fix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fix)
base = fix.base

NOW = datetime(2026, 12, 30, 12, 0)


class FixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = sqlite3.connect(os.path.join(self.tmp.name, "bot.db"))
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE housing_access_user (user_id INTEGER, active INTEGER, expires_at TEXT);
            CREATE TABLE housing_leave_event (id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, created_at TEXT);
            CREATE TABLE user_settings (user_id INTEGER, language TEXT);
        """)
        open(os.path.join(self.tmp.name, base.FIRST_LOG), "w").close()
        env = {"HOUSING_TIERS": "1", "NEWS_EXCLUDE": "99", "HOUSING_FREE_END": "", "HOUSING_TIER_DISCOUNTS": "",
               "HOUSING_TIER_PRICE_BOT": "", "HOUSING_TIER_PRICE_PLUS": "", "HOUSING_TIER_PRICE_MAX": ""}
        self.sent, self.errors = [], {}
        bot = SimpleNamespace(send_message=self._send, delete_message=lambda **kw: None)
        for patch in (mock.patch.object(base, "CONFIG_DIR", self.tmp.name), mock.patch.dict(os.environ, env),
                      mock.patch.object(base, "SEND_PAUSE_SECONDS", 0), mock.patch.object(base, "make_bot", lambda: bot),
                      mock.patch.object(base, "utc_now", lambda: NOW)):
            patch.start()
            self.addCleanup(patch.stop)

    def _send(self, chat_id, text, **_kwargs):
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    def person(self, uid, expires, warned="2026-12-30 09:00:05.000000", active=1, lang="uk"):
        self.db.execute("INSERT INTO housing_access_user VALUES (?, ?, ?)", (uid, active, expires))
        self.db.execute("INSERT INTO user_settings VALUES (?, ?)", (uid, lang))
        if warned:
            self.db.execute("INSERT INTO housing_leave_event (user_id, kind, created_at) VALUES (?, 'access_expiring', ?)",
                            (uid, warned))
        self.db.commit()

    def run_main(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = fix.main(list(argv))
        return code, out.getvalue()

    def test_only_wrongly_warned_and_still_running(self):
        self.person(1, "2027-01-01 04:48:31.012594", warned="2026-12-29 09:00:05.000000", lang="ru")
        self.person(2, "2027-01-02 06:38:15.937776")
        self.person(3, "2027-02-02 06:38:15.937776")                                     # продлил после предупреждения
        self.person(4, "2026-12-31 12:00:00.000000")                                     # кончается ещё при бесплатной
        self.person(5, "2027-01-02 06:38:15.937776", active=0)
        self.person(6, "2027-01-02 06:38:15.937776", warned=None)
        self.person(7, "2027-01-03 06:38:15.937776", warned="2026-12-31 09:00:05.000000")   # уже верный текст
        self.assertEqual(fix.recipients(NOW), {1: ("ru", "01.01.2027"), 2: ("uk", "02.01.2027")})
        self.assertEqual(fix.recipients(datetime(2027, 1, 1, 12, 0)), {2: ("uk", "02.01.2027")})

    def test_dry_run_sends_nothing(self):
        self.person(1, "2027-01-02 06:38:15.937776")
        code, out = self.run_main()
        self.assertEqual((code, self.sent), (0, []))
        self.assertIn("адресатов: 1", out)

    def test_send_once_with_the_date_and_no_reminder_flag_in_the_way(self):
        self.person(1, "2027-01-02 06:38:15.937776", lang="ru")
        open(base.done_file("remind"), "w").close()                  # напоминание уже разослано, поправке не мешает
        self.assertEqual(self.run_main("--send")[0], 0)
        self.assertEqual(self.run_main("--send")[0], 3)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("после 02.01.2027 квартиры перестанут приходить", self.sent[0][1])
        self.assertNotIn("{", self.sent[0][1])

    def test_failed_ones_can_be_repeated_without_doubles(self):
        self.person(1, "2027-01-02 06:38:15.937776")
        self.person(2, "2027-01-02 06:38:15.937776")
        self.person(3, "2027-01-02 06:38:15.937776")
        self.errors = {2: BadRequest("x"), 3: Unauthorized("Forbidden: bot was blocked by the user")}
        self.assertEqual(self.run_main("--send")[0], 4)
        self.errors = {}
        self.assertEqual(self.run_main("--send")[0], 0)
        self.assertEqual([uid for uid, _text in self.sent], [1, 2])


if __name__ == "__main__":
    unittest.main()
