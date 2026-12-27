"""Правила тишины сводки 21:00 и общий ящик (23.12.2026): шум молчит, настоящая беда не молчит."""

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
from database import Base, HousingAccessUser, HousingFilterEvent, HousingLeaveEvent, SlowSearch
from user_jobs import admin_digest, digest_inbox, evening_quiet as eq

DAY = 86400


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctl = os.path.join(self.tmp.name, 'ctl')
        self.out = os.path.join(self.tmp.name, 'inbox')
        os.makedirs(self.ctl)
        env = mock.patch.dict(os.environ, {
            'QUIET_RULES': '1',
            'QUIET_LOG_PATH': os.path.join(self.tmp.name, 'quiet.jsonl'),
            'ADMIN_DIGEST_PATH': os.path.join(self.tmp.name, 'alerts.jsonl'),
            'KLEINANZEIGEN_EVENTS_PATH': os.path.join(self.tmp.name, 'ka.jsonl'),
            'AI_OK_PATH': os.path.join(self.tmp.name, 'ai_ok.json'),
            'DIGEST_CTL_DIR': self.ctl,
            'DIGEST_OUT_DIR': '',
        })
        env.start()
        self.addCleanup(env.stop)

    def quiet_rows(self):
        try:
            with open(os.environ['QUIET_LOG_PATH'], encoding='utf-8') as fh:
                return [json.loads(line) for line in fh]
        except FileNotFoundError:
            return []

    def queue(self, source, text, ts, kind='error', keep_body=False):
        with mock.patch.object(admin_digest, '_now', return_value=ts):
            admin_digest.queue(source, text, kind=kind, keep_body=keep_body)


class ErrorsPartTests(_Tmp):
    def setUp(self):
        super().setUp()
        self.failing = {}
        p = mock.patch.object(admin_digest, '_still_failing', side_effect=lambda s: self.failing.get(s))
        p.start()
        self.addCleanup(p.stop)
        self.now = time.time()

    def test_already_passed_is_silent_but_logged(self):
        self.queue('immoscout:fetch', '⚠️ ImmoScout24: сбой\nПричина: 504', self.now - 3600)
        self.failing['immoscout:fetch'] = False
        broken, upto, quiet = eq.errors_part(self.now)
        self.assertEqual(broken, [])
        self.assertTrue(upto)
        self.assertEqual(quiet, [('immoscout:fetch', 'ImmoScout24: сбой', 1)])

    def test_still_failing_is_one_line_with_since(self):
        for ts in (self.now - 7200, self.now - 3600):
            self.queue('vonovia:fetch', '⚠️ Vonovia: сбой\nПричина: 500', ts)
        self.failing['vonovia:fetch'] = True
        broken, _, quiet = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)
        self.assertIn('Vonovia: сбой ×2 · с ', broken[0]['text'])
        self.assertIn('Причина: 500', broken[0]['text'])
        self.assertEqual(quiet, [])

    def test_a_few_ai_failures_are_silent_while_the_model_answers(self):
        for i in range(3):
            self.queue('ai:call', '🟡 ИИ-модель не ответила (шлюз)\nПричина: 502', self.now - 600 * (i + 1), kind='warn')
        with mock.patch.object(eq, '_ai_last_ok', return_value=self.now - 600):
            broken, _, quiet = eq.errors_part(self.now)
        self.assertEqual(broken, [])
        self.assertEqual(quiet[0][0], 'ai')
        self.assertEqual(quiet[0][2], 3)

    def test_ten_ai_failures_without_a_later_answer_are_broken(self):
        for i in range(10):
            self.queue('ai:chain' if i % 2 else 'ai:call', '🟡 ИИ не ответил', self.now - 60 * (i + 1), kind='warn')
        with mock.patch.object(eq, '_ai_last_ok', return_value=self.now - 60):
            broken, _, _ = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)
        self.assertIn('×10', broken[0]['text'])

    def test_one_ai_failure_with_no_good_answer_for_hours_is_broken(self):
        self.queue('ai:call', '🟡 ИИ-модель не ответила', self.now - 60, kind='warn')
        with mock.patch.object(eq, '_ai_last_ok', return_value=self.now - 3 * 3600):
            broken, _, _ = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)
        self.assertIn('последний удачный ответ', broken[0]['text'])
        self.assertIn('удачных ответов не было', broken[0]['text'])

    def test_send_audit_is_one_short_line_with_one_link(self):
        body = ('🩺 <b>Самоперевірка відправок за добу</b>\nПідозрілих квартир: <b>4</b>, відправок: <b>90</b>.\n'
                '• IS24: <a href="https://example.org/1">Wohnung</a> — ціна\n• IS24: <a href="https://example.org/2">x</a>')
        self.queue('send_audit', body, self.now - 60, kind='warn', keep_body=True)
        broken, _, _ = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)
        self.assertIn('подозрительных объявлений 4', broken[0]['text'])
        self.assertIn('https://example.org/1', broken[0]['text'])
        self.assertNotIn('example.org/2', broken[0]['text'])

    def test_unknown_source_is_not_hidden(self):
        self.queue('coop:stale', '⚠️ Кооператив: страница не открывается', self.now - 60)
        broken, _, _ = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)


