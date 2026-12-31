"""Чек, присланный на 4-7-й день после выбора тарифа, не пропадает молча (31.12.2026)."""

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingPayment
from user_handlers import housing_payment, pay_autocheck
from user_jobs import housing_access_store, housing_pay_store, housing_stale_states, housing_tier, housing_tiers, user_settings_store

ADMIN, USER = 999, 77


class ReceiptWindowTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.factory = sessionmaker(bind=engine)
        patches = [mock.patch.object(module, "DBSession", self.factory) for module in (
            housing_payment, housing_access_store, housing_pay_store, housing_tier, housing_tiers, user_settings_store)]
        patches += [
            mock.patch("database.DBSession", self.factory),
            mock.patch.object(housing_payment, "PAY_CARD", "4111111111111111"),
            mock.patch.object(housing_payment, "ADMIN_ID", ADMIN),
            mock.patch.object(pay_autocheck, "mode", return_value="off"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def send_photo(self, chosen_days_ago):
        session = self.factory()
        session.add(HousingPayment(
            user_id=USER, display_name="x", months=1, amount_eur=5.0, amount_uah=250, eur_uah_rate=50.0,
            status="awaiting_receipt", created_at=datetime.utcnow() - timedelta(days=chosen_days_ago), tier="bot"))
        session.commit()
        session.close()
        bot, message = mock.MagicMock(), mock.MagicMock(chat_id=USER, message_id=5, caption=None)
        housing_payment.handle_receipt(
            SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=USER)), SimpleNamespace(bot=bot))
        session = self.factory()
        status = session.query(HousingPayment).one().status
        session.close()
        return status, bot.copy_message.called, message.reply_text.called

    def test_receipt_on_the_fifth_day_reaches_the_admin_and_the_person_gets_an_answer(self):
        self.assertEqual(self.send_photo(5), ("sent", True, True))

    def test_a_photo_after_the_window_is_not_a_receipt(self):
        self.assertEqual(self.send_photo(8), ("awaiting_receipt", False, False))

    def test_the_choice_does_not_expire_while_a_receipt_is_still_accepted(self):
        session = self.factory()
        session.add(HousingPayment(
            user_id=USER, display_name="x", months=1, amount_eur=5.0, amount_uah=250, eur_uah_rate=50.0,
            status="awaiting_receipt", created_at=datetime.utcnow() - timedelta(days=6, hours=23), tier="bot"))
        session.commit()
        session.close()
        self.assertEqual(housing_stale_states.expire_payments(), 0)


if __name__ == "__main__":
    unittest.main()
