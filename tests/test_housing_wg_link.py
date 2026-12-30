"""Кнопка «Кімнати на WG-Gesucht» (30.12.2026): лише посилання, за вимикачем, без запитів до площадки."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import i18n
from tests import test_housing_card as card_tests
from user_handlers import housing_card, housing_monitor, housing_wg_link as wg, switches
from user_jobs import housing_area

USER = card_tests.USER
ROOM = {"property_types": ["room"]}


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


class _Switch:
    """Тимчасовий bot_switches.json зі значенням ключа (None — ключа немає)."""

    def _switch(self, value):
        handle, path = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({} if value is None else {wg.SWITCH_KEY: value}, fh)
        self.addCleanup(os.remove, path)
        patch = mock.patch.object(switches, "CONFIG_PATH", path)
        patch.start()
        self.addCleanup(patch.stop)


class SwitchTests(_Switch, unittest.TestCase):
    def test_off_by_default_and_when_false(self):
        for value in (None, False, 0, "", "0", []):
            self._switch(value)
            self.assertFalse(wg.enabled(USER), value)

    def test_list_turns_it_on_only_for_these_people(self):
        for value in ([USER], [str(USER)], f"1, {USER}"):
            self._switch(value)
            self.assertTrue(wg.enabled(USER), value)
            self.assertFalse(wg.enabled(USER + 1), value)
            self.assertFalse(wg.enabled(0), value)

    def test_true_turns_it_on_for_everyone(self):
        for value in (True, 1, "1", "true"):
            self._switch(value)
            self.assertTrue(wg.enabled(USER + 1), value)

    def test_environment_wins_over_the_file(self):
        self._switch(True)
        with mock.patch.dict(os.environ, {wg.ENV_NAME: "0"}):
            self.assertFalse(wg.enabled(USER))


class LinkTests(unittest.TestCase):
    def test_only_known_cities_get_a_ready_search(self):
        potsdam = "https://www.wg-gesucht.de/wg-zimmer-in-Potsdam.107.0.1.0.html"
        berlin = "https://www.wg-gesucht.de/wg-zimmer-in-Berlin.8.0.1.0.html"
        self.assertEqual(wg.search_url(None), potsdam)
        self.assertEqual(wg.search_url(housing_area.find("Potsdam")[0]), potsdam)
        self.assertEqual(wg.search_url(housing_area.find("Berlin")[0]), berlin)
        self.assertEqual(wg.search_url(housing_area.find("10247")[0]), berlin)
        for name in ("Cottbus", "Werder (Havel)", "Brandenburg an der Havel"):
            self.assertEqual(wg.search_url(housing_area.find(name)[0]), wg.HOME_URL)

    def test_all_three_marks_are_not_a_room_search(self):
        self.assertTrue(wg.wants_room(ROOM))
        self.assertTrue(wg.wants_room({"property_types": ["apartment", "room"]}))
        for criteria in (None, {}, {"property_types": []}, {"property_types": ["apartment"]}):
            self.assertFalse(wg.wants_room(criteria))

    def test_screen_in_every_language(self):
        for lang in i18n.SUPPORTED_LANGS:
            for name in ("Potsdam", "Berlin", "Cottbus"):
                area = housing_area.find(name)[0]
                text, markup = wg.screen(area, lang, "hcard:open")
                self.assertNotIn("[[", text)
                self.assertNotIn("{", text)
                self.assertIn("Suchauftrag einrichten", text)
                self.assertEqual(name in text, name != "Cottbus")
                opened, back = _buttons(markup)
                self.assertEqual(opened.url, wg.search_url(area))
                self.assertEqual(back.callback_data, "hcard:open")


class CardTests(_Switch, card_tests.HousingCardTest):
    """Спадкуємо підготовку бази з тестів картки; самі тести картки тут не повторюємо."""

    def _search(self, **criteria):
        search_id = housing_card.create_search(USER, dict({"districts": [], "property_types": []}, **criteria),
                                               ["kleinanzeigen", "immowelt"], [], True)
        self.context.user_data["hcard"] = {"sid": search_id}
        return housing_card._load(USER, search_id)[1]

    def _tap(self, data):
        query = mock.MagicMock()
        query.data = data
        query.from_user = SimpleNamespace(id=USER)
        update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=USER), message=None,
                                 effective_message=mock.MagicMock())
        with mock.patch.object(housing_card.hm, "_edit_or_reply") as shown:
            housing_card.handle_callback(update, self.context)
        return shown.call_args[0]

    def _wg_buttons(self, search):
        return [b for b in _buttons(housing_card.card_keyboard(search, "ru", USER)) if b.callback_data == "hcard:wg"]

    def test_wg_button_needs_both_the_switch_and_the_room_choice(self):
        room, flat = self._search(property_types=["room"]), self._search(property_types=["apartment"])
        everything = self._search()
        self._switch(None)
        self.assertEqual(self._wg_buttons(room), [])
        self._switch([USER])
        self.assertEqual(len(self._wg_buttons(room)), 1)
        self.assertEqual(self._wg_buttons(flat), [])
        self.assertEqual(self._wg_buttons(everything), [])

    def test_card_is_unchanged_while_switched_off(self):
        search = self._search(property_types=["room"])
        self._switch(None)
        with mock.patch.object(wg, "card_row", return_value=[]):
            plain = housing_card.card_keyboard(search, "uk", USER).to_dict()
        self.assertEqual(housing_card.card_keyboard(search, "uk", USER).to_dict(), plain)

    def test_wg_screen_opens_from_the_card(self):
        self._search(property_types=["room"], area=housing_area.find("Berlin")[0])
        self._switch([USER])
        _update, text, markup, _edit = self._tap("hcard:wg")
        self.assertIn("Berlin", text)
        self.assertIn("Berlin.8.", _buttons(markup)[0].url)

    def test_hint_on_the_sources_screen_only_when_switched_on(self):
        self._search()
        self._switch(None)
        self.assertNotIn("WG-Gesucht", self._tap("hcard:src")[1])
        self._switch([USER])
        self.assertIn("WG-Gesucht", self._tap("hcard:src")[1])

    def test_hint_in_the_wizard_question(self):
        for value, shown in ((None, False), ([USER], True)):
            self._switch(value)
            query = mock.MagicMock()
            housing_monitor._ask_property_types(query, {}, "ru", USER)
            self.assertEqual("WG-Gesucht" in query.edit_message_text.call_args[0][0], shown)


# Не повторювати успадковані тести картки: вони вже йдуть у test_housing_card.
for _name in dir(card_tests.HousingCardTest):
    if _name.startswith("test_"):
        setattr(CardTests, _name, None)


if __name__ == "__main__":
    unittest.main()
