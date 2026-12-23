"""Автовідповіді довідника без власника (23.12.2026): правила мовчання, затримка, кнопка «Прибрати», зведення.

Нічого не надсилається в Telegram: бот — заглушка. Бази — тимчасові файли (kb.db і bot.db), бойові не чіпаються.
Запуск: python -m unittest tests.test_kb_auto
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import i18n  # noqa: E402
from user_handlers import kb_auto, kb_search, switches  # noqa: E402
from user_jobs import kb_common as kb  # noqa: E402

CHAT = -1001724565311
REAL_CONNECT = kb.connect

GOOD_BODY = (
    "2026:\n"
    "- **Praxis Mailahn**, Rudolf-Breitscheid-Straße 56 — хвалили 6 разів. →https://t.me/UkrainischesBrandenburg/272729\n"
    "- **Ärzte Grosse**, Kurfürstenstraße 19 — радили 2 рази. →https://t.me/UkrainischesBrandenburg/272233\n\n"
    "2024–2025:\n"
    "- Лікар, тел. +49 1577 1338417, говорить російською. →https://t.me/c/1724565311/226361\n"
    "- Dr. Grümmer, +49 331 9513190. →https://t.me/c/1724565311/157046\n"
    "- П'ятий пункт, зайвий. →https://t.me/c/1724565311/157047\n"
)


class FakeBot:
    username = "Potsdambot"

    def __init__(self):
        self.sent = []
        self.deleted = []
        self.admins = set()
        self.next_id = 9000
        self.fail_reply = False

    def send_message(self, chat_id, text, **kw):
        if self.fail_reply and chat_id == CHAT:
            raise Exception("Bad Request: message to be replied not found")
        self.next_id += 1
        self.sent.append((chat_id, text, kw))
        return SimpleNamespace(message_id=self.next_id)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator" if user_id in self.admins else "member")


def message(text, msg_id=500, user_id=7, minutes_ago=0, reply_to=None):
    return SimpleNamespace(
        chat_id=CHAT, message_id=msg_id, text=text, link=f"https://t.me/UkrainischesBrandenburg/{msg_id}",
        date=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        from_user=SimpleNamespace(id=user_id, is_bot=False), reply_to_message=reply_to,
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.kb_path = os.path.join(d, "kb.db")
        self.main_path = os.path.join(d, "bot.db")
        self.switch_path = os.path.join(d, "bot_switches.json")
        self.kill = os.path.join(d, "AUTO_OFF")
        self.shared_kill = os.path.join(d, "adbot", "AUTO_OFF")
        main = sqlite3.connect(self.main_path)
        main.execute("CREATE TABLE message (_id INTEGER PRIMARY KEY, id INTEGER, link TEXT, text TEXT, date TEXT, "
                     "from_id INTEGER, from_chat INTEGER, reply_to_msg_id INTEGER)")
        main.commit()
        main.close()
        store = REAL_CONNECT(self.kb_path)
        store.commit()
        store.close()
        kb_auto._columns_ready["done"] = False
        self.patches = [
            mock.patch.object(kb, "connect", lambda path=None: REAL_CONNECT(self.kb_path)),
            mock.patch.object(kb, "MAIN_DB_PATH", self.main_path),
            mock.patch.object(switches, "CONFIG_PATH", self.switch_path),
            mock.patch.object(kb_auto, "KILL_FILES", (self.kill, self.shared_kill)),
            mock.patch.object(kb_auto, "ADMIN_ID", 42),
            mock.patch.object(kb_auto, "ADBOT_DB", os.path.join(d, "none.db")),
            mock.patch.object(kb_search, "KB_SEARCH", "on"),
            # other test modules swap i18n tables; group texts must come from the real translation files
            mock.patch.object(i18n, "_TRANSLATIONS", i18n._load_translations()),
        ]
        for p in self.patches:
            p.start()
        switches._cache.update(path=None, mtime=None, data={})
        self.bot = FakeBot()
        self.context = SimpleNamespace(bot=self.bot)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        switches._cache.update(path=None, mtime=None, data={})
        self.tmp.cleanup()

    def switch(self, **data):
        data.setdefault("answers", {"night_from": 0, "night_to": 0})   # тести не залежать від години запуску
        with open(self.switch_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        switches._cache.update(path=None, mtime=None, data={})

    def rows(self):
        con = REAL_CONNECT(self.kb_path)
        try:
            return [dict(r) for r in con.execute("SELECT * FROM proactive ORDER BY id")]
        finally:
            con.close()

    def add_chat(self, msg_id, text, from_id, reply_to=None):
        con = sqlite3.connect(self.main_path)
        con.execute("INSERT INTO message (id, text, from_id, from_chat, reply_to_msg_id) VALUES (?,?,?,?,?)",
                    (msg_id, text, from_id, CHAT, reply_to))
        con.commit()
        con.close()


class RuleTests(unittest.TestCase):
    """Кожна група відмін власника — окреме правило з назвою."""

    def test_offers_are_not_questions(self):
        for text in (
            "Ищу модель с отросшей сединой для съёмки контента. Telegram: @july_9889",
            "Ищут специалистов для нового проекта в Потсдаме. https://potsdam.tumo.de/jobs/",
            "Безкоштовна консультація логопеда для дітей від 4 років. Запис — у приватні повідомлення.",
            "Чи є в когось бабуся, яка шукає квартиру? Треба ще дві компаньйонки. Кому цікаво, напишіть мені.",
            "Потрібна допомога зі шкільними предметами? Допоможемо розібрати складні теми!",
        ):
            self.assertIn(kb_auto.pre_reason(text), ("offer", "contact_no_q"), text)

    def test_ishchut_is_not_ishchu(self):
        self.assertFalse(kb_search.looks_like_question("Ищут специалистов для нового проекта в Потсдаме?"))
        self.assertTrue(kb_search.looks_like_question("Ищу стоматолога в Потсдаме, посоветуете?"))

    def test_more_question_forms(self):
        for text in ("Переводчика никто не знает в Потсдаме?", "Окулиста для собаки кто-то знает?",
                     "Адвоката по трудовому праву не знаете?"):
            self.assertTrue(kb_search.looks_like_question(text), text)

    def test_contact_without_question_mark(self):
        self.assertIn(kb_auto.pre_reason("Шукаю клієнтів на манікюр, пишіть @nails_pots"), ("offer", "contact_no_q"))
        self.assertEqual(kb_auto.pre_reason("Нужен электрик, звоните 01577 1338417"), "contact_no_q")

    def test_sensitive_topics(self):
        for text in ("Підкажіть, при реєстрації просять підтвердити, що я військово не зобовʼязана?",
                     "Шукаю роботу, маю GdB 70, підкажіть?", "Подскажите, как вызвать полицию, если соседи шумят?"):
            self.assertEqual(kb_auto.pre_reason(text), "sensitive", text)

    def test_rules_question(self):
        self.assertEqual(kb_auto.pre_reason("Підкажіть, у які дні можна публікувати оголошення з корисною інформацією?"),
                         "rules")
        self.assertEqual(kb_auto.pre_reason("Когда можно публиковать объявления о помощи?"), "rules")

    def test_real_questions_pass(self):
        for text in ("Добрый день, кто-то может посоветовать хорошего гастроэнтеролога?",
                     "Подскажите пожалуйста, где можно поменять доллары в евро по адекватному курсу?",
                     "Нужен торт на субботу, есть в группе кондитер?"):
            self.assertIsNone(kb_auto.pre_reason(text), text)

    def test_levels(self):
        self.assertEqual(kb_auto.topic_level("Подскажите опыт подачи Widerspruch через Jobcenter digital?"), "B")
        self.assertEqual(kb_auto.topic_level("Где поменять доллары в евро?"), "A")
        self.assertEqual(kb_auto.topic_level("Как вам погода сегодня, подскажите?"), "C")

    def test_post_rules(self):
        self.assertEqual(kb_auto.post_reason("У довіднику немає конкретної відповіді. SKIP", 1), "no_kb")
        self.assertEqual(kb_auto.post_reason("2026:\n- Для оголошень у довіднику немає інформації про дні.", 1), "no_kb")
        self.assertEqual(kb_auto.post_reason("2026:\n- Логопед. →https://t.me/UkrainischesBrandenburg/278116\n"
                                             "- Ще. →https://t.me/UkrainischesBrandenburg/253459", 278116), "self_link")
        self.assertEqual(kb_auto.post_reason("2026:\n- Один пункт. →https://t.me/x/1", 5), "thin")
        self.assertEqual(kb_auto.post_reason("2022:\n- А. →https://t.me/x/1\n- Б. →https://t.me/x/2", 5), "stale")
        self.assertIsNone(kb_auto.post_reason(GOOD_BODY, 5))

    def test_trim_keeps_links_and_four_points(self):
        out = kb_auto.trim_body(GOOD_BODY + "\nДжерела з чату:\n• 2025 — https://t.me/c/1/2", 4, 700)
        self.assertNotIn("П'ятий", out)
        self.assertNotIn("Джерела", out)
        self.assertLessEqual(len(out), 700)
        self.assertIn("→https://t.me/UkrainischesBrandenburg/272729", out)
        short = kb_auto.trim_body(GOOD_BODY, 2, 700)
        self.assertEqual(short.count("→"), 2)
        tiny = kb_auto.trim_body(GOOD_BODY, 4, 160)
        self.assertLessEqual(len(tiny), 160)
        self.assertIn("→https://t.me/", tiny)

    def test_private_mobiles_are_hidden_landlines_stay(self):
        out = kb_auto.mask_phones("тел. +49 1577 1338417, +4916094878456, 015771338417, +380 97 370 11 05; "
                                  "офіс +49 331 9513190", "(номер)")
        self.assertEqual(out.count("(номер)"), 4)
        self.assertIn("+49 331 9513190", out)

    def test_night_moves_to_morning(self):
        night = kb_auto.BERLIN.localize(datetime(2026, 12, 23, 22, 58)).astimezone(timezone.utc)
        due = kb_auto.due_time(night, 7, 23, 7, "07:30").astimezone(kb_auto.BERLIN)
        self.assertEqual((due.day, due.hour, due.minute), (24, 7, 30))
        day = kb_auto.BERLIN.localize(datetime(2026, 12, 23, 12, 0)).astimezone(timezone.utc)
        self.assertEqual(kb_auto.due_time(day, 7, 23, 7, "07:30"), day + timedelta(minutes=7))
        early = kb_auto.BERLIN.localize(datetime(2026, 12, 24, 3, 0)).astimezone(timezone.utc)
        self.assertEqual(kb_auto.due_time(early, 7, 23, 7, "07:30").astimezone(kb_auto.BERLIN).day, 24)

    def test_similar_questions(self):
        self.assertTrue(kb_auto.similar("освобождение от оплаты за радио ARD ZDF электронно?",
                                        "освобождение от оплаты радио ARD ZDF по почте?"))
        self.assertFalse(kb_auto.similar("стоматолог в Потсдаме?", "где купить ёлку?"))


class ModeTests(Base):
    def test_default_is_draft(self):
        with mock.patch.dict(os.environ, {"KB_PROACTIVE": "preview"}):
            self.assertEqual(kb_auto.mode(), "draft")

    def test_file_wins_and_kill_switch(self):
        self.switch(answers_mode="auto")
        self.assertEqual(kb_auto.mode(), "auto")
        open(self.kill, "w").close()
        self.assertEqual(kb_auto.mode(), "draft")
        os.remove(self.kill)
        os.makedirs(os.path.dirname(self.shared_kill))
        open(self.shared_kill, "w").close()
        self.assertEqual(kb_auto.mode(), "draft")

    def test_set_mode_keeps_other_keys(self):
        self.switch(ad_shadow=True, answers_mode="auto")
        kb_auto.set_mode("draft")
        with open(self.switch_path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual((data["ad_shadow"], data["answers_mode"]), (True, "draft"))


class FlowTests(Base):
    def answer(self, body=GOOD_BODY):
        return mock.patch.object(kb_search, "answer", return_value=(body, []))

    def test_auto_waits_then_posts_reply_with_remove_button(self):
        self.switch(answers_mode="auto")
        with self.answer():
            handled, suppress = kb_auto.process(message("Посоветуйте хорошего гастроэнтеролога в Потсдаме?"),
                                                SimpleNamespace(id=7), "Посоветуйте хорошего гастроэнтеролога в Потсдаме?",
                                                self.context)
        self.assertEqual((handled, suppress), (True, True))
        self.assertEqual(self.bot.sent, [])                       # нічого одразу, власнику теж
        row = self.rows()[0]
        self.assertEqual(row["status"], "scheduled")
        self.assertEqual(kb_auto.send_due(self.bot), 0)            # затримка ще не минула
        later = datetime.now(timezone.utc) + timedelta(minutes=8)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            self.assertEqual(kb_auto.send_due(self.bot, later), 1)
        chat_id, text, kw = self.bot.sent[0]
        self.assertEqual((chat_id, kw["reply_to_message_id"], kw["allow_sending_without_reply"]), (CHAT, 500, False))
        self.assertTrue(text.startswith("🤖 У чаті раніше радили:"))
        self.assertNotIn("1577", text)
        self.assertNotIn("Джерела", text)
        labels = [b.text for r in kw["reply_markup"].inline_keyboard for b in r]
        self.assertIn("✖ Прибрати", labels)
        self.assertEqual(self.rows()[0]["status"], "sent")

    def test_draft_mode_goes_to_owner_as_before(self):
        self.switch(answers_mode="draft")
        with self.answer():
            kb_auto.process(message("Посоветуйте хорошего гастроэнтеролога в Потсдаме?"), SimpleNamespace(id=7),
                            "Посоветуйте хорошего гастроэнтеролога в Потсдаме?", self.context)
        self.assertEqual(self.bot.sent[0][0], 42)
        self.assertEqual(self.rows()[0]["status"], "preview")

    def test_silent_reasons_are_recorded(self):
        self.switch(answers_mode="auto")
        cases = [
            ("Ищу модель с отросшей сединой, пишите в лс @july_9889 ?", "offer"),
            ("Підкажіть, при реєстрації просять документ, що я військово не зобовʼязана?", "sensitive"),
        ]
        for i, (text, reason) in enumerate(cases):
            with self.answer():
                kb_auto.process(message(text, msg_id=600 + i, user_id=70 + i), SimpleNamespace(id=70 + i), text,
                                self.context)
        self.assertEqual([r["reason"] for r in self.rows()], ["offer", "sensitive"])
        self.assertEqual(self.bot.sent, [])

    def test_old_and_duplicate_messages(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer() as model:
            kb_auto.process(message(text, minutes_ago=45), SimpleNamespace(id=7), text, self.context)
            self.assertEqual(self.rows()[0]["reason"], "old")
            self.assertEqual(kb_auto.process(message(text, minutes_ago=45), SimpleNamespace(id=7), text,
                                             self.context), (True, True))
            model.assert_not_called()
        self.assertEqual(len(self.rows()), 1)

    def test_model_says_nothing(self):
        self.switch(answers_mode="auto")
        text = "Подскажите, где купить пшеницу для кути?"
        with self.answer("2026:\n- У довіднику немає інформації. SKIP"):
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        self.assertEqual(self.rows()[0]["reason"], "no_kb")

    def test_people_answered_with_contact_then_silent(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer():
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        self.add_chat(501, "Мы ходим к Mailahn, +49 331 1234567", 8, reply_to=500)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(self.rows()[0]["reason"], "people_answered")

    def test_people_answered_without_contact_gives_short(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer():
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        self.add_chat(501, "Тоже ищу, напишите и мне", 8, reply_to=500)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.bot.sent[0][1].count("→"), 2)
        self.assertEqual(self.rows()[0]["short"], 1)

    def test_asker_found_it(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer():
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        self.add_chat(502, "Дякую, вже знайшла!", 7)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.rows()[0]["reason"], "asker_done")

    def test_question_deleted_while_waiting(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer():
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        self.bot.fail_reply = True
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.rows()[0]["reason"], "question_deleted")

    def test_kill_switch_while_waiting_turns_into_draft(self):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with self.answer():
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
        open(self.kill, "w").close()
        kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.bot.sent[0][0], 42)
        self.assertEqual(self.rows()[0]["status"], "preview")

    def test_limits_per_person_and_chat(self):
        self.switch(answers_mode="auto")
        q1 = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        q2 = "Подскажите, где можно поменять доллары в евро?"
        with self.answer():
            kb_auto.process(message(q1, msg_id=1), SimpleNamespace(id=7), q1, self.context)
            kb_auto.process(message(q2, msg_id=2), SimpleNamespace(id=7), q2, self.context)
            kb_auto.process(message(q2, msg_id=3, user_id=8), SimpleNamespace(id=8), q2, self.context)
        self.assertEqual([r["reason"] or r["status"] for r in self.rows()], ["scheduled", "limit_user", "limit_chat"])

    def test_rules_question_answers_with_rules_and_adbot_button(self):
        self.switch(answers_mode="auto")
        text = "Підкажіть, у які дні можна публікувати оголошення з корисною інформацією?"
        with self.answer() as model:
            kb_auto.process(message(text), SimpleNamespace(id=7), text, self.context)
            model.assert_not_called()
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        _, posted, kw = self.bot.sent[0]
        self.assertIn("раз на два тижні", posted)  # база рекламного бота недоступна: за замовчуванням 14 днів
        self.assertIn("@AdvertisingPotsdam_bot", posted)
        urls = [b.url for r in kw["reply_markup"].inline_keyboard for b in r if b.url]
        self.assertTrue(any("AdvertisingPotsdam_bot" in u for u in urls))


class RemovalTests(Base):
    def posted(self, msg_id=500, user_id=7):
        self.switch(answers_mode="auto")
        text = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"
        with mock.patch.object(kb_search, "answer", return_value=(GOOD_BODY, [])):
            kb_auto.process(message(text, msg_id=msg_id, user_id=user_id), SimpleNamespace(id=user_id), text,
                            self.context)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        return self.rows()[-1]

    def test_asker_removes_stranger_cannot(self):
        row = self.posted()
        self.assertEqual(kb_auto.remove_answer(self.bot, row["id"], 99, "removed"), "autoans.remove_denied")
        self.assertEqual(kb_auto.remove_answer(self.bot, row["id"], 7, "removed"), "autoans.removed")
        self.assertEqual(self.bot.deleted, [(CHAT, row["bot_msg_id"])])
        self.assertEqual(self.rows()[-1]["status"], "removed")

    def test_chat_admin_criticism_reply(self):
        row = self.posted()
        self.bot.admins.add(55)
        replied = SimpleNamespace(message_id=row["bot_msg_id"], from_user=SimpleNamespace(id=1, is_bot=True))
        msg = message("бот, прибери, це вже не працює", msg_id=777, user_id=55, reply_to=replied)
        self.assertTrue(kb_auto.maybe_criticism(msg, msg.from_user, self.context))
        self.assertEqual(self.rows()[-1]["status"], "criticized")

    def test_three_removals_switch_back_to_drafts(self):
        with mock.patch("user_jobs.admin_digest.queue") as queue:
            for i in range(3):
                with mock.patch.object(kb_auto, "auto_limit_reason", return_value=None), \
                        mock.patch.object(kb_auto, "send_pace", return_value=None):
                    row = self.posted(msg_id=700 + i, user_id=80 + i)
                kb_auto.remove_answer(self.bot, row["id"], 80 + i, "removed")
                if i < 2:
                    self.assertEqual(kb_auto.configured_mode(), "auto")
            self.assertEqual(kb_auto.configured_mode(), "draft")
            queue.assert_called_once()


class SummaryAndHandlerTests(Base):
    def test_summary_counts_and_reasons(self):
        self.switch(answers_mode="auto")
        with mock.patch.object(kb_search, "answer", return_value=(GOOD_BODY, [])):
            for i, text in enumerate(("Посоветуйте хорошего гастроэнтеролога в Потсдаме?",
                                      "Ищу модель для окрашивания, пишите в лс?")):
                kb_auto.process(message(text, msg_id=900 + i, user_id=90 + i), SimpleNamespace(id=90 + i), text,
                                self.context)
        with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        now = datetime.utcnow()
        text = kb_auto.summary_text(now - timedelta(days=1), now + timedelta(minutes=1))
        self.assertIn("ответил 1", text)
        self.assertIn("объявление/вакансия 1", text)
        self.assertIn("/answers draft", text)
        self.assertNotIn("лс @", text)

    def test_quiet_day_has_no_summary(self):
        now = datetime.utcnow()
        self.assertEqual(kb_auto.summary_text(now - timedelta(days=1), now), "")

    def test_edited_messages_do_not_reach_the_handler(self):
        from telegram import Update

        base = {"message_id": 5, "date": 1766500000, "text": "Подскажите стоматолога?",
                "chat": {"id": CHAT, "type": "supergroup", "title": "Потсдам"},
                "from": {"id": 7, "is_bot": False, "first_name": "A"}}
        new = Update.de_json({"update_id": 1, "message": base}, None)
        edited = Update.de_json({"update_id": 2, "edited_message": dict(base, edit_date=1766500100)}, None)
        self.assertTrue(kb_search.group_handler.check_update(new))
        self.assertFalse(kb_search.group_handler.check_update(edited))


class ReviewTests(Base):
    """Незалежна перевірка 23.12.2026: чужі джерела, гонка меж, ранкова черга, простій бота, збій моделі."""

    Q = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"

    def answer(self, body=GOOD_BODY, **kw):
        return mock.patch.object(kb_search, "answer", return_value=(body, []), **kw)

    def test_foreign_sources_are_never_answered(self):
        self.switch(answers_mode="auto")
        cases = {
            "other bot": dict(from_user=SimpleNamespace(id=5, is_bot=True)),
            "anonymous admin": dict(from_user=SimpleNamespace(id=1087968824, is_bot=True)),
            "linked channel": dict(from_user=SimpleNamespace(id=777000, is_bot=False), is_automatic_forward=True),
            "on behalf of a channel": dict(sender_chat=SimpleNamespace(id=-100555)),
            "forwarded": dict(forward_date=datetime.now(timezone.utc)),
            "via bot": dict(via_bot=SimpleNamespace(id=6)),
        }
        with self.answer() as model:
            for i, (name, extra) in enumerate(cases.items()):
                msg = message(self.Q, msg_id=600 + i, user_id=70 + i)
                for key, value in extra.items():
                    setattr(msg, key, value)
                self.assertEqual(kb_auto.process(msg, msg.from_user, self.Q, self.context), (True, True), name)
                with mock.patch.object(kb_auto, "process") as proc, \
                        mock.patch.object(kb_search.masters_hint, "maybe_reply") as hint:
                    kb_search.on_group_message(SimpleNamespace(effective_message=msg), self.context)
                proc.assert_not_called()
                hint.assert_not_called()
            model.assert_not_called()
        self.assertEqual(self.rows(), [])
        self.assertIsNone(kb_auto.foreign_source(message(self.Q)))

    def test_question_while_model_thinks_counts_against_chat_limit(self):
        self.switch(answers_mode="auto")
        q2 = "Подскажите, где можно поменять доллары в евро?"

        def slow_model(*a, **kw):
            # поки модель думає над першим питанням, у чаті з'являється друге (інша людина)
            kb_auto.process(message(q2, msg_id=2, user_id=8), SimpleNamespace(id=8), q2, self.context)
            return GOOD_BODY, []

        with mock.patch.object(kb_search, "answer", side_effect=slow_model):
            kb_auto.process(message(self.Q, msg_id=1), SimpleNamespace(id=7), self.Q, self.context)
        got = {r["msg_id"]: r["reason"] or r["status"] for r in self.rows()}
        self.assertEqual(got, {1: "scheduled", 2: "limit_chat"})

    def test_morning_queue_is_spread_and_capped_per_hour(self):
        self.switch(answers_mode="auto")
        t0 = datetime.now(timezone.utc)
        with mock.patch.object(kb_auto, "_now", return_value=t0), \
                mock.patch.object(kb_auto, "auto_limit_reason", return_value=None), self.answer():
            for i in range(4):
                kb_auto.process(message(self.Q, msg_id=10 + i, user_id=20 + i), SimpleNamespace(id=20 + i), self.Q,
                                self.context)
        sent = []
        for minutes in (8, 19, 30, 41):
            with mock.patch.object(kb_auto, "_now", return_value=t0 + timedelta(minutes=minutes)):
                sent.append(kb_auto.send_due(self.bot))
        self.assertEqual(sent, [1, 1, 1, 0])                     # не разом: раз на 10 хв, не більше 3 на годину
        self.assertEqual([r["status"] for r in self.rows()], ["sent", "sent", "sent", "silent"])
        self.assertEqual(self.rows()[-1]["reason"], "limit_hour")

    def test_bot_was_down_yesterdays_answer_is_dropped(self):
        self.switch(answers_mode="auto")
        with self.answer():
            kb_auto.process(message(self.Q), SimpleNamespace(id=7), self.Q, self.context)
        self.assertEqual(kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(hours=9)), 0)
        self.assertEqual(self.bot.sent, [])
        self.assertEqual((self.rows()[0]["status"], self.rows()[0]["reason"]), ("silent", "late"))

    def test_model_or_gateway_failure_stays_silent(self):
        self.switch(answers_mode="auto")
        with mock.patch.object(kb_search, "answer", side_effect=TimeoutError("gateway")):
            kb_auto.process(message(self.Q, msg_id=1), SimpleNamespace(id=7), self.Q, self.context)
        with self.answer(body="⏳ Пошук триває довше, ніж зазвичай. Спробуйте пізніше."):
            kb_auto.process(message(self.Q, msg_id=2, user_id=8), SimpleNamespace(id=8), self.Q, self.context)
        kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual([r["reason"] for r in self.rows()], ["no_kb", "thin"])

    def test_after_deploy_without_switches_nothing_new_reaches_the_chat(self):
        # bot_switches.json без answers_mode, KB_PROACTIVE=preview (як у бою): лише чернетка власнику
        with mock.patch.dict(os.environ, {"KB_PROACTIVE": "preview"}), self.answer():
            kb_auto.process(message(self.Q), SimpleNamespace(id=7), self.Q, self.context)
            kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        self.assertEqual([s[0] for s in self.bot.sent], [42])


class DigestLineTests(Base):
    """24.12.2026: рядок автовідповідей у зведенні 21:00 за правилами тиші (kb_auto.digest_item).

    Обіцяно Артему: перші 14 днів auto — щовечора; прибрали відповідь або автопауза — завжди («Требует тебя»);
    далі — раз на тиждень одним рядком; у draft і off рядка немає."""

    Q = "Посоветуйте хорошего гастроэнтеролога в Потсдаме?"

    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.tmp.name, "answers_auto_state.json")

    def window(self):
        until = datetime.utcnow() + timedelta(minutes=1)
        return until - timedelta(days=1), until

    def started_days_ago(self, days):
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({"auto_since": kb_auto._fmt(datetime.now(timezone.utc) - timedelta(days=days))}, fh)

    def post(self, msg_id=500, user_id=7):
        with mock.patch.object(kb_search, "answer", return_value=(GOOD_BODY, [])), \
                mock.patch.object(kb_auto, "auto_limit_reason", return_value=None), \
                mock.patch.object(kb_auto, "send_pace", return_value=None):
            kb_auto.process(message(self.Q, msg_id=msg_id, user_id=user_id), SimpleNamespace(id=user_id), self.Q,
                            self.context)
            with mock.patch.object(kb_auto, "due_time", lambda now, *a: now):
                kb_auto.send_due(self.bot, datetime.now(timezone.utc) + timedelta(minutes=8))
        return self.rows()[-1]

    def test_enable_date_survives_restarts_and_repeated_auto(self):
        kb_auto.set_mode("auto")
        with open(self.state_path, encoding="utf-8") as fh:
            first = json.load(fh)["auto_since"]
        later = datetime.now(timezone.utc) + timedelta(days=5)
        with mock.patch.object(kb_auto, "_now", return_value=later):
            kb_auto.set_mode("auto")            # повторне /answers auto без перерви
            kb_auto.track_mode()                # tick після перезапуску бота
            with mock.patch.object(kb_auto, "send_due", return_value=0):
                kb_auto.tick_job(self.context)
        self.assertEqual(kb_auto._auto_state()["auto_since"], first)

    def test_reenable_after_drafts_starts_a_new_period(self):
        kb_auto.set_mode("auto")
        first = kb_auto._auto_state()["auto_since"]
        kb_auto.set_mode("draft")
        later = datetime.now(timezone.utc) + timedelta(days=20)
        with mock.patch.object(kb_auto, "_now", return_value=later):
            kb_auto.set_mode("auto")
        self.assertEqual(kb_auto._auto_state()["auto_since"], kb_auto._fmt(later))
        self.assertNotEqual(kb_auto._auto_state()["auto_since"], first)
        since, until = self.window()
        item = kb_auto.digest_item(since + timedelta(days=20), until + timedelta(days=20), now=later)
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 1 из 14", item["text"])

    def test_reenable_after_kill_switch_starts_a_new_period(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(30)
        kb_auto.track_mode()
        self.assertIsNone(kb_auto.digest_item(*self.window()))      # 30 днів: щоденного рядка вже немає
        with open(self.kill, "w", encoding="utf-8") as fh:
            fh.write("x")
        kb_auto.track_mode()                                         # tick бачить AUTO_OFF: діє як draft
        self.assertEqual(kb_auto._auto_state()["seen_mode"], "draft")
        os.remove(self.kill)                                         # /auto_on
        with mock.patch.object(kb_auto, "send_due", return_value=0):
            kb_auto.tick_job(self.context)
        item = kb_auto.digest_item(*self.window())
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 1 из 14", item["text"])

    def test_existing_date_without_seen_mode_is_kept(self):
        # стан, записаний до 24.12 (без seen_mode), при auto не скидається
        self.switch(answers_mode="auto")
        self.started_days_ago(20)
        before = kb_auto._auto_state()["auto_since"]
        kb_auto.track_mode()
        self.assertEqual(kb_auto._auto_state()["auto_since"], before)
        self.assertEqual(kb_auto._auto_state()["seen_mode"], "auto")

    def test_auto_switched_on_by_file_is_remembered_by_the_tick(self):
        self.switch(answers_mode="auto")
        with mock.patch.object(kb_auto, "send_due", return_value=0):
            kb_auto.tick_job(self.context)
        self.assertIsNotNone(kb_auto.auto_since())

    def test_first_days_every_evening_with_numbers(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(2)
        self.post()
        item = kb_auto.digest_item(*self.window())
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 3 из 14", item["text"])
        self.assertIn("ответил 1", item["text"])
        self.assertIn("убрали 0", item["text"])
        self.assertIn("/answers draft", item["text"])

    def test_first_days_quiet_day_still_one_line(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(0)
        item = kb_auto.digest_item(*self.window())
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 1 из 14", item["text"])
        self.assertIn("подходящих вопросов не было", item["text"])

    def test_after_the_first_days_silent_except_the_weekly_day(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(15)
        self.post()
        self.assertIsNone(kb_auto.digest_item(*self.window(), weekly=False))
        item = kb_auto.digest_item(*self.window(), weekly=True)
        self.assertEqual(item["kind"], "week")
        self.assertIn("за неделю", item["text"])
        self.assertIn("ответил 1", item["text"])
        self.assertEqual(len(item["text"].splitlines()), 1)

    def test_number_of_daily_days_is_a_setting(self):
        self.switch(answers_mode="auto", answers={"night_from": 0, "night_to": 0, "digest_daily_days": 3})
        self.started_days_ago(4)
        self.assertIsNone(kb_auto.digest_item(*self.window()))
        self.started_days_ago(1)
        self.assertIn("день 2 из 3", kb_auto.digest_item(*self.window())["text"])

    def test_removed_answer_needs_you_even_after_the_first_days(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(30)
        row = self.post()
        kb_auto.remove_answer(self.bot, row["id"], 7, "removed")
        item = kb_auto.digest_item(*self.window(), weekly=False)
        self.assertEqual(item["kind"], "need")
        self.assertIn("убрали 1", item["text"])
        self.assertFalse(item["paused"])

    def test_auto_pause_needs_you_although_the_mode_is_draft_now(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(30)
        with mock.patch("user_jobs.admin_digest.queue"):
            for i in range(3):
                row = self.post(msg_id=700 + i, user_id=80 + i)
                kb_auto.remove_answer(self.bot, row["id"], 80 + i, "removed")
        self.assertEqual(kb_auto.configured_mode(), "draft")
        item = kb_auto.digest_item(*self.window())
        self.assertEqual(item["kind"], "need")
        self.assertTrue(item["paused"])
        self.assertIn("сами вернулись в черновики", item["text"])
        self.assertIn("/answers auto", item["text"])
        # пауза вчора — сьогодні в draft рядка вже немає
        since, until = self.window()
        self.assertIsNone(kb_auto.digest_item(since + timedelta(days=1), until + timedelta(days=1)))

    def test_draft_and_off_have_no_line(self):
        self.started_days_ago(0)
        for value in ("draft", "off"):
            self.switch(answers_mode=value)
            self.assertIsNone(kb_auto.digest_item(*self.window(), weekly=True))

    def test_kill_switch_means_draft_no_line(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(0)
        with open(self.kill, "w", encoding="utf-8") as fh:
            fh.write("x")
        self.assertIsNone(kb_auto.digest_item(*self.window()))

    def test_database_failure_is_not_silence(self):
        self.switch(answers_mode="auto")
        self.started_days_ago(0)
        with mock.patch.object(kb_auto, "_window_rows", side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                kb_auto.digest_item(*self.window())

    def test_old_summary_text_unchanged(self):
        self.switch(answers_mode="auto")
        self.post()
        since, until = self.window()
        text = kb_auto.summary_text(since, until)
        self.assertTrue(text.startswith("🤖 <b>Автоответы в чате</b> (режим: auto): ответил 1"))
        self.assertTrue(text.endswith("Вернуть черновики: /answers draft · выключить всё: /auto_off"))


if __name__ == "__main__":
    unittest.main()