class SurgeTests(_Tmp):
    def _healed(self, source, ts, n=1):
        with mock.patch.object(eq, '_now', return_value=ts):
            eq.note(source, 'healed', source, n)

    def test_rare_self_healing_stays_silent(self):
        now = time.time()
        for i in range(4):
            self._healed('immoscout:fetch', now - DAY * i)
        self.assertEqual(eq.surge_lines(now), [])

    def test_five_in_a_week_with_no_history_is_reported_once(self):
        now = time.time()
        for i in range(5):
            self._healed('kleinanzeigen', now - DAY * i)
        lines = eq.surge_lines(now)
        self.assertEqual(len(lines), 1)
        self.assertIn('Участились', lines[0]['text'])
        eq.mark_surge_reported(lines, now)
        self.assertEqual(eq.surge_lines(now + 3600), [])          # в ближайшие 7 дней не повторяется

    def test_usual_level_is_not_a_surge(self):
        now = time.time()
        for week in range(1, 5):                                    # 4 недели по 4 события — обычный фон
            for i in range(4):
                self._healed('ai', now - week * 7 * DAY - DAY * i - 3600)
        for i in range(6):                                          # 6 за неделю < 3 × 4
            self._healed('ai', now - DAY * i)
        self.assertEqual(eq.surge_lines(now), [])

    def test_three_times_the_usual_is_reported(self):
        now = time.time()
        for week in range(1, 5):
            for i in range(2):
                self._healed('ai', now - week * 7 * DAY - DAY * i - 3600)
        for i in range(6):                                          # 6 ≥ 3 × 2 и ≥ 5
            self._healed('ai', now - DAY * i)
        self.assertEqual(len(eq.surge_lines(now)), 1)

    def test_info_does_not_count_as_failure(self):
        now = time.time()
        for i in range(9):
            with mock.patch.object(eq, '_now', return_value=now - i * 3600):
                eq.info_instead_of_message('booking', 'Запись через бота')
        self.assertEqual(eq.surge_lines(now), [])


class InfoAndFaqTests(_Tmp):
    def test_info_is_logged_instead_of_sent(self):
        self.assertTrue(eq.info_instead_of_message('survey', 'Опрос: price', code='price', negative=True))
        self.assertEqual(self.quiet_rows()[0]['negative'], True)

    def test_quiet_rules_off_sends_as_before(self):
        with mock.patch.dict(os.environ, {'QUIET_RULES': '0'}):
            self.assertFalse(eq.info_instead_of_message('booking', 'x'))
        self.assertEqual(self.quiet_rows(), [])

    def test_faq_stale_after_three_empty_weeks_only(self):
        now = time.time()
        for i, added in enumerate((4, 0, 0)):
            with mock.patch.object(eq, '_now', return_value=now - (3 - i) * 7 * DAY):
                eq.info_instead_of_message('faq:learn', 'faq', added=added)
        self.assertFalse(eq.faq_stale(now))
        with mock.patch.object(eq, '_now', return_value=now):
            eq.info_instead_of_message('faq:learn', 'faq', added=0)
        self.assertTrue(eq.faq_stale(now))


