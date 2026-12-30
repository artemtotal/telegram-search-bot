"""Платные тарифы с 01.01.2027 (HOUSING_TIERS): цены и сроки, граница даты, функции и ограничения каждого
тарифа, оплатившие до тарифов (legacy), второй аккаунт, суточное сообщение бесплатному, оплата тариф -> срок.
Внешний ИИ в тестах заглушен."""

import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingAccessUser, HousingFreeDaily, HousingPayment
from user_handlers import housing_card, housing_free_daily, housing_max, housing_monitor, housing_payment
from user_jobs import (
    housing_access_store, housing_guest_store, housing_letter_store, housing_pay_store, housing_scam, housing_tier,
    housing_tiers, user_settings_store,
)

ADMIN = 999
OWNER, GUEST, PLAIN, BOTU, PLUSU, MAXU, OLD, FREE = 1, 2, 3, 11, 12, 13, 14, 15

BEFORE = datetime(2026, 12, 31, 22, 59, 59)     # naive UTC; полночь по Берлину = 23:00 UTC
AFTER = datetime(2026, 12, 31, 23, 0, 0)

ENV_ON = {"HOUSING_TIERS": "1", "HOUSING_FREE_END": "2027-01-01"}


def _user(user_id):
    return SimpleNamespace(id=user_id, first_name="Olena", last_name="", username="olena")


class Base_(unittest.TestCase):
    MODULES = (
        housing_tiers, housing_guest_store, housing_tier, housing_access_store, housing_payment, housing_pay_store,
        user_settings_store, housing_letter_store, housing_free_daily,
    )

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        self._saved = [(m, m.DBSession) for m in self.MODULES]
        for module in self.MODULES:
            module.DBSession = self.factory
        self.env = mock.patch.dict(os.environ, {"ADMIN_ID": str(ADMIN)})
        self.env.start()
        self._admin = mock.patch.object(housing_tier, "ADMIN_ID", ADMIN)
        self._admin.start()

    def tearDown(self):
        self._admin.stop()
        self.env.stop()
        for module, session in self._saved:
            module.DBSession = session
        self.engine.dispose()

    def tiers_env(self, **extra):
        patcher = mock.patch.dict(os.environ, dict(ENV_ON, **extra))
        patcher.start()
        self.addCleanup(patcher.stop)

    def access(self, user_id, tier=None, active=True, trial=False):
        session = self.factory()
        now = datetime.utcnow()
        session.add(HousingAccessUser(
            user_id=user_id, display_name="x", active=active, expires_at=now + timedelta(days=30),
            is_trial=trial, tier=tier, created_at=now, updated_at=now,
        ))
        session.commit()
        session.close()


