"""Карточка чека предупреждает админа, если у человека бессрочный доступ: оплата заменила бы его на срок (31.12.2026)."""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingPayment
from user_handlers import housing_payment, housing_referral
from user_jobs import housing_access_store, housing_pay_store

USER = 77
WARNING = "безстроковий"


class EndlessAccessCardTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        for module in (housing_payment, housing_referral, housing_access_store, housing_pay_store):
            patch = mock.patch.object(module, "DBSession", factory)
            patch.start()
            self.addCleanup(patch.stop)

    def caption(self, status="sent"):
        return housing_payment._admin_caption(HousingPayment(
            id=1, user_id=USER, display_name="x", months=1, amount_eur=5.0, amount_uah=250, eur_uah_rate=50.0,
            status=status, created_at=datetime.utcnow(), tier="bot"), USER)

    def test_endless_access_is_named_in_the_card(self):
        housing_access_store.grant_access(USER, "x", expires_at=None)
        self.assertIn(WARNING, self.caption())

    def test_no_line_for_others(self):
        self.assertNotIn(WARNING, self.caption())
        housing_access_store.grant_access(USER, "x", expires_at=datetime.utcnow() + timedelta(days=5))
        self.assertNotIn(WARNING, self.caption())

    def test_no_line_after_the_decision(self):
        housing_access_store.grant_access(USER, "x", expires_at=None)
        self.assertNotIn(WARNING, self.caption("approved"))


if __name__ == "__main__":
    unittest.main()