class DbTests(_Tmp):
    def setUp(self):
        super().setUp()
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        p = mock.patch.object(database, 'DBSession', sessionmaker(bind=self.engine))
        p.start()
        self.addCleanup(p.stop)
        from user_handlers import housing_leave
        p2 = mock.patch.object(housing_leave, 'DBSession', database.DBSession)
        p2.start()
        self.addCleanup(p2.stop)
        self.bot = mock.MagicMock()
        self.bot.get_chat.side_effect = lambda uid: SimpleNamespace(first_name=f'U{uid}', last_name='', username=None)
        self.name = lambda chat: chat.first_name
        self.now = datetime.utcnow()

    def add(self, *rows):
        s = database.DBSession()
        s.add_all(rows)
        s.commit()
        s.close()

    def leave(self, uid, kind, ago_hours=1, had_filters=True):
        self.add(HousingLeaveEvent(user_id=uid, kind=kind, had_filters=had_filters,
                                   created_at=self.now - timedelta(hours=ago_hours)))

    def test_ordinary_block_is_silent(self):
        self.leave(1, 'blocked')
        need, broken = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual((need, broken), ([], []))

    def test_paid_subscriber_block_needs_you(self):
        self.add(HousingAccessUser(user_id=7, display_name='', active=True, is_trial=False,
                                   expires_at=self.now + timedelta(days=20), created_at=self.now, updated_at=self.now))
        self.leave(7, 'blocked')
        need, _ = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual(len(need), 1)
        self.assertIn('платный подписчик', need[0]['text'])

    def test_expired_or_trial_access_is_not_paid(self):
        self.add(HousingAccessUser(user_id=8, display_name='', active=True, is_trial=True,
                                   expires_at=self.now + timedelta(days=2), created_at=self.now, updated_at=self.now),
                 HousingAccessUser(user_id=9, display_name='', active=True, is_trial=False,
                                   expires_at=self.now - timedelta(days=2), created_at=self.now, updated_at=self.now))
        self.leave(8, 'blocked')
        self.leave(9, 'blocked')
        need, _ = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual(need, [])

    def test_block_spike_is_broken(self):
        for uid in range(10, 15):
            self.leave(uid, 'blocked')
        _, broken = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual(len(broken), 1)
        self.assertIn('за сутки: 5', broken[0]['text'])

    def test_usual_many_blocks_are_not_a_spike(self):
        for d in range(1, 28):                          # фон: 2 в день
            for uid in (100 + d * 2, 101 + d * 2):
                self.leave(uid, 'blocked', ago_hours=24 * d + 2)
        for uid in range(10, 15):                       # 5 < 3 × 2
            self.leave(uid, 'blocked')
        _, broken = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual(broken, [])

    def test_access_section_is_kept(self):
        self.leave(5, 'access_expired', had_filters=False)
        need, _ = eq.leave_part(self.bot, self.now - timedelta(days=1), self.now, self.name)
        self.assertEqual(len(need), 1)
        self.assertIn('Доступ', need[0]['text'])

    def test_weekly_block_counts(self):
        for edited in (False, False, True):
            self.add(HousingFilterEvent(user_id=1, edited=edited, sources='x', total_hits=3, thin=False,
                                        created_at=self.now - timedelta(days=2)))
        self.leave(3, 'blocked', ago_hours=30)
        week = eq.weekly_part(self.now)
        texts = '\n'.join(i['text'] for i in week)
        self.assertIn('+2 новых, 1 изменено', texts)
        self.assertIn('Заблокировали бота 1, из них с фильтрами 1', texts)
        self.assertTrue(all(i['kind'] == 'week' for i in week))

    def test_slow_searches_few_are_silent_many_or_cut_are_not(self):
        until = self.now + timedelta(minutes=1)
        self.add(*[SlowSearch(query='q', seconds=60, created_at=self.now) for _ in range(2)])
        self.assertFalse(eq.slow_is_broken(self.now - timedelta(days=1), until))
        self.add(SlowSearch(query='q', seconds=None, created_at=self.now))
        self.assertTrue(eq.slow_is_broken(self.now - timedelta(days=1), until))

    def test_five_slow_searches_are_broken(self):
        until = self.now + timedelta(minutes=1)
        self.add(*[SlowSearch(query='q', seconds=50, created_at=self.now) for _ in range(5)])
        self.assertTrue(eq.slow_is_broken(self.now - timedelta(days=1), until))


