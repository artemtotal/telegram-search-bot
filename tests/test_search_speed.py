import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from user_handlers import search_speed


class LocalTermsTests(unittest.TestCase):
    def test_simple_question_gets_terms_with_synonyms(self):
        terms = search_speed.local_terms("Підкажіть хорошого стоматолога")
        self.assertIsNotNone(terms)
        self.assertIn("стоматолог", terms)
        self.assertIn("zahnarzt", terms)

    def test_russian_and_german_forms(self):
        self.assertIn("zahnarzt", search_speed.local_terms("нужен зубной врач"))
        self.assertIn("friseur", search_speed.local_terms("парикмахера в потсдаме"))

    def test_stem_cut_keeps_four_letters(self):
        self.assertEqual(search_speed.stem_word("стоматологи"), "стоматолог")
        self.assertEqual(search_speed.stem_word("кіт"), "кіт")
        self.assertGreaterEqual(len(search_speed.stem_word("ремонту")), 4)

    def test_long_question_goes_to_model(self):
        self.assertIsNone(search_speed.local_terms(
            "знає хтось хорошого стоматолога дитячого недорого біля центру"))

    def test_unknown_word_goes_to_model_by_default(self):
        self.assertIsNone(search_speed.local_terms("маникюр"))

    def test_unknown_word_allowed_when_setting_off(self):
        with patch.dict(os.environ, {"PB_LOCAL_TERMS_NEED_SYNONYM": "0"}):
            terms = search_speed.local_terms("маникюр")
        self.assertEqual(terms[0], "маникюр")

    def test_can_be_switched_off(self):
        with patch.dict(os.environ, {"PB_LOCAL_TERMS": "0"}):
            self.assertIsNone(search_speed.local_terms("стоматолог"))

    def test_only_stop_words_goes_to_model(self):
        self.assertIsNone(search_speed.local_terms("хто знає"))

    def test_max_words_setting(self):
        with patch.dict(os.environ, {"PB_LOCAL_TERMS_MAX_WORDS": "1"}):
            self.assertIsNone(search_speed.local_terms("стоматолог дитячий"))


class RunParallelTests(unittest.TestCase):
    def test_tasks_overlap(self):
        def slow(name):
            def fn():
                time.sleep(0.4)
                return name
            return fn
        t0 = time.monotonic()
        result = search_speed.run_parallel({"a": slow("A"), "b": slow("B")}, parallel=True)
        elapsed = time.monotonic() - t0
        self.assertEqual(result, {"a": "A", "b": "B"})
        self.assertLess(elapsed, 0.7)

    def test_sequential_mode_and_env_switch(self):
        threads = set()

        def fn():
            threads.add(threading.get_ident())
            return 1
        with patch.dict(os.environ, {"PB_PARALLEL": "0"}):
            search_speed.run_parallel({"a": fn, "b": fn})
        self.assertEqual(threads, {threading.get_ident()})

    def test_failed_task_gives_none_and_others_survive(self):
        def bad():
            raise RuntimeError("boom")
        result = search_speed.run_parallel({"bad": bad, "ok": lambda: 5})
        self.assertIsNone(result["bad"])
        self.assertEqual(result["ok"], 5)


class TypingKeeperTests(unittest.TestCase):
    def test_sends_at_once_and_repeats_then_stops(self):
        calls = []
        keeper = search_speed.TypingKeeper(lambda: calls.append(time.monotonic()), interval=0.05).start()
        time.sleep(0.28)
        keeper.stop()
        count = len(calls)
        self.assertGreaterEqual(count, 3)
        time.sleep(0.2)
        self.assertLessEqual(len(calls) - count, 1)

    def test_send_error_does_not_stop_loop(self):
        calls = []

        def send():
            calls.append(1)
            raise RuntimeError("network")
        keeper = search_speed.TypingKeeper(send, interval=0.03).start()
        time.sleep(0.15)
        keeper.stop()
        self.assertGreaterEqual(len(calls), 2)

    def test_max_seconds_safety(self):
        calls = []
        search_speed.TypingKeeper(lambda: calls.append(1), interval=0.02, max_seconds=0.1).start()
        time.sleep(0.35)
        count = len(calls)
        time.sleep(0.1)
        self.assertEqual(len(calls), count)


class TimingsTests(unittest.TestCase):
    def test_line_has_steps_and_total(self):
        t = search_speed.Timings()
        with t.step("terms"):
            time.sleep(0.01)
        t.add("answer", 1.5)
        t.note("model", "x")
        line = t.line("вопрос", "kb")
        for part in ("SPEED", "path=kb", "total=", "terms=", "answer=1.50s", "model=x", "вопрос"):
            self.assertIn(part, line)


try:
    from user_handlers import msg_ai
except ImportError as exc:  # fastembed is not in the CI environment
    msg_ai = None
    _IMPORT_ERROR = str(exc)


@unittest.skipIf(msg_ai is None, "msg_ai needs optional dependencies")
class LlmSearchTermsTests(unittest.TestCase):
    def test_simple_question_does_not_call_model(self):
        with patch.object(msg_ai, "_call_ai", side_effect=AssertionError("model called")):
            terms = msg_ai._llm_search_terms("стоматолог")
        self.assertIn("zahnarzt", terms)

    def test_complex_question_calls_model(self):
        with patch.object(msg_ai, "_call_ai", return_value='["umzug", "грузчик"]') as call:
            terms = msg_ai._llm_search_terms("знає хтось де замовити перевезення меблів на вихідні")
        self.assertTrue(call.called)
        self.assertEqual(terms, ["umzug", "грузчик"])

    def test_switched_off_calls_model(self):
        with patch.dict(os.environ, {"PB_LOCAL_TERMS": "0"}), \
                patch.object(msg_ai, "_call_ai", return_value='["zahnarzt"]') as call:
            msg_ai._llm_search_terms("стоматолог")
        self.assertTrue(call.called)

    def test_expand_keywords_still_uses_shared_table(self):
        self.assertIn("zahnarzt", msg_ai._expand_keywords("стоматолог"))


try:
    from user_handlers import kb_search
except ImportError as exc:
    kb_search = None


@unittest.skipIf(kb_search is None, "kb_search needs optional dependencies")
class KbRetrieveParallelTests(unittest.TestCase):
    def test_terms_and_vector_run_together(self):
        class Store:
            def execute(self, *a, **k):
                class R(list):
                    def fetchall(self_inner):
                        return []
                return R()

            def close(self):
                pass

        def slow_terms(query):
            time.sleep(0.4)
            return ["umzug"]

        def slow_vector(query):
            time.sleep(0.4)
            return [1, 2]

        timings = search_speed.Timings()
        with patch.object(kb_search, "_search_terms", slow_terms), \
                patch.object(kb_search, "_vector_ids", slow_vector), \
                patch.object(kb_search, "_store", lambda: Store()), \
                patch.object(kb_search.kb, "get_meta", lambda *a, **k: "0"), \
                patch.object(kb_search, "_fresh_messages", lambda m, c, exclude_msg_id=None: []):
            t0 = time.monotonic()
            cards, raw = kb_search.retrieve("перевезення меблів", timings)
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.7)
        self.assertEqual(cards, [])
        self.assertIn("terms=", timings.line())
        self.assertIn("kb_vector=", timings.line())


if __name__ == "__main__":
    unittest.main()
