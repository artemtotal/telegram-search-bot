"""Автовідповіді без фірми власника й без майстрів, що прибрали картку з каталогу (23.12.2026).

Усі ніки, телефони й назви тут вигадані: справжній список винятків лише у bot_switches.json на сервері.
Нічого не надсилається в Telegram, бази тимчасові (kb.db, bot.db, база рекламного бота).
Запуск: python -m unittest tests.test_kb_exclude
"""
import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_kb_auto import GOOD_BODY, Base, message  # noqa: E402
from user_handlers import kb_auto, kb_exclude, kb_search  # noqa: E402
from user_jobs import kb_common as kb  # noqa: E402

OWN_BODY = (
    "2026:\n"
    "- **ownernick / Firma Fake Umzug** — перевезення Sprinter. Контакти: +49 160 1111 2222; @fake_firm. "
    "→https://t.me/UkrainischesBrandenburg/111111\n"
    "- **@other_mover** — перевезення меблів у Потсдамі, 2026. →https://t.me/UkrainischesBrandenburg/222222\n"
    "- **Other Umzug GmbH** — квартирні переїзди. →https://t.me/UkrainischesBrandenburg/333333\n\n"
    "2025:\n"
    "- **Fake Firm** другий раз, тел. 01601111 2222. →https://t.me/c/1724565311/444444\n"
)
EXCLUDE = {"cards": [77], "contacts": ["@fake_firm", "ownernick", "+4916011112222", "fake-firm.example"],
           "names": ["Firma Fake"]}


def card(cid, title, name="", contacts="", details="", year="2026"):
    return {"id": cid, "kind": "offer", "title": title, "name": name, "contacts": contacts, "details": details,
            "opinion": "", "first_date": year + "-01-01", "last_date": year + "-05-01", "msg_ids": "[1]",
            "links": json.dumps([f"https://t.me/c/1724565311/{cid}"]), "topic": ""}


class ExcludeBase(Base):
    def setUp(self):
        super().setUp()
        self.adbot = os.path.join(self.tmp.name, "adbot.db")
        p = mock.patch.object(kb_exclude, "ADBOT_DB", self.adbot)
        p.start()
        self.patches.append(p)
        kb_exclude._hidden.update(at=None, rules=kb_exclude.EMPTY, count=0)

    def tearDown(self):
        kb_exclude._hidden.update(at=None, rules=kb_exclude.EMPTY, count=0)
        super().tearDown()

    def exclude(self, mode="auto", **exclude):
        answers = {"night_from": 0, "night_to": 0}
        if exclude:
            answers["exclude"] = exclude
        self.switch(answers_mode=mode, answers=answers)

    def make_adbot(self, hidden=(), claims=(), removals=()):
        con = sqlite3.connect(self.adbot)
        con.executescript(
            "CREATE TABLE catalog_hidden (card_id TEXT PRIMARY KEY, user_id INTEGER, hidden_at TEXT, restored_at TEXT);"
            "CREATE TABLE catalog_claims (id INTEGER PRIMARY KEY, card_id TEXT, user_id INTEGER, username TEXT, "
            "phone TEXT, status TEXT, method TEXT, created_at TEXT, updated_at TEXT);"
            "CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT);")
        con.executemany("INSERT INTO catalog_hidden VALUES (?,?,?,?)", hidden)
        con.executemany("INSERT INTO catalog_claims (card_id, username, phone, status) VALUES (?,?,?,?)", claims)
        con.executemany("INSERT INTO app_settings VALUES (?,?)", removals)
        con.commit()
        con.close()

    def run_auto(self, body, text="Подскажите, кто может перевезти вещи в Потсдаме?", msg_id=500):
        with mock.patch.object(kb_search, "answer", return_value=(body, [])):
            return kb_auto.process(message(text, msg_id=msg_id), SimpleNamespace(id=7), text, self.context)