class PricesTest(unittest.TestCase):
    def test_amounts_are_the_agreed_numbers(self):
        self.assertEqual(housing_tiers.terms(), [1, 3, 6, 12])
        got = {t: [housing_tiers.amount_eur(t, m) for m in housing_tiers.terms()] for t in housing_tiers.TIER_CODES}
        self.assertEqual(got, {"bot": [5, 12, 22, 42], "plus": [10, 24, 45, 84], "max": [15, 36, 67, 126]})

    def test_saving_is_list_price_minus_amount(self):
        self.assertEqual([housing_tiers.saving_eur("bot", m) for m in (1, 3, 6, 12)], [0, 3, 8, 18])
        self.assertEqual([housing_tiers.saving_eur("max", m) for m in (1, 3, 6, 12)], [0, 9, 23, 54])

    def test_three_months_of_bot_is_the_old_twelve_euro_package(self):
        self.assertEqual(housing_tiers.amount_eur("bot", 3), 12)

    def test_discounts_and_prices_come_from_settings(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIER_DISCOUNTS": "1:0,2:10", "HOUSING_TIER_PRICE_PLUS": "20"}):
            self.assertEqual(housing_tiers.terms(), [1, 2])
            self.assertEqual(housing_tiers.amount_eur("plus", 2), 36)

    def test_uah_uses_the_old_rate_and_rounding(self):
        self.assertEqual(housing_tiers.amount_uah("bot", 1, 50), 250)
        self.assertEqual(housing_tiers.amount_uah("plus", 3, 48.3), 1160)    # 24 * 48.3 = 1159.2 -> 1160

    def test_unknown_term_or_tier_is_not_valid(self):
        self.assertFalse(housing_tiers.valid_term(2))
        self.assertTrue(housing_tiers.valid_term(12))
        self.assertFalse(housing_tiers.valid_tier("old"))


class DateBoundaryTest(Base_):
    def test_free_end_is_berlin_midnight(self):
        self.tiers_env()
        self.assertEqual(housing_tiers.free_end_utc(), AFTER)
        self.assertFalse(housing_tiers.free_over(BEFORE))
        self.assertTrue(housing_tiers.free_over(AFTER))

    def test_tiers_off_the_free_version_never_ends(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0", "HOUSING_FREE_END": "2027-01-01"}):
            self.assertFalse(housing_tiers.free_over(AFTER + timedelta(days=100)))

    def test_bad_date_never_ends(self):
        self.tiers_env(HOUSING_FREE_END="soon")
        self.assertFalse(housing_tiers.free_over(AFTER + timedelta(days=100)))


class FeaturesTest(Base_):
    def setUp(self):
        super().setUp()
        self.access(BOTU, "bot")
        self.access(PLUSU, "plus")
        self.access(MAXU, "max")
        self.access(OLD, None)

    def matrix(self, user_id):
        return {f: housing_tiers.can(user_id, f) for f in (
            housing_tiers.NIGHT, housing_tiers.SITE, housing_tiers.LETTER, housing_tiers.TRACKER, housing_tiers.RELAX,
            housing_tiers.INVITE, housing_tiers.MAPPE, housing_tiers.REPLY, housing_tiers.SCAM)}

    def test_bot_only_notifications_and_quiet_night(self):
        self.tiers_env()
        m = self.matrix(BOTU)
        self.assertTrue(m["night"])
        self.assertFalse(any(v for k, v in m.items() if k != "night"))

    def test_plus_has_site_letter_tracker_relax_but_no_max_functions(self):
        self.tiers_env()
        m = self.matrix(PLUSU)
        for key in ("night", "site", "letter", "tracker", "relax"):
            self.assertTrue(m[key], key)
        for key in ("guest", "mappe", "reply", "scam"):
            self.assertFalse(m[key], key)

    def test_max_has_everything(self):
        self.tiers_env()
        self.assertTrue(all(self.matrix(MAXU).values()))

    def test_each_max_function_has_its_own_switch(self):
        self.tiers_env(HOUSING_MAX_GUEST="0", HOUSING_MAX_MAPPE="0", HOUSING_MAX_REPLY="0", HOUSING_MAX_SCAM="0")
        m = self.matrix(MAXU)
        self.assertEqual([m[k] for k in ("guest", "mappe", "reply", "scam")], [False] * 4)
        self.assertTrue(m["site"] and m["letter"])

    def test_old_payer_keeps_plus_and_the_folder_but_no_new_max_functions(self):
        self.tiers_env()
        m = self.matrix(OLD)
        for key in ("night", "site", "letter", "tracker", "relax", "mappe"):
            self.assertTrue(m[key], key)
        for key in ("guest", "reply", "scam"):
            self.assertFalse(m[key], key)
        # даже при выключенном выключателе папки у legacy она остаётся: она у них уже есть
        with mock.patch.dict(os.environ, {"HOUSING_MAX_MAPPE": "0"}):
            self.assertTrue(housing_tiers.can(OLD, housing_tiers.MAPPE))

    def test_trial_and_inactive_rows(self):
        self.tiers_env()
        self.access(20, None, trial=True)
        self.access(21, "max", active=False)
        self.assertEqual(housing_tiers.tier_of(20), housing_tiers.LEGACY)
        self.assertIsNone(housing_tiers.tier_of(21))

    def test_free_person_has_nothing_and_admin_has_everything(self):
        self.tiers_env()
        self.assertFalse(any(self.matrix(FREE).values()))
        self.assertTrue(all(self.matrix(ADMIN).values()))

    def test_tiers_off_paid_is_as_before_and_new_functions_do_not_exist(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertTrue(housing_tiers.can(BOTU, housing_tiers.LETTER))
            self.assertTrue(housing_tiers.can(BOTU, housing_tiers.MAPPE))
            self.assertFalse(housing_tiers.can(MAXU, housing_tiers.REPLY))
            self.assertFalse(housing_tiers.can(FREE, housing_tiers.LETTER))
            self.assertTrue(housing_tiers.allowed(FREE, housing_tiers.SITE))

    def test_allowed_free_before_the_date_as_now_after_the_date_no(self):
        self.tiers_env()
        with mock.patch.object(housing_tiers, "free_over", return_value=False):
            self.assertTrue(housing_tiers.allowed(FREE, housing_tiers.SITE))
            self.assertFalse(housing_tiers.allowed(BOTU, housing_tiers.SITE))
            self.assertTrue(housing_tiers.allowed(PLUSU, housing_tiers.SITE))
        with mock.patch.object(housing_tiers, "free_over", return_value=True):
            self.assertFalse(housing_tiers.allowed(FREE, housing_tiers.SITE))

    def test_bridge_features(self):
        self.assertEqual(housing_tiers.bridge_feature("housing", "feed"), housing_tiers.SITE)
        self.assertEqual(housing_tiers.bridge_feature("housing", "apply"), housing_tiers.SITE)
        self.assertEqual(housing_tiers.bridge_feature("housing", "mappe_make"), housing_tiers.MAPPE)
        self.assertEqual(housing_tiers.bridge_feature("letter", "start"), housing_tiers.LETTER)
        self.assertIsNone(housing_tiers.bridge_feature("housing", "me"))
        self.assertIsNone(housing_tiers.bridge_feature("pay", "info"))


class SearchLimitTest(Base_):
    def setUp(self):
        super().setUp()
        for uid, tier in ((BOTU, "bot"), (PLUSU, "plus"), (MAXU, "max"), (OLD, None)):
            self.access(uid, tier)

    def test_limits_by_tier(self):
        self.tiers_env()
        self.assertEqual(
            [housing_tiers.search_limit(u) for u in (BOTU, PLUSU, MAXU, OLD, FREE)], [1, 3, None, None, 1])

    def _can_add(self, user_id, existing):
        with mock.patch.object(housing_card.housing_search_store, "list_for_user", return_value=[0] * existing), \
                mock.patch.object(housing_card.hm, "ADMIN_ID", ADMIN):
            return housing_card.can_add_search(user_id)

    def test_can_add_search_follows_the_limit(self):
        self.tiers_env()
        self.assertEqual([self._can_add(BOTU, n) for n in (0, 1)], [True, False])
        self.assertEqual([self._can_add(PLUSU, n) for n in (2, 3)], [True, False])
        self.assertTrue(self._can_add(MAXU, 50))
        self.assertTrue(self._can_add(OLD, 50))
        self.assertEqual([self._can_add(FREE, n) for n in (0, 1)], [True, False])

    def test_tiers_off_paid_is_unlimited_as_before(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertTrue(self._can_add(BOTU, 50))
            self.assertFalse(self._can_add(FREE, 1))


class DeliveryTest(Base_):
    def gate(self, now):
        return housing_tier.DeliveryGate("s", now=now)

    def listing(self, now, age_hours):
        return {"listing_key": "k", "first_seen_at": now - timedelta(hours=age_hours)}

    def test_before_the_date_free_gets_flats_with_the_delay_as_now(self):
        self.tiers_env()
        now = BEFORE
        gate = self.gate(now)
        self.assertFalse(gate.due(FREE, self.listing(now, 1), remember=False))
        self.assertTrue(gate.due(FREE, self.listing(now, 3), remember=False))

    def test_after_the_date_free_gets_nothing_even_old_flats(self):
        self.tiers_env()
        gate = self.gate(AFTER)
        self.assertFalse(gate.due(FREE, self.listing(AFTER, 30), remember=False))

    def test_after_the_date_tiers_off_free_is_as_before(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertTrue(self.gate(AFTER).due(FREE, self.listing(AFTER, 30), remember=False))

    def test_paid_tiers_and_old_payers_get_flats_at_once_after_the_date(self):
        self.tiers_env()
        for uid, tier in ((BOTU, "bot"), (PLUSU, "plus"), (MAXU, "max"), (OLD, None)):
            self.access(uid, tier)
        with mock.patch.object(housing_tier, "is_quiet_hours", return_value=False):
            gate = self.gate(AFTER)
            for uid in (BOTU, PLUSU, MAXU, OLD):
                self.assertTrue(gate.due(uid, self.listing(AFTER, 0), remember=False), uid)

    def test_quiet_night_still_holds_paid_flats(self):
        self.tiers_env()
        self.access(BOTU, "bot")
        with mock.patch.object(housing_tier, "is_quiet_hours", return_value=True), \
                mock.patch.object(housing_tier, "wants_quiet_night", return_value=True):
            self.assertFalse(self.gate(AFTER).due(BOTU, self.listing(AFTER, 0), remember=False))


class GuestTest(Base_):
    def setUp(self):
        super().setUp()
        self.access(MAXU, "max")
        self.access(PLUSU, "plus")

    def test_only_max_can_invite(self):
        self.assertIsNone(housing_guest_store.create_invite(PLUSU))
        self.assertIsNone(housing_guest_store.create_invite(FREE))
        self.assertIsNotNone(housing_guest_store.create_invite(MAXU))

    def test_invited_second_account_gets_the_same_flats(self):
        self.tiers_env()
        invite = housing_guest_store.create_invite(MAXU)
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "ok")
        self.assertIn(GUEST, housing_tier.premium_user_ids())
        self.assertEqual(housing_tiers.tier_of(GUEST), housing_tiers.GUEST)
        with mock.patch.object(housing_tier, "is_quiet_hours", return_value=False):
            gate = housing_tier.DeliveryGate("s", now=AFTER)
            self.assertTrue(gate.due(GUEST, {"listing_key": "k", "first_seen_at": AFTER}, remember=False))
        # guest: как plus, без функций max и без приглашения третьего
        self.assertTrue(housing_tiers.can(GUEST, housing_tiers.LETTER))
        self.assertFalse(housing_tiers.can(GUEST, housing_tiers.INVITE))
        self.assertTrue(housing_tiers.can(GUEST, housing_tiers.SCAM))        # тот же max: перевод, проверка, папка
        self.assertTrue(housing_tiers.can(GUEST, housing_tiers.REPLY))
        self.assertTrue(housing_tiers.can(GUEST, housing_tiers.MAPPE))
        self.assertIsNone(housing_tiers.search_limit(GUEST))

    def test_guest_is_cut_off_when_the_owner_subscription_ends(self):
        self.tiers_env()
        invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(invite.code, GUEST)
        housing_access_store.set_active(MAXU, False)
        self.assertNotIn(GUEST, housing_tier.premium_user_ids())
        self.assertIsNone(housing_tiers.tier_of(GUEST))

    def test_guest_switch_off_turns_the_second_account_off(self):
        invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(invite.code, GUEST)
        self.tiers_env(HOUSING_MAX_GUEST="0")
        self.assertNotIn(GUEST, housing_tier.premium_user_ids())

    def test_accept_edge_cases(self):
        invite = housing_guest_store.create_invite(MAXU)
        self.assertEqual(housing_guest_store.accept("nope", GUEST), "unknown")
        self.assertEqual(housing_guest_store.accept(invite.code, MAXU), "own")
        self.assertEqual(housing_guest_store.accept(invite.code, PLUSU), "paid")
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "ok")
        self.assertEqual(housing_guest_store.accept(invite.code, 77), "taken")
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "ok")

    def test_revoke_and_leave(self):
        invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(invite.code, GUEST)
        self.assertTrue(housing_guest_store.revoke(MAXU))
        self.assertFalse(housing_guest_store.is_active_guest(GUEST))
        invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(invite.code, GUEST)
        self.assertTrue(housing_guest_store.guest_leave(GUEST))
        self.assertFalse(housing_guest_store.is_active_guest(GUEST))

    def test_owner_ended_before_accept(self):
        invite = housing_guest_store.create_invite(MAXU)
        housing_access_store.set_active(MAXU, False)
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "owner_ended")

    def test_start_link_through_the_handler(self):
        self.tiers_env()
        invite = housing_guest_store.create_invite(MAXU)
        update = SimpleNamespace(effective_user=_user(GUEST))
        context = SimpleNamespace(bot=mock.MagicMock(), user_data={})
        housing_max.handle_start(update, context, "gs" + invite.code)
        self.assertTrue(housing_guest_store.is_active_guest(GUEST))
        self.assertEqual(context.bot.send_message.call_count, 2)     # гостю и владельцу


class FreeDailyTest(Base_):
    def setUp(self):
        super().setUp()
        self.access(PLUSU, "plus")
        self.bot = mock.MagicMock()
        self.catalog = SimpleNamespace(local={}, immowelt_filters=[])
        self.counts = {FREE: 4, 16: 0, PLUSU: 9}
        patches = [
            mock.patch.object(housing_free_daily, "candidates", return_value={FREE, 16}),
            mock.patch.object(housing_free_daily, "count_for_user", side_effect=lambda c, uid: self.counts[uid]),
            mock.patch.object(housing_free_daily, "SEND_PAUSE_SECONDS", 0),
            mock.patch("user_handlers.housing_payment.enabled", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_(self, now):
        return housing_free_daily.run(self.bot, now=now, catalog=self.catalog)

    def test_before_the_date_nothing_is_sent(self):
        self.tiers_env()
        self.assertEqual(self.run_(BEFORE)["sent"], 0)
        self.bot.send_message.assert_not_called()

    def test_tiers_off_nothing_is_sent(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertEqual(self.run_(AFTER + timedelta(days=3))["sent"], 0)

    def test_after_the_date_one_message_with_the_real_number_and_pay_button(self):
        self.tiers_env()
        result = self.run_(AFTER + timedelta(days=1, hours=12))
        self.assertEqual((result["sent"], result["skipped_zero"]), (1, 1))
        call = self.bot.send_message.call_args
        self.assertEqual(call.kwargs["chat_id"], FREE)
        self.assertIn("4", call.kwargs["text"])
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "housing:pay:start")

    def test_first_message_is_on_the_second_day(self):
        self.tiers_env()
        self.assertEqual(self.run_(datetime(2027, 1, 1, 12, 0))["sent"], 0)       # 01.01 13:00 по Берлину
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.run_(datetime(2027, 1, 2, 12, 0))["sent"], 1)       # 02.01 13:00

    def test_silent_when_there_are_no_matching_flats(self):
        self.tiers_env()
        self.counts[FREE] = 0
        self.assertEqual(self.run_(AFTER + timedelta(days=1, hours=12))["sent"], 0)
        self.bot.send_message.assert_not_called()

    def test_not_more_than_once_a_day(self):
        self.tiers_env()
        t0 = AFTER + timedelta(days=1, hours=12)
        self.assertEqual(self.run_(t0)["sent"], 1)
        again = self.run_(t0 + timedelta(hours=2))
        self.assertEqual((again["sent"], again["skipped_recent"]), (0, 1))
        self.assertEqual(self.run_(t0 + timedelta(hours=24))["sent"], 1)
        self.assertEqual(self.bot.send_message.call_count, 2)

    def test_blocked_person_is_not_retried(self):
        self.tiers_env()
        housing_tier.note_gone(FREE)
        self.addCleanup(housing_tier.clear_gone, FREE)
        self.assertEqual(self.run_(AFTER + timedelta(days=1, hours=12))["sent"], 0)

    def test_send_time_is_daytime_in_berlin(self):
        self.assertEqual((housing_free_daily.SEND_TIME.hour, housing_free_daily.SEND_TIME.minute), (13, 0))


class CandidatesTest(Base_):
    def test_paid_people_guests_and_the_admin_are_not_candidates(self):
        self.access(PLUSU, "plus")
        self.access(MAXU, "max")
        invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(invite.code, GUEST)
        self.tiers_env()
        wanted = [FREE, PLUSU, GUEST, ADMIN, 16]
        store = SimpleNamespace(list_filters=lambda user_id=None, active_only=False: [{"user_id": u} for u in wanted])
        catalog = SimpleNamespace(local={}, immowelt_filters=[])
        with mock.patch.object(housing_free_daily.hm, "_LOCAL_SOURCE_MODULES", {"a": (store, None)}),                 mock.patch.object(housing_free_daily.hm, "ADMIN_ID", ADMIN):
            self.assertEqual(housing_free_daily.candidates(catalog), {FREE, 16})


class CountTest(Base_):
    def test_count_is_distinct_flats_matching_active_filters(self):
        store = SimpleNamespace(list_filters=lambda user_id=None, active_only=False: [{"id": 1}] if user_id == FREE else [])
        matching = SimpleNamespace(matches_filter=lambda listing, f: listing["rooms"] >= 2)
        catalog = SimpleNamespace(
            local={"a": [{"listing_key": "1", "rooms": 3}, {"listing_key": "2", "rooms": 1}, {"listing_key": "3", "rooms": 2}]},
            immowelt_filters=[],
        )
        with mock.patch.object(housing_free_daily.hm, "_LOCAL_SOURCE_MODULES", {"a": (store, matching)}):
            self.assertEqual(housing_free_daily.count_for_user(catalog, FREE), 2)
            self.assertEqual(housing_free_daily.count_for_user(catalog, 55), 0)


class PaymentTest(Base_):
    MODULES = Base_.MODULES + (housing_monitor,)

    def setUp(self):
        super().setUp()
        self.tiers_env()
        patches = [
            mock.patch.object(housing_payment, "PAY_CARD", "4111111111111111"),
            mock.patch.object(housing_payment, "ADMIN_ID", ADMIN),
            mock.patch.object(housing_payment, "eur_uah_rate", return_value=50.0),
            mock.patch.object(housing_monitor, "_set_all_filters_active_for_user"),
            mock.patch.object(housing_monitor, "_notify_user_access_granted"),
            mock.patch.object(housing_monitor, "ADMIN_ID", ADMIN),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.context = SimpleNamespace(bot=mock.MagicMock(), bot_data={}, user_data={})

    def cb(self, data, user_id=FREE):
        query = mock.MagicMock()
        query.data = data
        return SimpleNamespace(callback_query=query, effective_user=_user(user_id), effective_message=query.message)

    def last_payment(self):
        session = self.factory()
        try:
            return session.query(HousingPayment).order_by(HousingPayment.id.desc()).first()
        finally:
            session.close()

    def test_choice_screen_has_three_cards_and_the_middle_one_is_highlighted(self):
        update = self.cb("housing:pay:start")
        housing_payment.handle_callback(update, self.context)
        text = update.callback_query.edit_message_text.call_args.args[0]
        keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertEqual(data[:3], ["housing:pay:t:bot", "housing:pay:t:plus", "housing:pay:t:max"])
        self.assertIn("5 €", text)
        self.assertIn("10 €", text)
        self.assertIn("15 €", text)
        self.assertIn("⭐", text)
        self.assertEqual(text.count("⭐"), 1)
        first = [b.text for row in keyboard.inline_keyboard for b in row][:3]
        self.assertTrue(first[1].startswith("⭐"))
        self.assertFalse(first[0].startswith("⭐") or first[2].startswith("⭐"))

    def test_old_packages_are_hidden_with_tiers(self):
        update = self.cb("housing:pay:start")
        housing_payment.handle_callback(update, self.context)
        text = update.callback_query.edit_message_text.call_args.args[0]
        self.assertNotIn("Поки не знайду", text)
        keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        data = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertFalse(any(d.startswith("housing:pay:p:") or d.startswith("housing:pay:m:") for d in data if d))
        # старая кнопка «пока не найду» из прежних сообщений ведёт на выбор тарифа, а не к оплате
        old = self.cb("housing:pay:p:until_found")
        housing_payment.handle_callback(old, self.context)
        self.assertIsNone(self.last_payment())

    def test_term_screen_shows_the_saving_for_longer_terms(self):
        update = self.cb("housing:pay:t:plus")
        housing_payment.handle_callback(update, self.context)
        keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        labels = [b.text for row in keyboard.inline_keyboard for b in row]
        self.assertEqual(len([l for l in labels if "вигода" in l]), 3)
        self.assertIn("10 €", labels[0])
        self.assertNotIn("вигода", labels[0])
        self.assertIn("вигода 6 €", labels[1])
        self.assertIn("84 €", labels[3])

    def test_every_tier_and_term_creates_a_payment_with_the_agreed_sum(self):
        expected = {"bot": [5, 12, 22, 42], "plus": [10, 24, 45, 84], "max": [15, 36, 67, 126]}
        for tier, sums in expected.items():
            for months, eur in zip((1, 3, 6, 12), sums):
                housing_payment.handle_callback(self.cb(f"housing:pay:tm:{tier}:{months}"), self.context)
                row = self.last_payment()
                self.assertEqual((row.tier, row.months, int(row.amount_eur), row.amount_uah),
                                 (tier, months, eur, eur * 50), (tier, months))

    def test_bad_tier_or_term_creates_nothing(self):
        housing_payment.handle_callback(self.cb("housing:pay:tm:gold:3"), self.context)
        housing_payment.handle_callback(self.cb("housing:pay:tm:plus:2"), self.context)
        self.assertIsNone(self.last_payment())

    def test_old_three_month_button_becomes_the_bot_tier_for_three_months(self):
        housing_payment.handle_callback(self.cb("housing:pay:p:m3"), self.context)
        row = self.last_payment()
        self.assertEqual((row.tier, row.months, int(row.amount_eur)), ("bot", 3, 12))

    def approve(self, payment_id):
        housing_payment.handle_callback(self.cb(f"housing:pay:ok:{payment_id}", user_id=ADMIN), self.context)

    def test_admin_approval_grants_the_months_and_the_tier(self):
        housing_payment.handle_callback(self.cb("housing:pay:tm:plus:3"), self.context)
        pid = self.last_payment().id
        self.approve(pid)
        self.assertEqual(housing_access_store.get_tier(FREE), "plus")
        self.assertEqual(housing_tiers.tier_of(FREE), "plus")
        session = self.factory()
        row = session.query(HousingAccessUser).get(FREE)
        self.assertGreater(row.expires_at, datetime.utcnow() + timedelta(days=85))
        session.close()
        self.assertEqual(self.last_payment().status, "approved")

    def test_renewal_with_another_tier_switches_the_tier_and_extends_the_term(self):
        self.access(PLUSU, "plus")
        housing_payment.handle_callback(self.cb("housing:pay:tm:max:1", user_id=PLUSU), self.context)
        self.approve(self.last_payment().id)
        self.assertEqual(housing_tiers.tier_of(PLUSU), "max")
        session = self.factory()
        self.assertGreater(session.query(HousingAccessUser).get(PLUSU).expires_at, datetime.utcnow() + timedelta(days=55))
        session.close()

    def test_admin_card_names_the_tier(self):
        housing_payment.handle_callback(self.cb("housing:pay:tm:max:6"), self.context)
        payment = self.last_payment()
        self.assertIn("max", housing_payment._admin_caption(payment, FREE))
        self.assertIn("max 6", housing_payment._admin_keyboard(payment, FREE).inline_keyboard[0][0].text)

    def test_provisional_day_sets_the_paid_tier_too(self):
        housing_payment.handle_callback(self.cb("housing:pay:tm:bot:1"), self.context)
        payment = self.last_payment()
        until = housing_payment._grant_provisional(payment)
        self.assertIsNotNone(until)
        self.assertEqual(housing_tiers.tier_of(FREE), "bot")

    def test_package_buttons_for_reminders_are_the_three_tiers(self):
        rows = housing_payment.package_buttons("uk")
        self.assertEqual([r[0].callback_data for r in rows],
                         ["housing:pay:t:bot", "housing:pay:t:plus", "housing:pay:t:max"])

    def test_tiers_off_the_old_flow_is_untouched(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            update = self.cb("housing:pay:start")
            housing_payment.handle_callback(update, self.context)
            keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            data = [b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data]
            self.assertIn("housing:pay:p:until_found", data)
            self.assertFalse(any(d.startswith("housing:pay:t:") for d in data))


class LetterGateTest(Base_):
    def test_bot_tier_has_no_letter_and_no_trial_letter(self):
        self.tiers_env()
        self.access(BOTU, "bot")
        self.access(PLUSU, "plus")
        self.assertFalse(housing_letter_store._is_premium(BOTU))
        self.assertEqual(housing_letter_store.free_left(BOTU), 0)
        self.assertIsNone(housing_letter_store.begin_letter(BOTU))
        self.assertTrue(housing_letter_store._is_premium(PLUSU))
        self.assertEqual(housing_letter_store.begin_letter(PLUSU), "sub")

    def test_free_person_keeps_the_trial_letter_before_the_date(self):
        self.tiers_env()
        self.assertEqual(housing_letter_store.free_left(FREE), 1)


class ScamTest(unittest.TestCase):
    def test_flags(self):
        text = "Ich bin im Ausland, Schlüssel per Post. Bitte Anzahlung per Western Union, nur heute!"
        flags = housing_scam.check(text)
        for code in ("prepay", "abroad", "transfer", "pressure"):
            self.assertIn(code, flags)

    def test_cheap_price_and_foreign_iban(self):
        self.assertIn("cheap", housing_scam.check("3 Zimmer, 80 m², Miete 250 €"))
        self.assertNotIn("cheap", housing_scam.check("3 Zimmer, 80 m², Miete 950 €"))
        self.assertIn("iban", housing_scam.check("Überweisen Sie auf GB29NWBK60161331926819"))
        self.assertNotIn("iban", housing_scam.check("IBAN DE89370400440532013000"))

    def test_clean_text_has_no_flags_and_the_report_has_the_disclaimer(self):
        self.assertEqual(housing_scam.check("Helle 2-Zimmer-Wohnung, Besichtigung am Samstag, Kaltmiete 780 €, 62 m²"), [])
        text = housing_max.scam_report("Helle 2-Zimmer-Wohnung, Besichtigung am Samstag", "uk")
        self.assertIn("не знайшов", text)
        report = housing_max.scam_report("Bitte Vorkasse überweisen", "ru")
        self.assertIn("Правило", report)
        self.assertIn("не гарантирует", report)

    def test_every_flag_has_text_in_all_languages(self):
        import i18n
        for code in ("prepay", "transfer", "abroad", "platform", "outside", "documents", "pressure", "iban", "cheap"):
            for lang in ("uk", "ru", "de"):
                self.assertNotIn("[[", i18n.t("tier.scam.flag." + code, lang))


class ReplyTest(Base_):
    def setUp(self):
        super().setUp()
        self.access(MAXU, "max")
        self.access(PLUSU, "plus")
        self.tiers_env()

    def test_prompt_forbids_inventing(self):
        prompt = housing_max.reply_prompt("Termin Samstag 10 Uhr?", "ru", {"full_name": "Olena"})
        self.assertIn("Erfinde NICHTS", prompt)
        self.assertIn("Russian", prompt)

    def test_parse(self):
        parsed = housing_max.parse_reply("###UEBERSETZUNG\nПривіт\n###ANTWORT\nGuten Tag")
        self.assertEqual(parsed, {"translation": "Привіт", "reply": "Guten Tag"})
        self.assertIsNone(housing_max.parse_reply("no markers"))

    def run_text(self, user_id, text):
        update = SimpleNamespace(message=SimpleNamespace(text=text), effective_user=_user(user_id))
        context = SimpleNamespace(bot=mock.MagicMock(), user_data={housing_max.REPLY_KEY: True})
        with mock.patch.object(housing_max, "_call_ai", return_value="###UEBERSETZUNG\nПереклад\n###ANTWORT\nGuten Tag [Terminwunsch]") as ai:
            handled = housing_max.handle_text(update, context)
        return handled, context, ai

    def test_max_gets_translation_and_draft_with_a_stubbed_ai(self):
        handled, context, ai = self.run_text(MAXU, "Besichtigung am Samstag")
        self.assertTrue(handled)
        ai.assert_called_once()
        texts = [c.kwargs["text"] for c in context.bot.send_message.call_args_list]
        self.assertEqual(len(texts), 2)
        self.assertIn("Переклад", texts[0])
        self.assertIn("Guten Tag", texts[1])

    def test_plus_is_locked_and_the_ai_is_not_called(self):
        handled, context, ai = self.run_text(PLUSU, "Besichtigung am Samstag")
        self.assertTrue(handled)
        ai.assert_not_called()
        self.assertIn("Max", context.bot.send_message.call_args.kwargs["text"])


class MaxMenuTest(Base_):
    def test_menu_shows_only_the_functions_the_tier_has(self):
        self.tiers_env(HOUSING_MAX_SCAM="0")
        self.access(MAXU, "max")
        self.access(PLUSU, "plus")
        data = [b.callback_data for row in housing_max.menu_keyboard(MAXU, "uk").inline_keyboard for b in row]
        self.assertIn("housing:max:guest", data)
        self.assertIn("housing:max:reply", data)
        self.assertNotIn("housing:max:scam", data)
        self.assertFalse(housing_max.has_any(PLUSU))
        self.assertTrue(housing_max.has_any(MAXU))


class BridgeGateTest(Base_):
    def setUp(self):
        super().setUp()
        import site_bridge
        self.bridge = site_bridge
        self.access(BOTU, "bot")
        self.access(PLUSU, "plus")
        self.access(MAXU, "max")
        self.access(OLD, None)

    def gate(self, domain, name, uid):
        try:
            self.bridge._tier_gate(domain, name, uid, "uk")
            return "open"
        except self.bridge.Paywall as locked:
            return locked.extra["feature"]

    def test_tiers_off_nothing_is_gated(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertEqual(self.gate("housing", "feed", BOTU), "open")
            self.assertEqual(self.gate("housing", "feed", FREE), "open")

    def test_bot_tier_has_no_site_no_letter_no_folder(self):
        self.tiers_env()
        with mock.patch.object(housing_tiers, "free_over", return_value=False):
            self.assertEqual(self.gate("housing", "feed", BOTU), "site")
            self.assertEqual(self.gate("housing", "apply", BOTU), "site")
            self.assertEqual(self.gate("housing", "apps", BOTU), "site")
            self.assertEqual(self.gate("letter", "start", BOTU), "letter")
            self.assertEqual(self.gate("housing", "mappe_make", BOTU), "mappe")
            self.assertEqual(self.gate("housing", "me", BOTU), "open")
            self.assertEqual(self.gate("pay", "info", BOTU), "open")

    def test_plus_has_site_apply_and_apps_but_not_the_folder(self):
        self.tiers_env()
        for name in ("feed", "listing", "apply", "apps", "app_status"):
            self.assertEqual(self.gate("housing", name, PLUSU), "open", name)
        self.assertEqual(self.gate("letter", "start", PLUSU), "open")
        self.assertEqual(self.gate("housing", "mappe_make", PLUSU), "mappe")

    def test_max_and_old_payer(self):
        self.tiers_env()
        self.assertEqual(self.gate("housing", "mappe_make", MAXU), "open")
        self.assertEqual(self.gate("housing", "feed", OLD), "open")
        self.assertEqual(self.gate("housing", "mappe_make", OLD), "open")

    def test_free_person_site_is_open_before_the_date_and_closed_after(self):
        self.tiers_env()
        with mock.patch.object(housing_tiers, "free_over", return_value=False):
            self.assertEqual(self.gate("housing", "feed", FREE), "open")
        with mock.patch.object(housing_tiers, "free_over", return_value=True):
            self.assertEqual(self.gate("housing", "feed", FREE), "site")

    def test_plan_op_reports_tier_and_features(self):
        from site_bridge import housing
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertEqual(housing.plan(PLUSU, "uk", {}), {"tiers": False})
        self.tiers_env()
        data = housing.plan(PLUSU, "uk", {})
        self.assertEqual((data["tier"], data["search_limit"]), ("plus", 3))
        self.assertIn("site", data["features"])
        self.assertNotIn("scam", data["features"])
        self.assertEqual(data["free_end"], "2026-12-31T23:00:00Z")

    def test_site_pay_lists_the_tiers_with_sums_and_savings(self):
        from site_bridge import pay
        self.tiers_env()
        tiers = pay._tiers("uk", 50.0)
        self.assertEqual([t["code"] for t in tiers], ["bot", "plus", "max"])
        self.assertEqual([t["popular"] for t in tiers], [False, True, False])
        plus = {t["months"]: t for t in tiers[1]["terms"]}
        self.assertEqual((plus[12]["eur"], plus[12]["save"], plus[12]["uah"]), (84, 36, 4200))


class ImmoweltTest(Base_):
    PAYLOAD = {"source": "immowelt", "user_id": FREE, "filter_title": "F",
               "listing": {"url": "https://www.immowelt.de/expose/1", "listing_id": "1", "title": "Wohnung"}}

    def run_(self, release=False):
        from user_handlers import housing_receiver as hr
        with mock.patch.object(hr, "_record_listing_for_stats"), mock.patch.object(hr, "_already_delivered", return_value=False),                 mock.patch.object(hr, "_queue_for_later", return_value=True) as queue:
            return hr.handle_immowelt_result(mock.MagicMock(), dict(self.PAYLOAD), release=release), queue

    def test_before_the_date_free_flat_is_queued_with_the_delay(self):
        self.tiers_env()
        with mock.patch.object(housing_tiers, "free_over", return_value=False):
            result, queue = self.run_()
        self.assertTrue(result.get("queued"))
        queue.assert_called_once()

    def test_after_the_date_free_flat_is_neither_sent_nor_queued(self):
        self.tiers_env()
        with mock.patch.object(housing_tiers, "free_over", return_value=True):
            for release in (False, True):
                result, queue = self.run_(release)
                self.assertEqual(result, {"ok": True, "skipped": "free_ended"})
                queue.assert_not_called()


class TranslationsTest(unittest.TestCase):
    def test_tier_strings_exist_in_every_language(self):
        import i18n
        keys = [k for k in i18n._TRANSLATIONS["uk"] if k.startswith("tier.")]
        self.assertGreater(len(keys), 60)
        for lang in ("ru", "de"):
            self.assertEqual(sorted(k for k in i18n._TRANSLATIONS[lang] if k.startswith("tier.")), sorted(keys))


if __name__ == "__main__":
    unittest.main()
