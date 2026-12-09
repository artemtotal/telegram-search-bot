"""tools/news_20261210_paid.py: text, languages, recipients, dry run by default, no repeat."""

import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingSearch, UserSettings
from user_jobs import user_settings_store

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("news_paid", os.path.join(_ROOT, "tools", "news_20261210_paid.py"))
news = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(news)

RU_TEXT = (
    "С 1 января мониторинг жилья становится платным, бесплатной версии больше не будет.\n"
    "5 € в месяц: квартиры в боте сразу после появления.\n"
    "10 € в месяц: то же плюс сайт с фотографиями, несколько поисков и письмо арендодателю на немецком.\n"
    "15 € в месяц: то же плюс подписка на двоих, папка заявителя в PDF, перевод ответов арендодателя и проверка объявления на мошенничество.\n"
    "При оплате на 3, 6 или 12 месяцев скидка до 30 %.\n"
    "До 31 декабря всё работает как сейчас. Кто уже оплатил, пользуется до конца своего срока."
)


class TextTests(unittest.TestCase):
    def test_russian_text_is_verbatim(self):
        self.assertEqual(news.compose("ru"), RU_TEXT)

    def test_all_languages_complete_and_short(self):
        for lang in ("uk", "ru", "de"):
            text = news.compose(lang)
            self.assertEqual(len(text.split("\n")), 6)
            self.assertLess(len(text), news.TELEGRAM_LIMIT)
        for block in news.LINES:
            self.assertEqual(set(block), {"uk", "ru", "de"})

    def test_max_line_is_one_edit_and_discount_line_before_last(self):
        lines = news.compose("de").split("\n")
        self.assertEqual(lines[3], news.TIER_MAX_LINE["de"])
        self.assertEqual(lines[4], news.DISCOUNT_LINE["de"])
        self.assertEqual(lines[5], news.TAIL["de"])

    def test_unknown_language_falls_back_to_ukrainian(self):
        self.assertEqual(news.compose("en"), news.compose("uk"))


class MainTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        factory = sessionmaker(bind=self.engine)
        self._saved = [(m, m.DBSession) for m in (news, user_settings_store)]
        for module, _ in self._saved:
            module.DBSession = factory
        session = factory()
        for uid, lang, on, search in ((10, "uk", True, True), (11, "ru", True, True), (12, "de", True, True),
                                      (13, "ru", False, True), (14, "ru", True, False), (1, "uk", True, True)):
            session.add(UserSettings(user_id=uid, language=lang, news_subscribed=on, updated_at=datetime.utcnow()))
            if search:
                session.add(HousingSearch(user_id=uid, criteria="{}", members="[]", coops="[]",
                                          created_at=datetime.utcnow()))
        session.commit()
        session.close()
        self._tmp = tempfile.mkdtemp()
        self._patches = [mock.patch.object(news, "DONE_FILE", os.path.join(self._tmp, "n.done")),
                         mock.patch.object(news, "EXCLUDE", {1}),
                         mock.patch.object(news, "SEND_PAUSE_SECONDS", 0)]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        for module, session in self._saved:
            module.DBSession = session
        self.engine.dispose()

    def _run(self, argv):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, {"BOT_TOKEN": "x"}):
            code = news.main(argv)
        return code, out.getvalue()

    def test_recipients_skip_unsubscribed_unused_and_excluded(self):
        self.assertEqual(news.recipients(), [10, 11, 12])

    def test_dry_run_default_counts_languages_and_sends_nothing(self):
        with mock.patch("telegram.Bot") as bot:
            code, out = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("'recipients': 3", out)
        self.assertIn("'uk': 1", out)
        self.assertIn("'ru': 1", out)
        self.assertIn("'de': 1", out)
        self.assertIn("нічого не надіслано", out)
        bot.assert_not_called()
        self.assertFalse(os.path.exists(news.DONE_FILE))

    def test_send_sends_once_and_refuses_repeat(self):
        with mock.patch("telegram.Bot") as bot:
            code, _ = self._run(["--send"])
            self.assertEqual(code, 0)
            self.assertEqual(bot.return_value.send_message.call_count, 3)
            self.assertTrue(os.path.exists(news.DONE_FILE))
            code2, out = self._run(["--send"])
        self.assertEqual(code2, 3)
        self.assertEqual(bot.return_value.send_message.call_count, 3)
        self.assertIn("уже розсилали", out)


if __name__ == "__main__":
    unittest.main()