class RulesTests(unittest.TestCase):
    def test_contacts_are_recognised_in_any_spelling(self):
        rules = kb_exclude.Rules(**EXCLUDE)
        for text in ("пишіть @Fake_Firm", "t.me/fake_firm", "ownernick радив", "+49 160 1111-2222",
                     "0049 (160) 11112222", "016011112222", "https://www.fake-firm.example/umzug", "FIRMA FAKE Umzug"):
            self.assertTrue(rules.text_hits(text), text)
        for text in ("@fake_firm2", "superownernick", "+49 160 1111 2223", "notfake-firm.example",
                     "https://t.me/c/1724565311/209183", "Umzug Firma"):
            self.assertFalse(rules.text_hits(text), text)

    def test_short_or_common_word_does_not_cut_other_points(self):
        # незалежна перевірка 23.12: слова зі списку — з початку слова, коротке — лише ціле; 11 вигаданих пунктів
        rules = kb_exclude.Rules(names=["lux", "Firma Fake", "Вербан"], contacts=["1234567"])
        hit = ["- Lux Umzüge, 2026 →l3", "- Firma-Fake GmbH →l4", "- FirmaFake →l5", "- Фірма Вербана →l6",
               "- дзвоніть 123 45 67 →l7"]
        miss = ["- Luxemburg Umzug →m1", "- Luxi Transporte →m2", "- Вербаненко, переїзди →m3",
                "- Superlux Logistik →m4", "- @luxtrans →m5", "- Deluxe Berlin →m6",
                "- тел. +49 160 91234567 →m7"]
        for text in hit:
            self.assertTrue(rules.text_hits(text), text)
        for text in miss:
            self.assertFalse(rules.text_hits(text), text)
        body = "2026:\n" + "\n".join(hit + miss)
        out, cut = kb_exclude.cut_body(body, rules)
        self.assertEqual(cut, len(hit))
        self.assertEqual(out, "2026:\n" + "\n".join(miss))

    def test_unindented_contact_line_takes_its_point_with_it(self):
        rules = kb_exclude.Rules(**EXCLUDE)
        body = ("2026:\n- **Перевізник Sprinter** — переїзди по Німеччині\nКонтакт: @fake_firm →https://t.me/x/1\n"
                "- **@other_mover** — меблі →https://t.me/x/2\n\n2025:\n- **Other Umzug GmbH** →https://t.me/x/3")
        out, cut = kb_exclude.cut_body(body, rules)
        self.assertEqual(cut, 1)
        self.assertNotIn("Перевізник Sprinter", out)
        self.assertEqual(out, "2026:\n- **@other_mover** — меблі →https://t.me/x/2\n\n2025:\n"
                              "- **Other Umzug GmbH** →https://t.me/x/3")

    def test_empty_rules_change_nothing(self):
        cards = [card(1, "A")]
        self.assertTrue(kb_exclude.Rules().empty())
        self.assertIs(kb_exclude.filter_cards(cards, kb_exclude.EMPTY), cards)
        self.assertIs(kb_exclude.cut_body(GOOD_BODY, kb_exclude.EMPTY)[0], GOOD_BODY)
        # винятки є, але в тексті їх немає — той самий текст, байт у байт
        self.assertEqual(kb_exclude.cut_body(GOOD_BODY, kb_exclude.Rules(**EXCLUDE)), (GOOD_BODY, 0))

    def test_excluded_cards_do_not_reach_the_model(self):
        rules = kb_exclude.Rules(**EXCLUDE)
        cards = [card(77, "Перевезення"), card(78, "Перевезення Sprinter", contacts="+49 160 11112222"),
                 card(79, "Переїзди", details="пишіть @fake_firm"), card(80, "Шиномонтаж", name="fake_firm"),
                 card(81, "Other Umzug", contacts="@other_mover")]
        out = kb_exclude.filter_cards(cards, rules)
        self.assertEqual([c["id"] for c in out], [80, 81])
        self.assertEqual(out[0]["name"], "")           # автор картки — не контакт: картка лишається без імені
        self.assertEqual(cards[3]["name"], "fake_firm")  # вихідні дані не змінено
        raw = [{"text": "Перевезу, @fake_firm", "author": "x", "date": "2026-12-01", "link": "l1"},
               {"text": "Раджу Other Umzug", "author": "ownernick", "date": "2026-12-01", "link": "l2"}]
        self.assertEqual([(m["link"], m["author"]) for m in kb_exclude.filter_raw(raw, rules)], [("l2", "")])

    def test_cut_removes_points_and_orphan_year(self):
        body, cut = kb_exclude.cut_body(OWN_BODY, kb_exclude.Rules(**EXCLUDE))
        self.assertEqual(cut, 2)
        self.assertNotIn("fake", body.lower())
        self.assertNotIn("ownernick", body)
        self.assertNotIn("2025:", body)                 # заголовок року без пунктів
        self.assertTrue(body.startswith("2026:\n- **@other_mover**"))
        self.assertIn("Other Umzug GmbH", body)