class DailyJobTests(_Tmp):
    """Отправка: тихий день молчит; режимы общей сводки; копилка чистится только после доставки."""

    def setUp(self):
        super().setUp()
        from user_handlers import housing_monitor
        p = mock.patch.object(housing_monitor, 'ADMIN_ID', 42)
        p.start()
        self.addCleanup(p.stop)
        self.bot = mock.MagicMock()
        self.ctx = SimpleNamespace(bot=self.bot, job_queue=mock.MagicMock())
        self.broken = [{'key': 'vonovia:fetch', 'kind': 'broken', 'text': '⚠️ Vonovia: сбой · с 22.12 10:00'}]

    def run_job(self, need=(), broken=(), upto=0.0, quiet=()):
        with mock.patch.object(eq, 'collect', return_value=(list(need), list(broken), [], upto, list(quiet), [])):
            eq.daily_job(self.ctx)

    def set_mode(self, mode, heartbeat_age_h=None):
        with open(os.path.join(self.ctl, 'mode'), 'w', encoding='utf-8') as fh:
            fh.write(mode + '\n')
        if heartbeat_age_h is not None:
            with open(os.path.join(self.ctl, 'heartbeat.json'), 'w', encoding='utf-8') as fh:
                json.dump({'ts': time.time() - heartbeat_age_h * 3600}, fh)

    def inbox(self):
        with open(os.path.join(self.out, 'items.jsonl'), encoding='utf-8') as fh:
            return [json.loads(line) for line in fh]

    def test_quiet_day_sends_nothing_and_logs_the_healed(self):
        self.run_job(quiet=[('immoscout:fetch', 'ImmoScout24: сбой', 2)])
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.quiet_rows()[0]['n'], 2)
        self.assertTrue(admin_digest.last_ok_until())

    def test_broken_is_sent_with_its_heading(self):
        self.run_job(broken=self.broken)
        self.bot.send_message.assert_called_once()
        text = self.bot.send_message.call_args.kwargs['text']
        self.assertIn('Сломано: 1', text)
        self.assertIn('Vonovia', text)
        self.assertNotIn('Фільтри житла', text)

    def test_need_comes_first(self):
        self.run_job(need=[{'key': 'access', 'kind': 'need', 'text': '💎 Доступ'}], broken=self.broken)
        text = self.bot.send_message.call_args.kwargs['text']
        self.assertLess(text.index('Требует тебя: 1'), text.index('Сломано: 1'))

    def test_failed_send_keeps_the_queue(self):
        self.queue('vonovia:fetch', '⚠️ Vonovia: сбой', time.time() - 60)
        with mock.patch.object(admin_digest, 'send_with_retry', return_value=(False, 'net')):
            self.run_job(broken=self.broken, upto=time.time())
        self.assertEqual(len(admin_digest.pending()), 1)

    def test_mode_old_by_default_sends_and_fills_the_inbox(self):
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.assertEqual(digest_inbox.mode(), 'old')
            self.run_job(broken=self.broken)
        self.bot.send_message.assert_called_once()
        self.assertEqual(self.inbox()[0]['key'], 'vonovia:fetch')

    def test_mode_one_with_a_fresh_collector_only_fills_the_inbox(self):
        self.set_mode('one', heartbeat_age_h=23)
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.run_job(broken=self.broken)
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.inbox()[0]['kind'], 'broken')

    def test_mode_one_with_a_silent_collector_falls_back_to_the_old_digest(self):
        self.set_mode('one', heartbeat_age_h=30)
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.run_job(broken=self.broken)
        self.bot.send_message.assert_called_once()

    def test_mode_one_without_an_inbox_still_sends(self):
        self.set_mode('one', heartbeat_age_h=1)
        self.run_job(broken=self.broken)
        self.bot.send_message.assert_called_once()

    def test_mode_both_sends_the_old_one_too(self):
        self.set_mode('both', heartbeat_age_h=1)
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.run_job(broken=self.broken)
        self.bot.send_message.assert_called_once()

    def test_unknown_mode_word_means_old(self):
        self.set_mode('ONE?')
        self.assertEqual(digest_inbox.mode(), 'old')

    # --- 24.12.2026, независимая проверка: беда, похожая на шум, не молчит --------------------------------
    def test_mode_old_with_an_inbox_sends_byte_for_byte_the_same(self):
        need = [{'key': 'access', 'kind': 'need', 'text': '💎 Доступ\n⏳ <b>x</b>'}]
        self.run_job(need=need, broken=self.broken)
        without = self.bot.send_message.call_args.kwargs['text']
        self.bot.reset_mock()
        self.set_mode('old', heartbeat_age_h=1)
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.run_job(need=need, broken=self.broken)
        self.assertEqual(self.bot.send_message.call_args.kwargs['text'], without)
        self.ctx.job_queue.run_once.assert_not_called()

    def _one_mode_check(self):
        self.set_mode('one', heartbeat_age_h=23)
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            self.run_job(broken=self.broken)
        self.bot.send_message.assert_not_called()
        call = self.ctx.job_queue.run_once.call_args
        self.assertEqual(call.args[1], eq.ONE_CHECK_SECONDS)
        return call.args[0], SimpleNamespace(bot=self.bot, job=SimpleNamespace(context=call.kwargs['context']))

    def test_mode_one_inspector_died_after_yesterday_the_old_digest_goes_out_tonight(self):
        """Отметка Inspector вчерашняя (23 ч, «свежая»), но сегодня он не собрал — через 45 мин шлём своё."""
        callback, ctx = self._one_mode_check()
        callback(ctx)
        self.bot.send_message.assert_called_once()
        self.assertIn('Vonovia', self.bot.send_message.call_args.kwargs['text'])

    def test_mode_one_inspector_collected_nothing_twice(self):
        callback, ctx = self._one_mode_check()
        with open(os.path.join(self.ctl, 'heartbeat.json'), 'w', encoding='utf-8') as fh:
            json.dump({'ts': time.time() + 1}, fh)
        callback(ctx)
        self.bot.send_message.assert_not_called()

    def test_a_crashing_part_is_a_broken_line_not_silence(self):
        from user_handlers import housing_monitor as hm
        with mock.patch.object(eq, 'leave_part', side_effect=RuntimeError('db')), \
                mock.patch.object(eq, 'errors_part', side_effect=RuntimeError('x')), \
                mock.patch('user_jobs.kleinanzeigen_block.summary_lines', return_value=[]), \
                mock.patch.object(hm, '_display_name', lambda c: 'x'):
            need, broken, _, upto, _, _ = eq.collect(self.bot, datetime.utcnow() - timedelta(days=1), datetime.utcnow())
        self.assertIn('Доступ и уходы', need[0]['text'])
        self.assertIn('Ошибки служб', broken[0]['text'])
        self.assertEqual(upto, 0.0)              # копилку не чистим

    def test_new_digest_crash_falls_back_to_the_old_one(self):
        from user_handlers import housing_monitor as hm
        with mock.patch.object(eq, 'daily_job', side_effect=RuntimeError('boom')), \
                mock.patch.object(hm, 'filter_summary_text', return_value='📊 старая сводка'), \
                mock.patch('user_handlers.ad_shadow.summary_text', return_value=''):
            hm.daily_filter_summary_job(self.ctx)
        self.bot.send_message.assert_called_once()
        self.assertIn('старая сводка', self.bot.send_message.call_args.kwargs['text'])


