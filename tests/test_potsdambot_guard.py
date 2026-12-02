"""Сторож «бот не отвечает» (tools/potsdambot_guard.py) и отметки жизни (user_jobs/health_beat.py).
Без Docker и сети: снимок системы подставляется, время и берлинский час задаются."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("potsdambot_guard", ROOT / "tools" / "potsdambot_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

from user_jobs import health_beat  # noqa: E402

T0 = 1_800_000_000.0   # произвольная точка отсчёта
STARTED = T0 - 7200


def hm(ts):
    return "%02d:%02d" % (int((ts - T0) // 3600) % 24, int((ts - T0) // 60) % 60)


class Sim:
    """Прогон сторожа по шагам по 5 минут."""

    def __init__(self, hour=12):
        self.st = guard.new_state()
        self.now = T0
        self.hour = hour
        self.sent, self.digest, self.compose = [], [], 0
        self.container = {"status": "running", "running": True, "restarting": False,
                          "started_at": STARTED, "restart_count": 0}
        self.beat_over = {}
        self.pending = {}
        self.ai = {}
        self.poll_age = 5
        self.beat_missing = False

    def beat(self):
        if self.beat_missing:
            return None
        b = {"started": self.container.get("started_at", STARTED), "now": self.now - 5, "last_poll_ok": self.now - self.poll_age,
             "last_in": 0, "last_out": self.now - 60, "pending": self.pending,
             "ai": {"busy_since": 0, "busy_last": 0, "busy_n": 0, "last_ok": 0, **self.ai}}
        b.update(self.beat_over)
        return b

    def run(self, minutes=5, steps=1):
        for _ in range(steps):
            self.now += minutes * 60
            snap = {"container": dict(self.container), "beat": self.beat()}
            acts = guard.step(snap, self.st, self.now, hour_fn=lambda ts: self.hour, hm_fn=hm)
            for a in acts:
                if a["type"] == "compose_up":
                    self.compose += 1
                    self.st["last_compose_up"] = self.now
                    if self.st["incident"]:
                        self.st["incident"]["actions"].append("Сторож запустил docker compose up -d: контейнер запущен.")
                elif a["type"] == "send":
                    self.sent.append((self.now, a["kind"], a["text"]))
                    guard.apply_sent(self.st, a["kind"], self.now)
                elif a["type"] == "digest":
                    self.digest.append(a)
        return self


class GuardTests(unittest.TestCase):
    def test_healthy_is_silent(self):
        s = Sim().run(steps=30)
        self.assertEqual(s.sent, [])
        self.assertIsNone(s.st["incident"])

    def test_quiet_hour_without_messages_is_not_alarm(self):
        s = Sim(hour=3).run(steps=40)    # нет входящих, всё живо
        self.assertEqual(s.sent, [])

    def test_a_container_down_heals_once_then_alerts(self):
        s = Sim()
        s.container.update(status="exited", running=False)
        s.run(steps=1)
        self.assertEqual(s.compose, 0)           # ещё не 5 мин
        s.run(steps=1)
        self.assertEqual(s.compose, 1)           # через 5 мин один compose up
        self.assertEqual(s.sent, [])             # тревога после 10 мин
        s.run(steps=2)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("не отвечает с", s.sent[0][2])
        self.assertIn("остановлен", s.sent[0][2])
        self.assertIn("docker compose up -d", s.sent[0][2])
        s.run(steps=9)
        self.assertEqual(s.compose, 1)           # не чаще раза в час

    def test_a_container_comes_back_fast_no_alert(self):
        s = Sim()
        s.container.update(status="exited", running=False)
        s.run(steps=2)                           # compose up сделан
        s.container.update(status="running", running=True, started_at=s.now)
        s.run(steps=6)
        self.assertEqual(s.sent, [])             # не дошло до 10 мин
        self.assertTrue(any("не отвечал" in d["title"] for d in s.digest))   # но в сводку попадает: было действие

    def test_a_restart_loop(self):
        s = Sim()
        s.run(steps=1)
        for i in range(1, 4):
            s.container.update(started_at=s.now + i, restart_count=i)
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("по кругу", s.sent[0][2])

    def test_a_single_planned_restart_is_not_alarm(self):
        s = Sim()
        s.run(steps=1)
        s.container.update(started_at=s.now, restart_count=1)
        s.run(steps=10)
        self.assertEqual(s.sent, [])

    def test_a2_hung_process(self):
        s = Sim()
        s.beat_over = {"now": T0 - 600}          # отметка замерла
        s.beat_missing = False
        s.run(steps=1)
        s.beat_over = {"now": T0 - 600}
        s.run(steps=4)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("завис", s.sent[0][2])

    def test_b_no_polling(self):
        s = Sim()
        s.run(steps=1)
        s.poll_age = 700
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("не получает обновления от Telegram", s.sent[0][2])

    def test_b_short_polling_gap_is_not_alarm(self):
        s = Sim()
        s.poll_age = 300
        s.run(steps=5)
        self.assertEqual(s.sent, [])

    def test_c_two_users_waiting(self):
        s = Sim()
        s.run(steps=1)
        s.pending = {"1": s.now - 400, "2": s.now - 360}
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("людям не отвечает", s.sent[0][2])

    def test_c_one_user_five_minutes_is_not_alarm_but_thirty_is(self):
        s = Sim()
        s.pending = {"1": T0 - 400}
        s.run(steps=1)
        self.assertEqual(s.sent, [])
        s.pending = {"1": s.now - 1850}
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)

    def test_c_two_users_but_fresh_is_not_alarm(self):
        s = Sim()
        s.pending = {"1": T0 + 200, "2": T0 + 250}
        s.run(steps=1)
        self.assertEqual(s.sent, [])

    def test_d_model_down_separate_line(self):
        s = Sim()
        s.ai = {"busy_since": T0 - 100, "busy_last": T0 + 100, "busy_n": 5}
        s.run(steps=1)
        self.assertEqual(s.sent, [])             # серия ещё короче 30 минут
        s.ai = {"busy_since": s.now - 2000, "busy_last": s.now - 60, "busy_n": 6}
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("по существу", s.sent[0][2])
        self.assertIn("спробуйте за годину", s.sent[0][2])

    def test_d_next_to_other_failure_is_second_line(self):
        s = Sim()
        s.poll_age = 700
        s.ai = {"busy_since": T0 - 3000, "busy_last": T0 + 100, "busy_n": 6}
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertIn("\nМодель недоступна:", s.sent[0][2])

    def test_d_old_busy_streak_is_ignored(self):
        s = Sim()
        s.ai = {"busy_since": T0 - 40000, "busy_last": T0 - 30000, "busy_n": 9}
        s.run(steps=3)
        self.assertEqual(s.sent, [])

    def test_repeat_not_more_often_than_two_hours_then_recovery(self):
        s = Sim()
        s.poll_age = 900
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        s.run(steps=23)                          # почти 2 часа
        self.assertEqual(len(s.sent), 1)
        s.run(steps=2)
        self.assertEqual([k for _, k, _ in s.sent], ["start", "repeat"])
        s.poll_age = 5
        s.run(steps=1)
        self.assertEqual(len(s.sent), 2)         # пока выдерживает паузу «тихо»
        s.run(steps=3)
        self.assertEqual([k for _, k, _ in s.sent], ["start", "repeat", "recover"])
        self.assertIn("снова отвечает", s.sent[-1][2])
        self.assertIn("Простой", s.sent[-1][2])
        self.assertIsNone(s.st["incident"])
        self.assertTrue(s.digest)

    def test_night_no_messages_morning_message_if_still_down(self):
        s = Sim(hour=23)
        s.poll_age = 900
        s.run(steps=30)
        self.assertEqual(s.sent, [])
        s.hour = 7
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        self.assertEqual(s.sent[0][1], "start")

    def test_night_failure_resolved_before_morning_only_digest(self):
        s = Sim(hour=2)
        s.poll_age = 900
        s.run(steps=6)
        s.poll_age = 5
        s.run(steps=4)
        s.hour = 8
        s.run(steps=3)
        self.assertEqual(s.sent, [])
        self.assertEqual(len(s.digest), 1)
        self.assertIn("не отвечал", s.digest[0]["title"])

    def test_alert_before_night_recovery_waits_for_morning(self):
        s = Sim(hour=22)
        s.poll_age = 900
        s.run(steps=1)
        self.assertEqual(len(s.sent), 1)
        s.hour = 1
        s.poll_age = 5
        s.run(steps=6)
        self.assertEqual(len(s.sent), 1)
        s.hour = 7
        s.run(steps=1)
        self.assertEqual(s.sent[-1][1], "recover")

    def test_flapping_blip_without_threshold_leaves_no_trace(self):
        s = Sim()
        s.pending = {"1": T0 - 400}              # один человек 6 минут: не порог
        s.run(steps=1)
        s.pending = {}
        s.run(steps=5)
        self.assertEqual(s.sent, [])
        self.assertEqual(s.digest, [])
        self.assertIsNone(s.st["incident"])

    def test_docker_does_not_answer(self):
        s = Sim()
        s.container = {"error": "docker не отвечает"}
        s.run(steps=3)
        self.assertEqual(s.compose, 0)
        self.assertEqual(len(s.sent), 1)

    def test_just_started_container_is_given_grace(self):
        s = Sim()
        s.container.update(started_at=T0 + 200)
        s.beat_missing = True
        s.run(steps=1)
        self.assertEqual(s.sent, [])


class HealthBeatTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        os.environ["HEALTH_BEAT_PATH"] = os.path.join(self.dir.name, "hb.json")
        self.addCleanup(os.environ.pop, "HEALTH_BEAT_PATH", None)
        health_beat._state["pending"] = {}
        health_beat._state["ai"] = {"busy_since": 0.0, "busy_last": 0.0, "busy_n": 0, "last_ok": 0.0}

    def test_incoming_then_outgoing_clears_pending(self):
        health_beat.incoming(42, True)
        self.assertIn("42", health_beat.snapshot()["pending"])
        health_beat.outgoing(42)
        self.assertNotIn("42", health_beat.snapshot()["pending"])

    def test_callbacks_and_group_messages_do_not_wait(self):
        health_beat.incoming(7, False)
        self.assertEqual(health_beat.snapshot()["pending"], {})

    def test_outgoing_to_other_chat_keeps_pending(self):
        health_beat.incoming(42, True)
        health_beat.outgoing(43)
        self.assertIn("42", health_beat.snapshot()["pending"])

    def test_ai_streak_and_reset(self):
        health_beat.ai_busy()
        health_beat.ai_busy()
        ai = health_beat.snapshot()["ai"]
        self.assertEqual(ai["busy_n"], 2)
        self.assertTrue(ai["busy_since"])
        health_beat.ai_ok()
        ai = health_beat.snapshot()["ai"]
        self.assertEqual(ai["busy_n"], 0)
        self.assertEqual(ai["busy_since"], 0.0)

    def test_flush_writes_file(self):
        self.assertTrue(health_beat.flush())
        import json
        data = json.load(open(os.environ["HEALTH_BEAT_PATH"], encoding="utf-8"))
        self.assertIn("last_poll_ok", data)
        self.assertIn("pending", data)

    def test_beat_snapshot_feeds_guard(self):
        health_beat.incoming(1, True)
        health_beat._state["pending"]["1"] = T0 - 400
        health_beat._state["pending"]["2"] = T0 - 400
        snap = health_beat.snapshot()
        snap["now"] = T0
        snap["last_poll_ok"] = T0 - 5
        snap["started"] = STARTED
        conds = guard.evaluate_conditions(
            {"container": {"status": "running", "running": True, "restarting": False,
                           "started_at": STARTED, "restart_count": 0}, "beat": snap},
            guard.new_state(), T0 + 1)
        self.assertIn("unanswered", conds)


if __name__ == "__main__":
    unittest.main()
