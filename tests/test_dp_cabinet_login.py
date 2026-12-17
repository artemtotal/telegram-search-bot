import unittest
from types import SimpleNamespace
from unittest import mock

import user_handlers.dp_cabinet_login as cabinet
from database import DBSession, EconsulState


ADMIN = 900200001


def _payload(status, **extra):
    return {"source": "dp_cabinet", "status": status, "login_id": "abc1", **extra}


class DpCabinetLoginTest(unittest.TestCase):
    def setUp(self):
        self._clean()
        self.addCleanup(self._clean)
        self.bot = mock.Mock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=77)
        for target, value in (("ADMIN_ID", ADMIN),):
            patcher = mock.patch.object(cabinet, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        lang = mock.patch.object(cabinet.i18n, "get_lang", return_value="uk")
        lang.start()
        self.addCleanup(lang.stop)

    def _clean(self):
        session = DBSession()
        try:
            session.query(EconsulState).filter(EconsulState.source == cabinet.SOURCE).delete()
            session.commit()
        finally:
            session.close()

    def _state(self):
        session = DBSession()
        try:
            row = session.query(EconsulState).filter(EconsulState.source == cabinet.SOURCE).first()
            return (row.login_id, row.login_message_id, row.last_status) if row else None
        finally:
            session.close()

    def test_login_needed_sends_one_message_with_button_and_remembers_it(self):
        result = cabinet.handle_browser_result(self.bot, _payload("login_needed"))

        self.assertTrue(result["ok"])
        self.bot.send_message.assert_called_once()
        args, kwargs = self.bot.send_message.call_args
        self.assertEqual(args[0], ADMIN)
        self.assertIn("ДП Документ: потрібен вхід", args[1])
        button = kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "dpcab:login:abc1")
        self.assertEqual(self._state(), ("abc1", 77, "login_needed"))

    def test_link_arrives_as_new_message_and_old_one_is_removed(self):
        cabinet.handle_browser_result(self.bot, _payload("login_needed"))
        self.bot.send_message.return_value = SimpleNamespace(message_id=78)

        cabinet.handle_browser_result(self.bot, _payload("login_link", link="https://api.monobank.ua/x?y=1"))

        self.bot.delete_message.assert_called_once_with(ADMIN, 77)
        self.assertEqual(self.bot.send_message.call_count, 2)
        keyboard = self.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[0][0].url, "https://api.monobank.ua/x?y=1")
        self.assertEqual(keyboard[1][0].callback_data, "dpcab:login:abc1")
        self.assertEqual(self._state()[1], 78)

    def test_non_http_link_is_shown_as_text_not_as_button(self):
        cabinet.handle_browser_result(self.bot, _payload("login_link", link="monobank://auth?x=1"))

        text = self.bot.send_message.call_args.args[1]
        self.assertIn("<code>monobank://auth?x=1</code>", text)

    def test_login_done_edits_message_and_clears_state(self):
        cabinet.handle_browser_result(self.bot, _payload("login_needed"))

        cabinet.handle_browser_result(self.bot, _payload("login_done"))

        self.bot.edit_message_text.assert_called_once()
        self.assertEqual(self.bot.edit_message_text.call_args.kwargs["message_id"], 77)
        self.assertEqual(self._state(), (None, None, "login_done"))

    def test_quiet_statuses_do_not_message_anyone(self):
        for status in ("session_ok", "session_lost", "snapshot_saved"):
            self.assertTrue(cabinet.handle_browser_result(self.bot, _payload(status))["ok"])

        self.bot.send_message.assert_not_called()
        self.assertEqual(self._state()[2], "snapshot_saved")

    def test_unknown_status_and_foreign_source_are_rejected(self):
        self.assertFalse(cabinet.handle_browser_result(self.bot, _payload("available"))["ok"])
        self.assertFalse(cabinet.handle_browser_result(self.bot, {"source": "dp_document_berlin", "status": "ok"})["ok"])
        self.bot.send_message.assert_not_called()

    def test_callback_asks_receiver_only_for_admin(self):
        query = mock.Mock()
        query.data = "dpcab:login:abc1"
        query.from_user = SimpleNamespace(id=ADMIN + 1)
        cabinet.handle_callback(SimpleNamespace(callback_query=query), mock.Mock())
        query.answer.assert_called_once_with()

        query = mock.Mock()
        query.data = "dpcab:login:abc1"
        query.from_user = SimpleNamespace(id=ADMIN)
        with mock.patch.object(cabinet, "request_login_link", return_value=True) as asked:
            cabinet.handle_callback(SimpleNamespace(callback_query=query), mock.Mock())
        asked.assert_called_once_with("abc1")
        query.edit_message_text.assert_called_once()


if __name__ == "__main__":
    unittest.main()