class AiRestartTests(_Tmp):
    def setUp(self):
        super().setUp()
        self.now = time.time()

    def test_after_a_restart_without_a_good_answer_ai_errors_are_shown(self):
        """Модель молчит с утра, вечером бот перезапустили: время запуска — не удачный ответ."""
        self.queue('ai:call', '🟡 ИИ-модель не ответила', self.now - 5 * 3600, kind='warn')
        with mock.patch('user_jobs.health_beat.snapshot', return_value={'started': self.now - 600,
                                                                        'ai': {'last_ok': 0.0}}):
            broken, _, _ = eq.errors_part(self.now)
        self.assertEqual(len(broken), 1)
        self.assertIn('после последнего сбоя', broken[0]['text'])
        self.assertIn('удачных ответов не было', broken[0]['text'])
        self.assertNotIn('последний удачный', broken[0]['text'])

    def test_a_good_answer_after_the_last_error_is_healed_even_if_long_ago(self):
        self.queue('ai:call', '🟡 ИИ-модель не ответила', self.now - 5 * 3600, kind='warn')
        with mock.patch.object(eq, '_ai_last_ok', return_value=self.now - 4 * 3600):
            broken, _, quiet = eq.errors_part(self.now)
        self.assertEqual(broken, [])
        self.assertEqual(quiet[0][0], 'ai')


class RestartSurvivalTests(_Tmp):
    def test_surge_counter_survives_a_restart(self):
        """Журнал тишины — файл: «участились» считается и после перезапуска (модуль заново)."""
        import importlib
        now = time.time()
        for i in range(5):
            with mock.patch.object(eq, '_now', return_value=now - DAY * i):
                eq.note('immoscout:fetch', 'healed', 'ImmoScout', 1)
        fresh = importlib.reload(eq)
        self.assertEqual(len(fresh.surge_lines(now)), 1)


