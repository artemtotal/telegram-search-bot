"""27.12.2026: сводка не врёт про ИИ-модель; автообучение FAQ терпеливо ждёт шлюз и добирает пропущенное."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from user_handlers import msg_ai
except ImportError as exc:  # pragma: no cover
    raise unittest.SkipTest(f"optional embedding dependency is missing: {exc}")

from user_jobs import admin_digest, ai_mark, evening_quiet as eq, faq_learn, health_beat, kb_common

BUSY = '{"error":{"message":"[m] [429]: the model is at capacity, please try again later (reset after 37s)"}}'


def answer(text="Готово", status=200, body=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = (body if body is not None else json.dumps(
        {"choices": [{"message": {"content": text}}]})).encode("utf-8")
    response.encoding = "utf-8"
    response.headers.update(headers or {})
    return response


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "QUIET_RULES": "1",
            "QUIET_LOG_PATH": self.path("quiet.jsonl"),
            "ADMIN_DIGEST_PATH": self.path("alerts.jsonl"),
            "KLEINANZEIGEN_EVENTS_PATH": self.path("ka.jsonl"),
            "AI_OK_PATH": self.path("ai_ok.json"),
            "DIGEST_OUT_DIR": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.patch(health_beat, "_state", dict(health_beat._state, ai={
            "busy_since": 0.0, "busy_last": 0.0, "busy_n": 0, "last_ok": 0.0}))
        self.patch(ai_mark, "_unsaved", 0.0)
        self.now = time.time()

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)
        return value

    def fail_at(self, *ages, source="ai:call"):
        for age in ages:
            with mock.patch.object(admin_digest, "_now", return_value=self.now - age):
                admin_digest.queue(source, "🟡 ИИ-модель не ответила (шлюз)\nПричина: HTTP 429", kind="warn")

    def ok_at(self, age):
        with mock.patch.object(ai_mark, "_now", return_value=self.now - age):
            ai_mark.ok("m")


class MarkTests(_Tmp):
    """Удачный ответ засчитан из каждого пути."""

    def test_nothing_marked_is_zero(self):
        self.assertEqual(ai_mark.last_ok(), 0.0)

    def test_call_ai_marks_the_answer(self):
        """Слова поиска, письма, старый поиск, автообучение — всё идёт через ai_request."""
        with mock.patch.object(msg_ai.requests, "post", return_value=answer()):
            self.assertEqual(msg_ai._call_ai("?"), "Готово")
        self.assertGreaterEqual(eq._ai_last_ok(), self.now - 1)

    def test_search_words_mark_the_answer(self):
        with mock.patch.object(msg_ai.search_speed, "local_terms", return_value=None), \
                mock.patch.object(msg_ai.requests, "post", return_value=answer('["umzug", "переїзд"]')):
            self.assertEqual(msg_ai._llm_search_terms("хто перевезе меблі"), ["umzug", "переїзд"])
        self.assertGreaterEqual(eq._ai_last_ok(), self.now - 1)

    def test_kb_chat_marks_the_answer_of_a_spare_model_too(self):
        """Ответы людям по справочнику и kb_builder — через kb_common.chat."""
        with mock.patch.object(kb_common.requests, "post", side_effect=[answer(status=429, body=BUSY), answer("Є")]):
            self.assertEqual(kb_common.chat("?", ["a", "b"]), ("Є", "b"))
        self.assertGreaterEqual(eq._ai_last_ok(), self.now - 1)
        self.assertEqual(admin_digest.pending(), [])

    def test_failures_and_empty_replies_are_not_marked(self):
        with mock.patch.object(msg_ai.requests, "post", return_value=answer(status=429, body=BUSY)):
            self.assertEqual(msg_ai._call_ai("?"), "RATE_LIMIT")
        with mock.patch.object(msg_ai.requests, "post", return_value=answer("")):
            self.assertEqual(msg_ai._call_ai("?"), "")
        with mock.patch.object(kb_common.requests, "post", side_effect=requests.Timeout()):
            kb_common.chat("?", ["a"])
        self.assertEqual(eq._ai_last_ok(), 0.0)
        self.assertEqual([e["source"] for e in admin_digest.pending()], ["ai:call", "ai:chain"])

    def test_mark_of_another_process_is_seen(self):
        code = "from user_jobs import ai_mark; ai_mark.ok('m')"
        subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT, check=True, timeout=60)
        self.assertGreaterEqual(eq._ai_last_ok(), self.now - 1)

    def test_unwritable_mark_is_kept_in_memory(self):
        with mock.patch.object(ai_mark.os, "replace", side_effect=OSError("disk full")):
            ai_mark.ok("m")
        self.assertGreaterEqual(ai_mark.last_ok(), self.now - 1)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_kb_answer_ends_the_busy_series_for_the_watchdog(self):
        health_beat.ai_busy()
        update = mock.MagicMock()
        update.message.text = "потсдамбот де знайти стоматолога"
        update.effective_user.id = 1
        with mock.patch.object(msg_ai.kb_search, "ready", return_value=True), \
                mock.patch.object(msg_ai.kb_search, "answer", return_value=("Відповідь", [])), \
                mock.patch.object(msg_ai, "DBSession", return_value=mock.MagicMock()), \
                mock.patch.object(msg_ai, "_load_faq", return_value=[]), \
                mock.patch.object(msg_ai, "_create_wait_indicator", return_value=None), \
                mock.patch.object(msg_ai, "_send_answer") as send:
            msg_ai.handle_ai_query(update, mock.MagicMock())
        send.assert_called_once()
        ai = health_beat.snapshot()["ai"]
        self.assertEqual((ai["busy_n"], ai["busy_since"]), (0, 0.0))
        self.assertGreaterEqual(ai["last_ok"], self.now - 1)


class DigestTests(_Tmp):
    def test_the_night_of_27_12_is_silent(self):
        """9 сбоев ночью, потом модель весь день отвечала: в сводке ни слова."""
        self.fail_at(*(17 * 3600 - 10 * i for i in range(9)))
        self.ok_at(3 * 3600)
        broken, upto, quiet = eq.errors_part(self.now)
        self.assertEqual(broken, [])
        self.assertTrue(upto)
        self.assertEqual(quiet, [("ai", "ИИ-модель не ответила (шлюз)", 9)])

    def test_many_failures_that_passed_are_for_information_only(self):
        self.fail_at(*(17 * 3600 - 10 * i for i in range(12)))
        self.ok_at(3 * 3600)
        need, broken, week, *_ = self.collect()
        self.assertEqual([b for b in broken if b["key"] == "ai"], [])
        line = next(i for i in week if i["key"] == "ai")
        self.assertEqual(line["kind"], "info")
        self.assertIn("×12", line["text"])
        self.assertIn("прошло само", line["text"])
        self.assertNotIn("не было", line["text"])
        text = eq.render(need, broken, week, datetime.utcnow())
        self.assertIn("Для сведения", text)
        self.assertNotIn("Сломано", text)

    def test_no_answer_after_the_last_failure_is_broken(self):
        self.fail_at(5 * 3600, 3 * 3600)
        self.ok_at(4 * 3600)   # ответ между сбоями — не «прошло»
        broken, _, quiet = eq.errors_part(self.now)
        self.assertEqual([b["kind"] for b in broken], ["broken"])
        self.assertIn("удачных ответов не было", broken[0]["text"])
        self.assertIn("последний удачный ответ модели", broken[0]["text"])
        self.assertEqual(quiet, [])

    def test_never_answered_does_not_invent_a_last_answer(self):
        self.fail_at(5 * 3600)
        broken, _, _ = eq.errors_part(self.now)
        self.assertIn("удачных ответов не было", broken[0]["text"])
        self.assertNotIn("последний удачный", broken[0]["text"])

    def test_one_night_is_one_case_for_the_surge_counter(self):
        """Иначе следующим вечером «участились сбои — 9 за 7 дней» попало бы в «Сломано»."""
        from user_handlers import housing_monitor
        with mock.patch.object(housing_monitor, "ADMIN_ID", 42), \
                mock.patch.object(eq, "collect", return_value=([], [], [], 0.0, [("ai", "ИИ", 9)], [])):
            eq.daily_job(SimpleNamespace(bot=mock.MagicMock(), job_queue=None))
        rows = [r for r in eq._read_log() if r["source"] == "ai"]
        self.assertEqual([(r["n"], r["events"]) for r in rows], [(1, 9)])
        self.assertEqual(eq.surge_lines(time.time() + 1), [])

    def collect(self):
        until = datetime.utcnow()
        with mock.patch.object(eq, "leave_part", return_value=([], [])), \
                mock.patch.object(eq, "weekly_due", return_value=False), \
                mock.patch("user_jobs.kleinanzeigen_block.summary_lines", return_value=[]), \
                mock.patch("user_handlers.kb_auto.digest_item", return_value=None), \
                mock.patch("user_handlers.pay_autocheck.digest_item", return_value=None):
            return eq.collect(mock.MagicMock(), until - timedelta(days=1), until, self.now)


class WeeklyTests(_Tmp):
    def test_survey_is_told_in_its_own_words(self):
        for code in ("mismatch", "few", "few", "hard:late"):
            eq.info_instead_of_message("survey", "Опрос", code=code, negative=True)
        line = eq._survey_line(self.now - 60, self.now + 60)
        self.assertEqual(line, "📝 Опрос: ответов 4: мало квартир 2, неудобно или непонятно 1, не те квартиры 1")
        self.assertEqual(eq._survey_line(self.now - 120, self.now - 60), "")

    def test_who_came_back_is_not_counted_as_blocked(self):
        def ev(uid, kind):
            return {"user_id": uid, "kind": kind, "had_filters": True}
        evs = [ev(1, "blocked"), ev(1, "unblocked"), ev(2, "blocked"), ev(2, "unblocked"), ev(2, "blocked")]
        with mock.patch("user_handlers.housing_leave.events", return_value=evs):
            text = "\n".join(i["text"] for i in eq.weekly_part(datetime.utcnow()))
        self.assertIn("Заблокировали бота 1, из них с фильтрами 1", text)

    def faq_run(self, weeks_ago, source="faq:learn", **extra):
        with mock.patch.object(eq, "_now", return_value=self.now - weeks_ago * 7 * 86400):
            eq.info_instead_of_message(source, "faq", **extra)

    def test_a_week_without_the_model_is_not_an_empty_week(self):
        self.faq_run(3, added=0, failed=0)
        self.faq_run(2, added=0, failed=0)
        self.faq_run(1, added=0, failed=53)
        self.assertFalse(eq.faq_stale(self.now))
        self.faq_run(0, added=0, failed=0)
        self.assertTrue(eq.faq_stale(self.now))

    def test_the_nightly_pick_up_counts_as_replenished(self):
        for week in (3, 2, 1):
            self.faq_run(week, added=0, failed=0)
        self.assertTrue(eq.faq_stale(self.now))
        self.faq_run(0.5, source="faq:catchup", added=2, failed=0)
        self.assertFalse(eq.faq_stale(self.now))


class ScheduleTests(unittest.TestCase):
    def test_robot_uses_only_pytz_timezones(self):
        """The scheduler accepts pytz only: datetime.timezone.utc stopped the bot at start on 27.12.2026."""
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "robot.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotRegex(source, r"datetime\.time\([^)]*datetime\.timezone")
        self.assertIn("run_faq_learn_missed, time=datetime.time(3, 30, tzinfo=pytz.utc)", source)


class RetryAfterTests(unittest.TestCase):
    def test_how_long_the_gateway_asked_to_wait(self):
        for body, seconds in ((BUSY, 37), ("(reset after 1m 20s)", 80), ("reset after 2h", 7200),
                              ("reset after 1m30s", 90), ("rate limited", None)):
            self.assertEqual(msg_ai._retry_after(answer(status=429, body=body)), seconds, body)

    def test_header_is_used_when_the_text_is_silent(self):
        self.assertEqual(msg_ai._retry_after(answer(status=429, body="{}", headers={"Retry-After": "12"})), 12)
        self.assertIsNone(msg_ai._retry_after(answer(status=429, body="{}", headers={"Retry-After": "Wed, 21 Oct"})))


ENTRY = "ENTRY_START\nKEYWORDS: {0}1, {0}2\nANSWER: Корисна відповідь про {0}, телефон у чаті\nDATE: 2026-12-20\nENTRY_END"


class FaqLearnTests(_Tmp):
    def setUp(self):
        super().setUp()
        self.patch(faq_learn, "FAQ_PATH", self.path("faq.json"))
        self.patch(faq_learn, "MISSED_PATH", self.path("missed.json"))
        self.patch(faq_learn, "ADMIN_ID", 42)
        self.patch(faq_learn, "CATEGORIES", [{"name": n, "search": [n]} for n in ("a", "b", "c", "d", "e")])
        self.patch(msg_ai, "AI_MODEL", "main")
        self.patch(msg_ai, "FAST_AI_MODEL", "spare")
        session = mock.MagicMock()
        session.query.return_value.filter.return_value.all.return_value = [SimpleNamespace(id=1)]
        self.patch(faq_learn, "DBSession", lambda: session)
        self.patch(faq_learn, "_fetch_category_messages", lambda s, ids, kw, *_: [f"[2026-12-20] @x: {kw[0]}"])
        self.clock = [1000.0]
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            self.clock[0] += seconds
        self.patch(faq_learn, "time", SimpleNamespace(time=lambda: self.clock[0], sleep=sleep))
        self.asked = []
        self.context = SimpleNamespace(bot=mock.MagicMock())

    def gateway(self, reply):
        """reply(model, категория) -> Response или исключение."""
        def post(url, json=None, **_):
            category = json["messages"][0]["content"].split('Тема: "')[1][0]
            self.asked.append((json["model"], category))
            result = reply(json["model"], category)
            if isinstance(result, Exception):
                raise result
            return result
        return mock.patch.object(msg_ai.requests, "post", side_effect=post)

    def missed(self):
        return faq_learn._load_missed()

    def faq(self):
        return [e["keywords"][0] for e in faq_learn._load_json(faq_learn.FAQ_PATH, [])]

    def waits(self):
        return [s for s in self.slept if s != faq_learn.SLEEP_BETWEEN]

    def test_429_waits_as_told_and_asks_the_main_model_again(self):
        replies = iter([answer(status=429, body=BUSY)])
        with self.gateway(lambda m, c: next(replies, answer(ENTRY.format(c)))):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.waits(), [38])
        self.assertEqual(self.asked[:3], [("main", "a"), ("main", "a"), ("main", "b")])
        self.assertEqual(self.faq(), ["a1", "b1", "c1", "d1", "e1"])
        self.assertEqual(self.missed(), [])
        self.assertEqual(admin_digest.pending(), [])   # сбоя для сводки не было

    def test_still_busy_after_the_wait_means_the_spare_model_without_new_waits(self):
        with self.gateway(lambda m, c: answer(ENTRY.format(c)) if m == "spare" else answer(status=429, body=BUSY)):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.waits(), [38])           # одна пауза на весь прогон, не на каждую категорию
        self.assertEqual(self.asked[:4], [("main", "a"), ("main", "a"), ("spare", "a"), ("spare", "b")])
        self.assertEqual(len(self.faq()), 5)
        self.assertEqual(admin_digest.pending(), [])

    def test_a_wait_over_two_minutes_goes_straight_to_the_spare_model(self):
        busy = answer(status=429, body="reset after 45m")
        with self.gateway(lambda m, c: answer(ENTRY.format(c)) if m == "spare" else busy):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.waits(), [])
        self.assertEqual([a for a in self.asked if a[0] == "main"], [("main", "a")])
        self.assertEqual(len(self.faq()), 5)

    def test_unknown_wait_is_half_a_minute(self):
        replies = iter([answer(status=429, body="{}")])
        with self.gateway(lambda m, c: next(replies, answer("NONE"))):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.waits(), [31])

    def test_timeout_and_empty_reply_go_to_the_spare_model(self):
        main = {"a": requests.Timeout(), "b": answer("")}
        with self.gateway(lambda m, c: main.get(c, answer("NONE")) if m == "main" else answer(ENTRY.format(c))):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.faq(), ["a1", "b1"])
        self.assertEqual(self.waits(), [])
        self.assertEqual(admin_digest.pending(), [])

    def test_only_when_nobody_answers_it_is_a_failure_and_the_category_waits_for_the_next_night(self):
        with self.gateway(lambda m, c: requests.Timeout() if c == "b" else answer(ENTRY.format(c))):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.missed(), ["b"])
        self.assertEqual(self.faq(), ["a1", "c1", "d1", "e1"])
        self.assertEqual([e["source"] for e in admin_digest.pending()], ["ai:call"])
        self.assertIn("timeout, spare: timeout", admin_digest.pending()[0]["detail"])

        self.asked.clear()
        with self.gateway(lambda m, c: answer(ENTRY.format(c))):
            self.run_missed_now()
        self.assertEqual(self.asked, [("main", "b")])
        self.assertEqual(self.missed(), [])
        self.assertIn("b1", self.faq())
        self.assertEqual([(r["source"], r["added"], r["failed"]) for r in eq._read_log()],
                         [("faq:learn", 4, 1), ("faq:catchup", 1, 0)])
        self.context.bot.send_message.assert_not_called()

    def run_missed_now(self):
        """run_faq_learn_missed, но поток выполняется сразу."""
        class Now:
            def __init__(self, target, args, **_):
                self.start = lambda: target(*args)
        with mock.patch.object(faq_learn.threading, "Thread", Now):
            faq_learn.run_faq_learn_missed(self.context)

    def test_dead_gateway_is_left_alone_after_three_tries(self):
        with self.gateway(lambda m, c: requests.ConnectionError()):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual({c for _, c in self.asked}, {"a", "b", "c"})
        self.assertEqual(self.missed(), ["a", "b", "c", "d", "e"])
        self.assertEqual(len(admin_digest.pending()), 3)

    def test_a_run_cut_in_the_middle_is_repeated_whole(self):
        def crash(model, category):
            if category == "c":
                raise SystemExit   # перезапуск контейнера: до сохранения дело не дошло
            return answer(ENTRY.format(category))
        with self.gateway(crash), self.assertRaises(SystemExit):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.missed(), ["a", "b", "c", "d", "e"])
        self.assertFalse(faq_learn._run_lock.locked())

    def test_nothing_missed_starts_nothing(self):
        with mock.patch.object(faq_learn.threading, "Thread") as thread:
            faq_learn.run_faq_learn_missed(self.context)
        thread.assert_not_called()

    def test_two_runs_do_not_overlap(self):
        with faq_learn._run_lock, self.gateway(lambda m, c: answer("NONE")):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.asked, [])

    def test_faq_edited_during_the_run_is_not_overwritten(self):
        def edit(model, category):
            faq_learn._save_json(faq_learn.FAQ_PATH, [{"keywords": ["ручна"], "answer": "Ручний запис"}])
            return answer(ENTRY.format(category))
        with self.gateway(edit):
            faq_learn._faq_learn_worker(self.context)
        self.assertEqual(self.faq(), ["ручна", "a1", "b1", "c1", "d1", "e1"])


if __name__ == "__main__":
    unittest.main()
