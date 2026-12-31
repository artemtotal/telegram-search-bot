"""23.12.2026: ImmoScout24 429 по регионам, сторож застывших источников,
заблокировавшие бота в рассылках, истечение висящих состояний.

Сеть — только заглушки; база — в памяти; файлы копилки и состояния — во временной папке.
"""

import logging
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from telegram.error import Unauthorized

from database import Base, HousingPayment, KleinanzeigenListing, KleinanzeigenStatus
from user_jobs import (
    admin_digest, housing_stale_states, housing_stale_watch, housing_tier, immoscout_monitor, immoscout_parser,
    immoscout_store, kb_common,
)

T0 = datetime(2026, 12, 21, 12, 0, 0)   # понедельник, 13:00 по Берлину


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def tick(self, **delta):
        self.now += timedelta(**delta)


class _Base(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = _Clock(T0)
        for patch in (
            mock.patch.object(immoscout_store, "DBSession", self.Session),
            mock.patch("user_jobs.housing_tier.DBSession", self.Session),
            mock.patch("database.DBSession", self.Session),
            mock.patch.object(immoscout_store, "utc_now", self.clock),
            mock.patch.object(immoscout_monitor, "REGION_PAGE_PAUSE", 0),
            mock.patch.object(immoscout_monitor, "REGION_FULL_PAGE_PAUSE", 0),
            mock.patch.object(immoscout_monitor.time, "sleep"),
            mock.patch.dict(os.environ, {
                "ADMIN_DIGEST_PATH": os.path.join(self.tmp, "alerts.jsonl"),
                "HOUSING_STALE_STATE": os.path.join(self.tmp, "stale.json"),
            }),
        ):
            patch.start()
            self.addCleanup(patch.stop)


def _page(keys, pages=1):
    return {"numberOfPages": pages, "resultListItems": [
        {"type": "EXPOSE_RESULT", "item": {"id": key, "realEstateType": "apartmentrent", "attributes": [],
                                            "address": {"line": "14467 Potsdam", "postcode": "14467"}}}
        for key in keys
    ]}


def _response(status, payload=None):
    return SimpleNamespace(status_code=status, json=lambda: payload or {}, raise_for_status=lambda: None)


_GEO_TO_REGION = {geo: region for region, geo in immoscout_parser.REGION_GEOCODES.items()}


class ImmoscoutBackoffTests(_Base):
    def _run(self, answers):
        """answers: регион -> код ответа. Возвращает список запрошенных регионов."""
        asked = []

        def post(url, params=None, **kwargs):
            region = _GEO_TO_REGION[params["geocodes"]]
            asked.append(region)
            if answers.get(region, 200) == 429:
                return _response(429)
            return _response(200, _page([f"{region}-1"]))

        with mock.patch.object(immoscout_monitor, "REGIONS", ("berlin", "brandenburg")), \
                mock.patch("requests.post", side_effect=post), \
                mock.patch.object(immoscout_monitor, "_add_details", return_value=0), \
                mock.patch.object(immoscout_monitor, "_backfill_existing_searches"):
            immoscout_monitor.check_job(SimpleNamespace(bot=mock.Mock()))
        return asked

    def test_429_for_one_region_stops_neither_potsdam_nor_the_other_region(self):
        first = self._run({"berlin": 429})
        self.assertEqual(first, ["potsdam", "berlin"])   # после 429 в этом обходе дальше не идём
        self.assertTrue(immoscout_monitor.paused("berlin"))
        self.assertFalse(immoscout_monitor.paused("potsdam"))
        self.assertFalse(immoscout_monitor.paused("brandenburg"))

        self.clock.tick(minutes=15)
        second = self._run({"berlin": 429})
        self.assertEqual(second[0], "potsdam")             # Потсдам читается, как раньше, каждые 15 мин
        self.assertNotIn("berlin", second)                 # Берлин на своей паузе
        self.assertIn("brandenburg", second)               # Бранденбург не ждёт Берлин
        self.assertEqual(immoscout_store.latest_status_for("region:brandenburg")["last_status"], "ok")
        self.assertIn("brandenburg-1", immoscout_store.known_keys())
        self.assertEqual(immoscout_store.latest_status()["last_status"], "ok")

    def test_potsdam_429_pauses_potsdam_and_regions_wait_too(self):
        first = self._run({"potsdam": 429})
        self.assertEqual(first, ["potsdam"])
        self.clock.tick(minutes=15)
        self.assertEqual(self._run({}), [])               # пауза Потсдама: никуда не ходим
        self.clock.tick(minutes=20)
        self.assertEqual(self._run({})[0], "potsdam")

    def test_pause_grows_on_repeated_429_and_resets_after_success(self):
        steps = []
        for _ in range(5):
            until = immoscout_monitor._back_off("berlin")
            steps.append(int((until - self.clock.now).total_seconds() // 60))
            self.clock.now = until + timedelta(minutes=1)
        self.assertEqual(steps, [30, 60, 120, 240, 240])
        immoscout_monitor._succeeded("berlin")
        until = immoscout_monitor._back_off("berlin")
        self.assertEqual(until - self.clock.now, timedelta(minutes=30))
        # остальные виды запросов эта пауза не трогает
        self.assertFalse(immoscout_monitor.paused("brandenburg"))
        self.assertFalse(immoscout_monitor.paused("expose"))

    def test_a_longer_retry_after_from_the_service_is_respected(self):
        answer = SimpleNamespace(status_code=429, headers={"Retry-After": "7200"}, json=lambda: {},
                                 raise_for_status=lambda: None)
        with mock.patch("requests.post", return_value=answer):
            with self.assertRaises(immoscout_monitor.RateLimited):
                immoscout_monitor._list_page("berlin", 1)
        self.assertEqual(immoscout_monitor.paused_until("berlin") - self.clock.now, timedelta(hours=2))

    def test_regions_are_read_at_most_every_interval(self):
        self._run({})
        self.clock.tick(minutes=15)
        asked = self._run({})
        self.assertEqual(asked, ["potsdam"])               # регионы раз в 30 мин
        self.clock.tick(minutes=15)
        # (бранденбургский полный список идёт частью сразу после его новых страниц — отсюда повтор)
        self.assertEqual(list(dict.fromkeys(self._run({}))), ["potsdam", "berlin", "brandenburg"])

    def test_the_full_list_is_read_in_chunks_and_then_takes_down_what_is_gone(self):
        def listing(key):
            return {"listing_key": key, "title": key, "detail_url": "https://x/" + key}

        immoscout_store.upsert_listings([listing("gone-1")], region="berlin", deactivate_missing=False)
        pages = {n: [f"b{n}a", f"b{n}b"] for n in range(1, 6)}
        immoscout_store.upsert_listings([listing(k) for keys in pages.values() for k in keys],
                                        region="berlin", deactivate_missing=False)
        self.clock.tick(hours=1)
        asked = []

        def list_page(region, number):
            asked.append(number)
            return _page(pages[number], pages=5)

        with mock.patch.object(immoscout_monitor, "REGIONS", ("berlin",)), \
                mock.patch.object(immoscout_monitor, "REGION_SWEEP_PAGES", 2), \
                mock.patch.object(immoscout_monitor, "_list_page", side_effect=list_page):
            for _ in range(3):
                asked.clear()
                immoscout_monitor._scan_regions(mock.Mock())
                self.assertLessEqual(len(asked), 3)          # 1 страница новых + 2 страницы полного списка
                self.clock.tick(minutes=30)
        active = {item["listing_key"] for item in immoscout_store.list_active_listings()}
        self.assertNotIn("gone-1", active)
        self.assertEqual(active, {k for keys in pages.values() for k in keys})
        self.assertEqual(immoscout_store.latest_status_for("region_full:berlin")["last_status"], "ok")
        self.assertFalse(immoscout_monitor._full_sweep_due("berlin"))

    def test_a_429_in_the_middle_of_the_full_list_resumes_from_that_page(self):
        pages = {n: [f"c{n}"] for n in range(1, 5)}
        immoscout_store.upsert_listings([{"listing_key": "c1", "title": "c1"}], region="berlin", deactivate_missing=False)
        calls = []

        def list_page(region, number):
            calls.append(number)
            if number == 3 and calls.count(3) == 1:
                immoscout_monitor._back_off(region)
                raise immoscout_monitor.RateLimited("429 (page 3)")
            return _page(pages[number], pages=4)

        with mock.patch.object(immoscout_monitor, "REGIONS", ("berlin",)), \
                mock.patch.object(immoscout_monitor, "REGION_SWEEP_PAGES", 3), \
                mock.patch.object(immoscout_monitor, "_list_page", side_effect=list_page):
            immoscout_monitor._scan_regions(mock.Mock())
            self.assertEqual(immoscout_monitor._sweep_cursor("berlin")[0], 3)
            self.clock.tick(minutes=31)
            calls.clear()
            immoscout_monitor._scan_regions(mock.Mock())
        self.assertIn(3, calls)
        self.assertNotIn(2, calls)


class StaleWatchTests(_Base):
    def setUp(self):
        super().setUp()
        for patch in (
            mock.patch.object(immoscout_monitor, "REGIONS", ("brandenburg",)),
            mock.patch.object(housing_stale_watch, "ENABLED", True),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.receiver = {"immowelt_last_check_at": "2026-12-21T11:45:00.000Z", "immowelt_last_status": "ok"}

    def _check(self):
        return housing_stale_watch.check(self.clock.now, decide=True, immowelt=lambda: self.receiver)

    def _status(self, at, status="ok", error=""):
        session = self.Session()
        row = session.query(KleinanzeigenStatus).get("global") or KleinanzeigenStatus(key="global")
        row.last_checked_at, row.last_status, row.last_error, row.listings_count = at, status, error, 0
        session.merge(row)
        session.commit()
        session.close()

    def _events(self, prefix="stale:"):
        return [e for e in admin_digest.pending() if e["source"].startswith(prefix)]

    def test_a_source_without_a_good_scan_for_a_day_gets_one_line_a_day(self):
        self._status(T0 - timedelta(hours=1))
        self.assertEqual(self._check(), [])
        self._status(T0 + timedelta(hours=2), status="error", error="HTTP 403")
        self.clock.tick(hours=26)
        found = self._check()
        self.assertIn("kleinanzeigen", [f["key"] for f in found])
        self.clock.tick(hours=1)
        self._check()                                       # в тот же день — без второй строки
        events = [e for e in self._events() if e["source"] == "stale:kleinanzeigen"]
        self.assertEqual(len(events), 1)
        self.assertIn("Kleinanzeigen", events[0]["title"])
        self.assertIn("403", events[0]["detail"])
        self.assertTrue(admin_digest._still_failing("stale:kleinanzeigen"))
        self.clock.tick(days=1)
        self._check()
        self.assertEqual(len([e for e in self._events() if e["source"] == "stale:kleinanzeigen"]), 2)

    def test_a_region_that_keeps_getting_429_is_reported_with_its_pause(self):
        self._check()                                       # начало наблюдения
        self.clock.tick(hours=25)
        immoscout_monitor._succeeded("potsdam")              # Потсдам читается
        immoscout_monitor._back_off("brandenburg")
        keys = {f["key"]: f["text"] for f in self._check()}
        self.assertIn("immoscout:brandenburg", keys)
        self.assertIn("пауза после 429", keys["immoscout:brandenburg"])
        self.assertNotIn("immoscout:potsdam", keys)          # пауза региона Потсдам не задевает
        immoscout_monitor._succeeded("brandenburg")
        self.assertNotIn("immoscout:brandenburg", {f["key"] for f in self._check()})

    def test_immowelt_stale_points_to_the_pc(self):
        self._check()
        self.receiver = None                                 # ПК выключен / туннель лёг
        self.clock.tick(hours=25)
        text = {f["key"]: f["text"] for f in self._check()}["immowelt"]
        self.assertIn("Chrome", text)
        self.assertIn("приёмник на ПК не ответил", text)

    def test_new_listings_far_below_the_usual_same_weekday(self):
        session = self.Session()
        for week in range(1, 5):
            for i in range(20):
                at = T0 - timedelta(days=7 * week, hours=1, minutes=i)
                session.add(KleinanzeigenListing(listing_key=f"w{week}-{i}", title="W", first_seen_at=at,
                                                 last_seen_at=at, is_active=True))
        session.add(KleinanzeigenListing(listing_key="today", title="W", first_seen_at=T0 - timedelta(hours=2),
                                         last_seen_at=T0, is_active=True))
        session.commit()
        session.close()
        self._status(T0 - timedelta(minutes=5))
        found = {f["key"]: f for f in self._check()}
        self.assertEqual(found["kleinanzeigen"]["kind"], "drop")
        self.assertIn("новых 1", found["kleinanzeigen"]["text"])
        # где обычно меньше HOUSING_STALE_MIN_MEDIAN в сутки — ноль за день не тревога
        self.assertNotIn("vonovia", found)


class BlockedRecipientsTests(_Base):
    def setUp(self):
        super().setUp()
        housing_tier._GONE_USERS.clear()
        self.addCleanup(housing_tier._GONE_USERS.clear)
        self.addCleanup(setattr, housing_tier, "_gone_persist", False)
        self.addCleanup(setattr, housing_tier, "_gone_loaded", False)
        housing_tier._gone_loaded = False
        housing_tier.enable_gone_persistence()

    def _digest(self, send):
        from user_handlers import housing_digest

        with mock.patch.object(housing_digest, "WeekCatalog"), \
                mock.patch.object(housing_digest.hm, "_all_immowelt_filters", return_value=[]), \
                mock.patch.object(housing_digest, "recipients", return_value={1, 2}), \
                mock.patch.object(housing_digest, "_user_filters", return_value={"kleinanzeigen": [{}]}), \
                mock.patch.object(housing_digest, "send_digest", side_effect=send), \
                mock.patch.object(housing_digest.time, "sleep"):
            return housing_digest.weekly_digest_job(SimpleNamespace(bot=mock.Mock()))

    def test_whoever_blocked_the_bot_is_skipped_until_they_come_back(self):
        tried = []

        def send(bot, user_id, *args):
            tried.append(user_id)
            if user_id == 2:
                raise Unauthorized("Forbidden: bot was blocked by the user")
            return True

        with self.assertLogs("user_handlers.housing_digest", level=logging.INFO) as logs:
            first = self._digest(send)
        self.assertEqual((first["sent"], first["gone"], first["failed"]), (1, 1, 0))
        self.assertFalse(any(record.exc_info for record in logs.records))   # без трассировки

        # после перезапуска бот помнит (housing_leave_event «blocked_send»)
        housing_tier._GONE_USERS.clear()
        housing_tier._gone_loaded = False
        tried.clear()
        second = self._digest(send)
        self.assertEqual(tried, [1])
        self.assertEqual(second["skipped_gone"], 1)

        # человек сам написал боту — снова получает
        self.assertTrue(housing_tier.returned(2))
        housing_tier._GONE_USERS.clear()
        housing_tier._gone_loaded = False
        tried.clear()
        self._digest(send)
        self.assertEqual(sorted(tried), [1, 2])


class ExpiryTests(_Base):
    def _payment(self, status, age_days):
        session = self.Session()
        row = HousingPayment(user_id=5, months=1, amount_eur=5, amount_uah=250, eur_uah_rate=50, status=status,
                             created_at=T0 - timedelta(days=age_days))
        session.add(row)
        session.commit()
        pid = row.id
        session.close()
        return pid

    def _statuses(self):
        session = self.Session()
        try:
            return {row.id: row.status for row in session.query(HousingPayment).all()}
        finally:
            session.close()

    def test_payments_waiting_for_a_receipt_expire_after_a_week_without_a_message(self):
        line_on = mock.patch.object(housing_stale_states, "DIGEST_LINE", True)   # по умолчанию строки нет
        line_on.start()
        self.addCleanup(line_on.stop)
        old, fresh, sent = self._payment("awaiting_receipt", 8), self._payment("awaiting_receipt", 2), self._payment("sent", 10)
        kb_path = os.path.join(self.tmp, "kb.db")
        store = kb_common.connect(kb_path)
        for status, hours in (("preview", 30), ("preview", 2), ("rejected", 40)):
            store.execute("INSERT INTO proactive(chat_id, msg_id, question, status, created_at) VALUES (1, 1, 'q', ?, ?)",
                          (status, (T0 - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")))
        store.commit()
        store.close()
        with mock.patch.object(kb_common, "KB_DB_PATH", kb_path):
            result = housing_stale_states.run(T0)
        self.assertEqual(result, {"payments": 1, "drafts": 1})
        self.assertEqual(self._statuses(), {old: "expired", fresh: "awaiting_receipt", sent: "sent"})
        store = kb_common.connect(kb_path)
        statuses = sorted(row[0] for row in store.execute("SELECT status FROM proactive"))
        store.close()
        self.assertEqual(statuses, ["expired", "preview", "rejected"])
        events = [e for e in admin_digest.pending() if e["source"] == "housing:expired"]
        self.assertEqual(len(events), 1)
        self.assertIn("1", events[0]["detail"])
        # второй прогон — уже нечего, строки нет
        with mock.patch.object(kb_common, "KB_DB_PATH", kb_path):
            self.assertEqual(housing_stale_states.run(T0), {"payments": 0, "drafts": 0})
        self.assertEqual(len([e for e in admin_digest.pending() if e["source"] == "housing:expired"]), 1)

    def test_payment_that_still_takes_a_receipt_never_expires(self):
        # 24.12.2026, стык с автопроверкой чеков: срок не короче окна приёма чека (6 дней) + сутки,
        # даже если HOUSING_PAY_RECEIPT_EXPIRE_DAYS поставить 1 — иначе чек истекал бы посреди проверки
        six, eight = self._payment("awaiting_receipt", 6), self._payment("awaiting_receipt", 8)
        with mock.patch.object(housing_stale_states, "PAY_EXPIRE_DAYS", 1):
            self.assertEqual(housing_stale_states.expire_payments(T0), 1)
        self.assertEqual(self._statuses(), {six: "awaiting_receipt", eight: "expired"})


if __name__ == "__main__":
    unittest.main()