class InboxTests(_Tmp):
    def test_old_rows_are_pruned(self):
        now = time.time()
        with mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}):
            digest_inbox.put([{'key': 'a', 'text': 'x'}], now - 15 * DAY)
            digest_inbox.put([{'key': 'b', 'text': 'y'}], now)
            with open(os.path.join(self.out, 'items.jsonl'), encoding='utf-8') as fh:
                rows = [json.loads(line) for line in fh]
        self.assertEqual([r['key'] for r in rows], ['b'])

    def test_without_an_inbox_nothing_is_written(self):
        self.assertFalse(digest_inbox.put([{'key': 'a', 'text': 'x'}]))


class RenderTests(unittest.TestCase):
    def test_long_text_is_cut(self):
        broken = [{'key': str(i), 'text': '⚠️ ' + 'x' * 300} for i in range(30)]
        text = eq.render([], broken, [], datetime.utcnow())
        self.assertLessEqual(len(text), 4000)
        self.assertIn('остальное в журнале', text)


class AnswersLineTests(_Tmp):
    """24.12.2026: строка автоответов (kb_auto.digest_item) при QUIET_RULES=1 попадает в сводку 21:00."""

    INFO = {'key': 'answers', 'kind': 'info', 'text': '🤖 Автоответы в чате · день 2 из 14: ответил 1'}
    NEED = {'key': 'answers', 'kind': 'need', 'text': '🟡 Автоответы сами вернулись в черновики', 'paused': True}

    def collect(self, answers, broken=(), weekly=False):
        from user_handlers import housing_monitor as hm
        with mock.patch.object(eq, 'leave_part', return_value=([], [])), \
                mock.patch.object(eq, 'errors_part', return_value=(list(broken), 0.0, [])), \
                mock.patch('user_jobs.kleinanzeigen_block.summary_lines', return_value=[]), \
                mock.patch.object(eq, 'weekly_due', return_value=weekly), \
                mock.patch.object(eq, 'weekly_part', return_value=[]), \
                mock.patch.object(hm, '_display_name', lambda c: 'x'), \
                mock.patch('user_handlers.kb_auto.digest_item', **answers) as item:
            out = eq.collect(mock.MagicMock(), datetime.utcnow() - timedelta(days=1), datetime.utcnow())
        return out, item

    def test_first_days_line_is_sent_under_its_own_heading(self):
        (need, broken, week, *_), item = self.collect({'return_value': dict(self.INFO)})
        self.assertEqual((need, broken), ([], []))
        text = eq.render(need, broken, week, datetime.utcnow())
        self.assertIn('Для сведения', text)
        self.assertIn('день 2 из 14', text)
        self.assertNotIn('За неделю', text)
        self.assertFalse(item.call_args.kwargs['weekly'])

    def test_weekly_day_is_passed_and_goes_to_the_week_block(self):
        week_item = {'key': 'week:answers', 'kind': 'week', 'text': '🤖 Автоответы в чате за неделю: ответил 5'}
        (need, broken, week, *_), item = self.collect({'return_value': week_item}, weekly=True)
        self.assertTrue(item.call_args.kwargs['weekly'])
        self.assertIn('<b>За неделю</b>\n🤖 Автоответы в чате за неделю', eq.render(need, broken, week, datetime.utcnow()))

    def test_auto_pause_needs_you_once_not_twice(self):
        rollback = {'key': 'answers:rollback', 'kind': 'broken', 'text': '🟡 Автоответы сами вернулись в черновики'}
        (need, broken, *_), _ = self.collect({'return_value': dict(self.NEED)}, broken=[rollback])
        self.assertEqual([n['key'] for n in need], ['answers'])
        self.assertEqual(broken, [])

    def test_no_line_in_draft_means_nothing_added(self):
        (need, broken, week, *_), _ = self.collect({'return_value': None})
        self.assertEqual((need, broken, week), ([], [], []))

    def test_crash_is_a_broken_line(self):
        (need, broken, *_), _ = self.collect({'side_effect': RuntimeError('kb.db')})
        self.assertIn('Автоответы', broken[0]['text'])

    def test_daily_job_sends_the_first_days_line_and_boxes_it_as_week(self):
        from user_handlers import housing_monitor
        bot = mock.MagicMock()
        with mock.patch.object(housing_monitor, 'ADMIN_ID', 42), \
                mock.patch.dict(os.environ, {'DIGEST_OUT_DIR': self.out}), \
                mock.patch.object(eq, 'collect', return_value=([], [], [dict(self.INFO)], 0.0, [], [])):
            eq.daily_job(SimpleNamespace(bot=bot, job_queue=mock.MagicMock()))
        bot.send_message.assert_called_once()
        self.assertIn('день 2 из 14', bot.send_message.call_args.kwargs['text'])
        with open(os.path.join(self.out, 'items.jsonl'), encoding='utf-8') as fh:
            boxed = [json.loads(line) for line in fh]
        self.assertEqual([(b['key'], b['kind']) for b in boxed], [('answers', 'week')])