class FlowTests(ExcludeBase):
    def test_model_named_excluded_nick_point_is_cut(self):
        self.exclude(**EXCLUDE)
        self.run_auto(OWN_BODY)
        row = self.rows()[0]
        self.assertEqual(row["status"], "scheduled")
        self.assertNotIn("fake_firm", row["answer"])
        self.assertNotIn("ownernick", row["answer"])
        self.assertIn("@other_mover", row["answer"])

    def test_same_in_draft_mode(self):
        self.exclude(mode="draft", **EXCLUDE)
        self.run_auto(OWN_BODY)
        self.assertEqual(self.rows()[0]["status"], "preview")
        self.assertNotIn("fake_firm", self.bot.sent[0][1])

    def test_too_few_points_left_silent_excluded(self):
        self.exclude(**EXCLUDE)
        body = ("2026:\n- **Firma Fake** — @fake_firm. →https://t.me/UkrainischesBrandenburg/1\n"
                "- **@other_mover** 2026. →https://t.me/UkrainischesBrandenburg/2\n")
        handled, suppress = self.run_auto(body)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["reason"]), ("silent", "excluded"))
        self.assertEqual((handled, suppress), (True, False))   # підказка каталогу може піти, як при «thin»
        self.assertIn("исключённые", kb_auto.REASON_LABELS["excluded"])

    def test_empty_list_behaves_as_before(self):
        self.exclude()                                  # ключа exclude немає, бази рекламного бота немає
        self.run_auto(GOOD_BODY)
        expected = kb_auto.compose(GOOD_BODY, "Подскажите, кто может перевезти вещи в Потсдаме?", "A", "Potsdambot")
        self.assertEqual(self.rows()[0]["answer"], expected)

    def test_answer_prompt_without_excluded_cards_and_unchanged_when_empty(self):
        cards = [card(77, "Перевезення Sprinter"), card(81, "Other Umzug", contacts="@other_mover"),
                 card(82, "Переїзди", contacts="@fake_firm")]
        prompts = []

        def fake_chat(prompt, *a, **kw):
            prompts.append(prompt)
            return "2026:\n- x →https://t.me/c/1/1\n- y →https://t.me/c/1/2", "m"

        with mock.patch.object(kb_search, "retrieve", return_value=([dict(c) for c in cards], [])), \
                mock.patch.object(kb, "chat", side_effect=fake_chat):
            self.exclude()
            kb_search.answer("перевезти речі?", proactive=True)
            self.exclude(**EXCLUDE)
            _, sources = kb_search.answer("перевезти речі?", proactive=True)
            kb_search.answer("перевезти речі?", proactive=False)     # явне питання «потсдамбот …» — як було
        empty, excluded, explicit = prompts
        self.assertIn("Перевезення Sprinter", empty)
        self.assertIn("@fake_firm", empty)
        self.assertNotIn("Перевезення Sprinter", excluded)
        self.assertNotIn("@fake_firm", excluded)
        self.assertIn("@other_mover", excluded)
        self.assertEqual([s["link"] for s in sources], ["https://t.me/c/1724565311/81"])
        self.assertIn("@fake_firm", explicit)
        expected = kb_search.ANSWER_PROMPT.format(
            today=datetime.utcnow().strftime("%Y-%m-%d"), extra=kb_search.PROACTIVE_EXTRA,
            context=kb_search._context(cards, []), query="перевезти речі?")
        self.assertEqual(empty, expected)               # порожній список: той самий запит до моделі


