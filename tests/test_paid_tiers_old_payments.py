"""Оплаты старыми пакетами, начатые ДО включения тарифов (HOUSING_TIERS=1): админ по-прежнему может их подтвердить,
человек получает срок пакета и уровень legacy (всё, что было: сайт, письмо, папка заявителя, поисков без ограничения).
Живая база 12.12.2026: m1 в awaiting_receipt и until_found в sent (с временным днём)."""

import unittest
from datetime import datetime, timedelta

from database import HousingPayment
import test_paid_tiers as base
from user_handlers import housing_payment
from user_jobs import housing_access_store, housing_tier, housing_tiers

U_FOUND, U_M1 = 41, 42


class OldPaymentsAfterEnableTest(base.PaymentTest):
    def add_payment(self, user_id, status, package, months, provisional_until=None):
        session = self.factory()
        row = HousingPayment(
            user_id=user_id, display_name="x", months=months, amount_eur=15.0, amount_uah=750, eur_uah_rate=50.0,
            status=status, created_at=datetime.utcnow(), package=package, provisional_until=provisional_until,
        )
        session.add(row)
        session.commit()
        pid = row.id
        session.close()
        return pid

    def test_until_found_sent_before_enable_can_still_be_approved(self):
        until = datetime.utcnow() + timedelta(hours=20)
        housing_access_store.grant_access(U_FOUND, "x", expires_at=until)       # временный день после квитанции
        pid = self.add_payment(U_FOUND, "sent", "until_found", 12, provisional_until=until)
        self.approve(pid)
        row = self.last_payment()
        self.assertEqual(row.status, "approved")
        self.assertGreater(row.expires_at, datetime.utcnow() + timedelta(days=360))     # «технически год»
        self.assertTrue(housing_tier.is_premium(U_FOUND))
        self.assertEqual(housing_tiers.tier_of(U_FOUND), housing_tiers.LEGACY)
        for feature in (housing_tiers.NIGHT, housing_tiers.SITE, housing_tiers.LETTER, housing_tiers.MAPPE):
            self.assertTrue(housing_tiers.can(U_FOUND, feature), feature)
        self.assertIsNone(housing_tiers.search_limit(U_FOUND))
        self.assertTrue(housing_tiers.allowed(U_FOUND, housing_tiers.SITE))

    def test_m1_awaiting_receipt_before_enable_is_approved_for_a_month_as_legacy(self):
        pid = self.add_payment(U_M1, "awaiting_receipt", "m1", 1)
        self.approve(pid)
        row = self.last_payment()
        self.assertEqual(row.status, "approved")
        self.assertTrue(timedelta(days=27) < row.expires_at - datetime.utcnow() < timedelta(days=32))
        self.assertEqual(housing_tiers.tier_of(U_M1), housing_tiers.LEGACY)

    def test_legacy_keeps_everything_after_the_end_of_the_free_version(self):
        pid = self.add_payment(U_M1, "awaiting_receipt", "m1", 1)
        self.approve(pid)
        after = datetime(2027, 1, 2)
        self.assertTrue(housing_tiers.free_over(after))
        self.assertTrue(housing_tier.is_premium(U_M1))
        self.assertIsNone(housing_tiers.search_limit(U_M1))
        self.assertTrue(housing_tiers.can(U_M1, housing_tiers.LETTER))


if __name__ == "__main__":
    unittest.main()
