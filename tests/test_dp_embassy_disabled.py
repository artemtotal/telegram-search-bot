import unittest
from types import SimpleNamespace
from unittest import mock

import i18n
import user_handlers.econsul_monitor as ec
import user_handlers.equeue_monitor as eq
from user_handlers import anonymous_posts


USER = 900300001


def _update_message():
    message = mock.Mock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=USER, username="u", full_name="U"),
        effective_message=message,
        callback_query=None,
    )
    return update, message


def _update_callback(data):
    query = mock.Mock()
    query.data = data
    query.from_user = SimpleNamespace(id=USER, username="u", full_name="U")
    query.message = SimpleNamespace(chat_id=USER)
    update = SimpleNamespace(effective_user=query.from_user, effective_message=query.message, callback_query=query)
    return update, query


class DisabledSwitchTest(unittest.TestCase):
    def setUp(self):
        for module in (eq, ec):
            patcher = mock.patch.object(module, "ENABLED", False)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ec, "PUBLIC", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nobody_is_allowed_not_even_admin(self):
        self.assertFalse(eq.is_allowed(USER))
        self.assertFalse(ec.is_allowed(USER))
        with mock.patch.object(eq, "ADMIN_ID", USER), mock.patch.object(ec, "ADMIN_ID", USER):
            self.assertFalse(eq.is_allowed(USER))
            self.assertFalse(ec.is_allowed(USER))

    def test_no_home_buttons_and_no_reply_keyboard_buttons(self):
        self.assertEqual(list(eq.private_home_rows(USER)), [])
        self.assertEqual(list(ec.private_home_rows(USER)), [])
        keyboard = anonymous_posts.reply_menu_keyboard(USER)
        labels = [button.text if hasattr(button, "text") else button for row in keyboard.keyboard for button in row]
        for lang in i18n.SUPPORTED_LANGS:
            self.assertNotIn(i18n.t("anon.kb.equeue", lang), labels)
            self.assertNotIn(i18n.t("anon.kb.econsul", lang), labels)

    def test_old_command_answers_that_option_is_gone_with_cabinet_link_for_dp(self):
        for lang in i18n.SUPPORTED_LANGS:
            with mock.patch.object(i18n, "get_lang", return_value=lang):
                update, message = _update_message()
                eq.show_menu(update, mock.Mock())
                text = message.reply_text.call_args[0][0]
                self.assertIn("https://okk.pasport.org.ua", text)
                self.assertEqual(text, i18n.t("equeue.disabled", lang))
                update, message = _update_message()
                ec.show_menu(update, mock.Mock())
                self.assertEqual(message.reply_text.call_args[0][0], i18n.t("econsul.disabled", lang))

    def test_old_inline_button_answers_with_message_and_changes_nothing(self):
        context = mock.Mock()
        update, query = _update_callback("equeue:subscribe")
        with mock.patch.object(eq, "_upsert_subscription") as upsert:
            eq.handle_callback(update, context)
        upsert.assert_not_called()
        query.answer.assert_called_once()
        self.assertIn("okk.pasport.org.ua", context.bot.send_message.call_args[0][1])
        context = mock.Mock()
        update, query = _update_callback("econsul:menu")
        ec.handle_callback(update, context)
        self.assertEqual(context.bot.send_message.call_args[0][1], i18n.t("econsul.disabled", "uk"))

    def test_runner_results_and_schedule_are_ignored(self):
        bot = mock.Mock()
        self.assertTrue(eq.handle_browser_result(bot, {"source": eq.SERVICE_KEY, "status": "unknown"})["ignored"])
        self.assertTrue(ec.handle_browser_result(bot, {"source": ec.SOURCE, "status": "login_needed"})["ignored"])
        with mock.patch.object(ec, "push_schedule") as push:
            ec.schedule_job(mock.Mock())
        push.assert_not_called()
        bot.send_message.assert_not_called()

    def test_strings_exist_in_all_languages(self):
        for key in ("equeue.disabled", "econsul.disabled", "equeue.shutdown.broadcast", "econsul.shutdown.broadcast"):
            texts = {lang: i18n.t(key, lang) for lang in i18n.SUPPORTED_LANGS}
            self.assertEqual(len(set(texts.values())), 3, key)
            for text in texts.values():
                self.assertNotIn("[[", text)
        for lang in i18n.SUPPORTED_LANGS:
            self.assertIn("https://okk.pasport.org.ua", i18n.t("equeue.shutdown.broadcast", lang))


class EnabledByDefaultInCodeTest(unittest.TestCase):
    def test_switch_back_on_restores_access(self):
        with mock.patch.object(eq, "ENABLED", True):
            self.assertTrue(eq.is_allowed(USER))
            self.assertEqual(eq.not_allowed_key(), "equeue.not_allowed")


if __name__ == "__main__":
    unittest.main()


class NoSubscriberPromiseTests(unittest.TestCase):
    """17.12.2026: официальная страница обещает SMS/Viber лишь после записи, а не о свободных местах."""

    def test_texts_do_not_promise_free_place_alerts(self):
        import i18n
        for lang, bad in (("uk", "приходитимуть автоматичні"), ("ru", "будут приходить автоматические"),
                          ("de", "automatische Benachrichtigungen")):
            for key in ("equeue.disabled", "equeue.shutdown.broadcast"):
                text = i18n.t(key, lang)
                self.assertNotIn(bad, text)
                self.assertIn("https://okk.pasport.org.ua", text)
