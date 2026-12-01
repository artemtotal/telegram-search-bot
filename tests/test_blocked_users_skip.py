"""01.12.2026: хто заблокував бота, тому квартири більше не шлемо, доки сам не напише."""
import unittest

from telegram.error import Unauthorized

from user_jobs import housing_tier, housing_photo_fallback


class BlockedUsersSkipTests(unittest.TestCase):
    def setUp(self):
        housing_tier._GONE_USERS.clear()

    def test_note_clear_and_groups_ignored(self):
        housing_tier.note_gone(42)
        housing_tier.note_gone(-100123)
        self.assertTrue(housing_tier.is_gone(42))
        self.assertFalse(housing_tier.is_gone(-100123))
        housing_tier.clear_gone(42)
        self.assertFalse(housing_tier.is_gone(42))

    def test_gate_skips_gone_user(self):
        gate = housing_tier.DeliveryGate("test")
        housing_tier.note_gone(7)
        self.assertFalse(gate.due(7, {"listing_key": "a"}))

    def test_send_message_wrapper_installed(self):
        import telegram
        housing_photo_fallback.install()
        self.assertTrue(getattr(telegram.Bot.send_message, "_housing_photo_fallback", False))

    def test_unauthorized_counts_as_gone(self):
        self.assertTrue(housing_tier.recipient_gone(Unauthorized("Forbidden: bot was blocked by the user")))


if __name__ == "__main__":
    unittest.main()
