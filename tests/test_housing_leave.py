"""Зведення 21:00: хто заблокував бота / вимкнув моніторинг житла (07.11.2026)."""

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
from user_handlers import housing_leave, housing_monitor


def _member_update(chat_id, old, new, chat_type="private"):
    m = SimpleNamespace(chat=SimpleNamespace(id=chat_id, type=chat_type),
                        old_chat_member=SimpleNamespace(status=old), new_chat_member=SimpleNamespace(status=new))
    return SimpleNamespace(my_chat_member=m)


class HousingLeaveTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self._saved = [(m, m.DBSession) for m in (housing_leave, housing_monitor)]
        for m, _ in self._saved:
            m.DBSession = sessionmaker(bind=self.engine)
        self.filters = {111: [{"filter_id": 1}], 222: [], 333: [{"filter_id": 7}]}
        self.p = mock.patch.object(housing_monitor, "user_filters", side_effect=lambda uid: self.filters.get(int(uid), []))
        self.p.start()
        self.bot = mock.MagicMock()
        self.bot.get_chat.side_effect = lambda uid: SimpleNamespace(first_name=f"U{uid}", last_name="", username=None)

    def tearDown(self):
        self.p.stop()
        for m, s in self._saved:
            m.DBSession = s
        self.engine.dispose()

    def window(self):
        now = datetime.utcnow()
        return now - timedelta(hours=1), now + timedelta(minutes=1)

    def test_block_unblock_and_stop(self):
        ctx = SimpleNamespace(bot=self.bot)
        housing_leave.on_my_chat_member(_member_update(111, "member", "kicked"), ctx)   # заблокував, мав фільтри
        housing_leave.on_my_chat_member(_member_update(222, "member", "kicked"), ctx)   # заблокував, без фільтрів
        housing_leave.on_my_chat_member(_member_update(333, "member", "kicked"), ctx)
        housing_leave.on_my_chat_member(_member_update(333, "kicked", "member"), ctx)   # передумав — не рахуємо
        housing_leave.on_my_chat_member(_member_update(-100, "member", "kicked", "supergroup"), ctx)   # не особистий
        self.filters[333] = []
        housing_leave.after_filter_deleted(333)   # видалив останній фільтр
        housing_leave.after_filter_deleted(111)   # ще має фільтри — не рахуємо
        text = "\n".join(housing_leave.summary_lines(self.bot, *self.window(), housing_monitor._display_name))
        self.assertIn("🚫 Заблокували бота: <b>2</b> (з фільтрами житла: 1)", text)
        self.assertIn("<code>111</code> (мав фільтри)", text)
        self.assertIn("🔕 Вимкнули моніторинг (видалили всі фільтри): <b>1</b>", text)
        self.assertIn("↩️ Повернулись (розблокували): <b>1</b>", text)
        self.assertNotIn("-100", text)

    def test_summary_without_filter_events(self):
        housing_leave.record(222, "blocked", had_filters=False)
        text = housing_monitor.filter_summary_text(self.bot, *self.window())
        self.assertIn("Фільтри житла за добу", text)
        self.assertIn("Заблокували бота: <b>1</b>", text)

    def test_quiet_day(self):
        self.assertIsNone(housing_monitor.filter_summary_text(self.bot, *self.window()))

    def test_access_section_in_summary(self):
        from database import HousingAccessUser
        s = housing_leave.DBSession()
        s.add(HousingAccessUser(user_id=444, display_name="X", active=True, expires_at=datetime(2026, 12, 3),
                               created_at=datetime(2026, 11, 1), updated_at=datetime(2026, 11, 1)))
        s.commit()
        s.close()
        housing_leave.record(444, housing_leave.ACCESS_EXPIRING, had_filters=False)
        housing_leave.record(555, housing_leave.ACCESS_EXPIRED, had_filters=False)
        text = housing_monitor.filter_summary_text(self.bot, *self.window())
        self.assertIn("💎 <b>Доступ</b>", text)
        self.assertIn("Платний доступ закінчився (тепер безкоштовний рівень): <b>1</b>", text)
        self.assertIn("U555 · <code>555</code>", text)
        self.assertIn("Закінчується за 3 дні: <b>1</b>", text)
        self.assertIn("<code>444</code> (до 03.12.2026)", text)

    def test_no_access_section_without_events(self):
        housing_leave.record(222, "blocked", had_filters=False)
        text = housing_monitor.filter_summary_text(self.bot, *self.window())
        self.assertNotIn("Доступ</b>", text)

    def test_expiry_job_sends_nothing_to_admin(self):
        from user_jobs import housing_access_store as store
        bot = mock.MagicMock()
        with mock.patch.object(housing_monitor, "ADMIN_ID", 1), \
                mock.patch.object(housing_monitor.housing_payment, "expire_provisional"), \
                mock.patch.object(housing_monitor.housing_winback, "expire_gifts"), \
                mock.patch.object(housing_monitor.housing_pay_report, "warning_message", return_value=None), \
                mock.patch.object(store, "list_expiring_soon", side_effect=lambda within_days, trial: (
                    [{"user_id": 7, "display_name": "A", "expires_at": datetime(2026, 12, 3)}] if not trial else [])), \
                mock.patch.object(store, "mark_notice_sent"), \
                mock.patch.object(store, "list_expired", return_value=[]):
            housing_monitor.check_access_expiry(SimpleNamespace(bot=bot))
        targets = [c.kwargs.get("chat_id") for c in bot.send_message.call_args_list]
        self.assertEqual(targets, [7])   # людині - як раніше, адміну (1) - нічого
        self.assertEqual([e["kind"] for e in housing_leave.events(*self.window())], [housing_leave.ACCESS_EXPIRING])

    def test_downgrade_records_event_not_admin_message(self):
        bot = mock.MagicMock()
        with mock.patch.object(housing_monitor, "ADMIN_ID", 1), \
                mock.patch.object(housing_monitor.housing_access_store, "set_active"), \
                mock.patch.object(housing_monitor.housing_pay_report, "ended_addition", return_value=None):
            housing_monitor._downgrade_to_free(bot, 9, trial=False)
        self.assertEqual([c.kwargs.get("chat_id") for c in bot.send_message.call_args_list], [9])
        self.assertEqual([e["kind"] for e in housing_leave.events(*self.window())], [housing_leave.ACCESS_EXPIRED])


if __name__ == "__main__":
    unittest.main()
