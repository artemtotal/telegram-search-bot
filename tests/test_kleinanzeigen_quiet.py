"""Kleinanzeigen у зведенні 21:00 (23.12.2026): шум мовчить, справжня біда — ні."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from user_jobs import kleinanzeigen_block as kb

BASE = 20 * 60


def resp(code):
    return SimpleNamespace(status_code=code)


class KleinanzeigenQuietTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.events_path = os.path.join(self.tmp.name, 'ka.jsonl')
        self.quiet_path = os.path.join(self.tmp.name, 'quiet.jsonl')
        env = mock.patch.dict(os.environ, {'KLEINANZEIGEN_EVENTS_PATH': self.events_path,
                                           'QUIET_LOG_PATH': self.quiet_path, 'QUIET_RULES': '1'})
        env.start()
        self.addCleanup(env.stop)
        kb.reset()
        self.addCleanup(kb.reset)
        sleep = mock.patch('user_jobs.kleinanzeigen_block.time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)

    def _run(self, answers, proxy='socks5h://x:1080', calls=1):
        kb.begin_run()
        with mock.patch.object(kb, 'PROXY', proxy), mock.patch('requests.get', side_effect=answers):
            for _ in range(calls):
                kb.get('u', timeout=1)
        kb.end_run(True, BASE)

    def _lines(self):
        until = datetime.now(timezone.utc) + timedelta(seconds=1)
        return kb.summary_lines(until - timedelta(days=1), until, BASE)

    # --- шум мовчить -------------------------------------------------------------------------------
    def test_one_refusal_that_the_proxy_got_through_is_silent(self):
        """23.12: одна відмова, крок підріс до 40 хв, проксі пройшов — рядка немає."""
        self._run([resp(403), resp(403), resp(200)])
        self.assertEqual(kb.interval_minutes(BASE), 40)
        self.assertEqual(self._lines(), [])

    def test_a_silent_day_goes_to_the_quiet_log_once(self):
        self._run([resp(403), resp(200)])
        self.assertEqual(self._lines(), [])
        self.assertEqual(self._lines(), [])   # друге зведення за той самий день не дублює запис
        with open(self.quiet_path, encoding='utf-8') as fh:
            rows = [json.loads(line) for line in fh]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source'], 'kleinanzeigen')
        self.assertEqual(rows[0]['kind'], 'healed')

    def test_five_refusals_without_other_trouble_are_still_silent(self):
        for _ in range(5):
            kb._event('blocked')
        self.assertEqual(self._lines(), [])

    # --- справжня біда не мовчить ------------------------------------------------------------------
    def test_proxy_failure_is_reported(self):
        self._run([resp(403), resp(403), resp(403)])
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('через прокси ПК не прошло 1', lines[0])

    def test_more_than_five_refusals_are_reported(self):
        for _ in range(6):
            kb._event('blocked')
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('отказов за сутки 6', lines[0])

    def test_step_at_its_maximum_is_reported(self):
        kb._state['level'] = kb.MAX_LEVEL
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('шаг обхода на максимуме', lines[0])
        self.assertIn('шаг сейчас 60 мин', lines[0])

    def test_no_successful_run_for_two_hours_is_reported(self):
        start = datetime.now(timezone.utc) - timedelta(hours=3)
        kb.begin_run(start)
        kb.end_run(False, BASE, start)
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('удачного обхода нет с', lines[0])

    def test_failing_for_less_than_two_hours_is_silent(self):
        start = datetime.now(timezone.utc) - timedelta(minutes=50)
        kb.begin_run(start)
        kb.end_run(False, BASE, start)
        self.assertEqual(self._lines(), [])

    def test_threshold_is_a_setting(self):
        with mock.patch.object(kb, 'QUIET_MAX_BLOCKS', 1):
            kb._event('blocked')
            kb._event('blocked')
            self.assertEqual(len(self._lines()), 1)

    # --- події переживають перезапуск ----------------------------------------------------------------
    def test_events_survive_a_restart(self):
        kb._event('blocked')
        kb._event('proxy_failed')
        kb.reset(reload=True)          # як після перезапуску контейнера: у пам'яті порожньо
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('через прокси ПК не прошло 1', lines[0])

    def test_old_events_are_dropped_from_the_file(self):
        old = (datetime.now(timezone.utc) - timedelta(days=9)).timestamp()
        with open(self.events_path, 'w', encoding='utf-8') as fh:
            fh.write(json.dumps({'ts': old, 'kind': 'blocked'}) + '\n')
            fh.write('not json\n')
        kb.reset(reload=True)
        kb._event('blocked')
        with open(self.events_path, encoding='utf-8') as fh:
            rows = [json.loads(line) for line in fh]
        self.assertEqual(len(rows), 1)

    def test_quiet_rules_off_gives_the_old_line(self):
        with mock.patch.dict(os.environ, {'QUIET_RULES': '0'}):
            self._run([resp(403), resp(200)])
            lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn('відмов 403/429', lines[0])


if __name__ == '__main__':
    unittest.main()