class HiddenCatalogTests(ExcludeBase):
    def test_master_who_hid_his_card_is_excluded(self):
        self.make_adbot(hidden=[("abc123", 5, "2026-12-20", None), ("old999", 6, "2026-11-01", "2026-11-02")],
                        claims=[("abc123", "hidden_master", "+49 151 2345 6789", "approved"),
                                ("old999", "restored_master", "", "approved"),
                                ("abc123", "not_owner", "", "rejected")],
                        removals=[("catalog_removal:abc123", json.dumps({"username": "hidden_master2"}))])
        self.exclude()
        rules = kb_exclude.current()
        for text in ("@hidden_master", "hidden_master2", "+4915123456789"):
            self.assertTrue(rules.text_hits(text), text)
        for text in ("@restored_master", "@not_owner"):
            self.assertFalse(rules.text_hits(text), text)
        body = ("2026:\n- **Майстер** @hidden_master. →https://t.me/UkrainischesBrandenburg/1\n"
                "- **Інший** @other_mover. →https://t.me/UkrainischesBrandenburg/2\n"
                "- **Третій** @third_one 2026. →https://t.me/UkrainischesBrandenburg/3\n")
        self.run_auto(body)
        row = self.rows()[0]
        self.assertEqual(row["status"], "scheduled")
        self.assertNotIn("hidden_master", row["answer"])

    def test_removal_request_done_counts_as_hidden(self):
        # старий шлях: майстер попросив прибрати, адмін прибрав (status "done") — у catalog_hidden рядка немає
        self.make_adbot(removals=[
            ("catalog_removal:done01", json.dumps({"user_id": 11, "username": "gone_master", "status": "done"})),
            ("catalog_removal:back02", json.dumps({"user_id": 12, "username": "back_master", "status": "restored"})),
            ("catalog_removal:wait03", json.dumps({"user_id": 13, "username": "wait_master", "status": "pending"})),
            ("catalog_removal:no04", json.dumps({"user_id": 14, "username": "kept_master", "status": "refused"}))])
        con = sqlite3.connect(self.adbot)
        con.executemany("INSERT INTO catalog_claims (card_id, user_id, username, phone, status) VALUES (?,?,?,?,?)",
                        [("done01", 11, "gone_master", "+49 152 9876 5432", "revoked"),
                         ("done01", 99, "wrong_owner", "", "revoked")])
        con.commit()
        con.close()
        self.exclude()
        rules = kb_exclude.current()
        self.assertEqual(kb_exclude._hidden["count"], 1)
        for text in ("@gone_master", "0152 98765432"):
            self.assertTrue(rules.text_hits(text), text)
        for text in ("@back_master", "@wait_master", "@kept_master", "@wrong_owner"):
            self.assertFalse(rules.text_hits(text), text)

    def test_cache_and_merge_with_settings(self):
        self.make_adbot(hidden=[("abc123", 5, "2026-12-20", None)], claims=[("abc123", "hidden_master", "", "approved")])
        self.exclude(**EXCLUDE)
        rules = kb_exclude.current()
        self.assertTrue(rules.text_hits("@hidden_master") and rules.text_hits("@fake_firm"))
        con = sqlite3.connect(self.adbot)
        con.execute("UPDATE catalog_hidden SET restored_at = '2026-12-23'")
        con.commit()
        con.close()
        self.assertTrue(kb_exclude.current().text_hits("@hidden_master"))      # кеш HIDDEN_TTL
        kb_exclude._hidden["at"] = None
        self.assertFalse(kb_exclude.current().text_hits("@hidden_master"))

    def test_ad_bot_db_broken_settings_still_work_answer_goes_on(self):
        with open(self.adbot, "w", encoding="utf-8") as fh:
            fh.write("not a database")
        self.exclude(**EXCLUDE)
        with self.assertLogs("user_handlers.kb_exclude", level="WARNING"):
            rules = kb_exclude.current()
        self.assertTrue(rules.text_hits("@fake_firm"))
        self.run_auto(OWN_BODY)
        row = self.rows()[0]
        self.assertEqual(row["status"], "scheduled")
        self.assertNotIn("fake_firm", row["answer"])

    def test_missing_ad_bot_db_and_crash_never_break_the_answer(self):
        self.exclude()
        self.assertTrue(kb_exclude.current().empty())   # файлу немає: порожньо, без винятку
        with mock.patch.object(kb_exclude, "current", side_effect=RuntimeError("boom")):
            self.run_auto(GOOD_BODY)
        self.assertEqual(self.rows()[0]["status"], "scheduled")


if __name__ == "__main__":
    unittest.main()