class PayLineTests(_Tmp):
    """24.12.2026: строка «Оплаты» (pay_autocheck.digest_item) при QUIET_RULES=1: не через копилку («Сломано»)."""

    def collect(self, pay, weekly=False, alerts=()):
        from user_handlers import housing_monitor as hm
        for source, text, kind in alerts:
            admin_digest.queue(source, text, kind=kind)
        with mock.patch.object(eq, 'leave_part', return_value=([], [])), \
                mock.patch('user_jobs.kleinanzeigen_block.summary_lines', return_value=[]), \
                mock.patch.object(eq, 'weekly_due', return_value=weekly), \
                mock.patch.object(eq, 'weekly_part', return_value=[]), \
                mock.patch.object(hm, '_display_name', lambda c: 'x'), \
                mock.patch('user_handlers.kb_auto.digest_item', return_value=None), \
                mock.patch('user_handlers.pay_autocheck.digest_item', **pay) as item:
            out = eq.collect(mock.MagicMock(), datetime.utcnow() - timedelta(days=1), datetime.utcnow())
        return out, item

    def test_shadow_first_days_go_to_for_information(self):
        info = {'key': 'pay_auto', 'kind': 'info', 'text': '💳 <b>Оплаты</b> · день 2 из 7 (режим: shadow): проверка в тени: принял бы 1 из 2'}
        (need, broken, week, *_), item = self.collect({'return_value': info})
        self.assertEqual((need, broken), ([], []))
        text = eq.render(need, broken, week, datetime.utcnow())
        self.assertIn('<b>Для сведения</b>\n💳 <b>Оплаты</b> · день 2 из 7', text)
        self.assertFalse(item.call_args.kwargs['weekly'])

    def test_waiting_receipts_need_the_owner(self):
        need_item = {'key': 'pay_auto', 'kind': 'need', 'text': '💳 <b>Оплаты</b> (режим: shadow): ждут тебя: 2'}
        (need, broken, week, *_), _ = self.collect({'return_value': need_item})
        self.assertEqual([n['key'] for n in need], ['pay_auto'])
        self.assertIn('<b>Требует тебя: 1</b>', eq.render(need, broken, week, datetime.utcnow()))

    def test_weekly_line_goes_to_the_week_block(self):
        week_item = {'key': 'week:pay_auto', 'kind': 'week', 'text': '💳 <b>Оплаты</b> за неделю (режим: auto): приняты сами 3 (2190 грн)'}
        (need, broken, week, *_), item = self.collect({'return_value': week_item}, weekly=True)
        self.assertTrue(item.call_args.kwargs['weekly'])
        self.assertIn('<b>За неделю</b>\n💳 <b>Оплаты</b> за неделю', eq.render(need, broken, week, datetime.utcnow()))

    def test_off_adds_nothing(self):
        (need, broken, week, *_), _ = self.collect({'return_value': None})
        self.assertEqual((need, broken, week), ([], [], []))

    def test_crash_is_a_broken_line(self):
        (need, broken, *_), _ = self.collect({'side_effect': RuntimeError('journal')})
        self.assertIn('Оплаты', broken[0]['text'])

    def test_old_queue_line_would_have_been_broken(self):
        # почему не копилка: событие pay_auto:day с kind info правила тишины показали бы в «Сломано»
        (need, broken, *_), _ = self.collect({'return_value': None},
                                             alerts=[('pay_auto:day', 'Оплаты: 0 приняты сами (0 грн), 1 ждут тебя', 'info')])
        self.assertEqual([b['key'] for b in broken], ['pay_auto:day'])


if __name__ == '__main__':
    unittest.main()
