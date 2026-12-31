"""После конца бесплатной версии: оплата не выливает на человека всё, что накопилось без тарифа (31.12.2026)."""

import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingPayment, KleinanzeigenListing
from user_handlers import housing_monitor as hm
from user_handlers import housing_payment, housing_winback
from user_jobs import (
    housing_access_store, housing_pay_store, housing_resume_guard, housing_tier, housing_tiers, kleinanzeigen_store,
    user_settings_store,
)

ADMIN, USER = 999, 77


class FreeGapTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.factory = sessionmaker(bind=engine)
        modules = [hm, housing_payment, housing_winback, housing_access_store, housing_pay_store, housing_resume_guard,
                   housing_tier, housing_tiers, user_settings_store]
        modules += [store for store, _matching in hm._LOCAL_SOURCE_MODULES.values()]
        patches = [mock.patch.object(module, "DBSession", self.factory) for module in modules]
        patches += [
            mock.patch("database.DBSession", self.factory),
            mock.patch.dict(os.environ, {"HOUSING_TIERS": "1", "HOUSING_FREE_END": "2026-12-01", "ADMIN_ID": str(ADMIN),
                                         "HOUSING_RESUME_REBASE": "1", "HOUSING_RESUME_REBASE_HOURS": "24"}),
            mock.patch.object(hm, "_all_immowelt_filters", return_value=[]),
            mock.patch.object(hm, "_sync_propot_filters"),
            mock.patch.object(housing_payment, "ADMIN_ID", ADMIN),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.filter_id = kleinanzeigen_store.create_filter(USER, "x", max_price_eur=1000)
        self.listing("week", timedelta(days=7))
        self.listing("fresh", timedelta(hours=3))

    def listing(self, key, age, price=700):
        session = self.factory()
        session.add(KleinanzeigenListing(
            listing_key=key, title="Wohnung", address="Potsdam", rooms=2, area_m2=50, price_eur=price,
            detail_url="https://x/" + key, first_seen_at=datetime.utcnow() - age, last_seen_at=datetime.utcnow(),
            is_active=True))
        session.commit()
        session.close()

    def would_send(self):
        """То же, что делает обход площадки: неотправленные совпадения, которые пропустила DeliveryGate."""
        with mock.patch.object(housing_tier, "is_quiet_hours", return_value=False):
            gate = housing_tier.DeliveryGate("kleinanzeigen", KleinanzeigenListing)
            pairs = kleinanzeigen_store.select_unsent_matches(
                kleinanzeigen_store.list_active_listings(), kleinanzeigen_store.list_filters(active_only=True),
                kleinanzeigen_store.delivered_pairs())
            return sorted(item["listing_key"] for filt, item in pairs if gate.due(filt["user_id"], item))

    def payment(self):
        session = self.factory()
        row = HousingPayment(user_id=USER, display_name="x", months=1, amount_eur=5.0, amount_uah=250, eur_uah_rate=50.0,
                             status="awaiting_receipt", created_at=datetime.utcnow(), tier="bot")
        session.add(row)
        session.commit()
        session.refresh(row)
        session.expunge(row)
        session.close()
        return row

    def test_free_person_gets_nothing_and_after_payment_only_the_last_day(self):
        self.assertEqual(self.would_send(), [])
        hm.grant_paid_months(USER, "x", 1)
        self.assertEqual(self.would_send(), ["fresh"])

    def test_provisional_day_after_a_receipt_does_not_flood_either(self):
        self.assertIsNotNone(housing_payment._grant_provisional(self.payment()))
        self.assertEqual(self.would_send(), ["fresh"])

    def test_gift_days_do_not_flood(self):
        query = mock.MagicMock()
        housing_winback.claim_gift(
            SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=USER, first_name="x", last_name="", username="")),
            SimpleNamespace(bot=mock.MagicMock()))
        self.assertEqual(self.would_send(), ["fresh"])

    def test_renewal_of_a_running_subscription_loses_nothing(self):
        housing_access_store.grant_access(USER, "x", expires_at=datetime.utcnow() + timedelta(days=2))
        hm.grant_paid_months(USER, "x", 1)
        self.assertEqual(self.would_send(), ["fresh", "week"])

    def test_before_the_end_of_the_free_version_nothing_changes(self):
        with mock.patch.dict(os.environ, {"HOUSING_FREE_END": "2099-01-01"}):
            hm.grant_paid_months(USER, "x", 1)
            self.assertEqual(self.would_send(), ["fresh", "week"])

    def test_a_failure_never_stops_the_subscription(self):
        with mock.patch.object(kleinanzeigen_store, "delivered_pairs", side_effect=RuntimeError("x")), \
                self.assertLogs(housing_resume_guard.logger, "ERROR"):
            hm.grant_paid_months(USER, "x", 1)
        self.assertTrue(housing_tier.is_premium(USER))


if __name__ == "__main__":
    unittest.main()
