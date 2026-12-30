"""«Показувати й кімнати в WG» одним дотиком і вимикач "paid" (30.12.2026). База тимчасова, мережі немає."""

import unittest
from types import SimpleNamespace
from unittest import mock

import i18n
from tests import test_housing_card as card_tests
from user_handlers import housing_card, housing_monitor as hm, housing_wg_link as link, housing_wg_rooms as rooms
from user_jobs import housing_area, housing_search_store, housing_tier, sublet, wggesucht_matching as matching

USER, OTHER = card_tests.USER, card_tests.USER + 1
ROOM = {"kind": "room", "region": "potsdam", "district": "Golm", "price_warm_eur": 450.0, "area_m2": 14.0}
FLAT = {"kind": "flat", "region": "potsdam", "district": "Golm", "price_warm_eur": 650.0, "area_m2": 55.0, "rooms": 2.0}
SMALL_FLAT = dict(FLAT, area_m2=30.0)


class RoomsTests(card_tests.HousingCardTest):
    """setUp і заглушки — з тестів картки; самі ті тести тут не повторюємо."""

    def setUp(self):
        super().setUp()
        self.enabled = {USER, OTHER}
        for patch in (
            mock.patch.object(link, "source_enabled", side_effect=lambda uid: int(uid or 0) in self.enabled),
            mock.patch.object(link, "enabled", return_value=False),
            mock.patch.object(i18n, "get_lang", return_value="ru"),
            mock.patch.object(sublet, "DBSession", housing_search_store.DBSession),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def make(self, active=True, owner=USER, **criteria):
        base = {"districts": [], "property_types": [], "max_price_warm_eur": 700}
        return housing_card.create_search(owner, dict(base, **criteria), ["immowelt", "immoscout"], [], active)

    def press(self, data, user_id=USER):
        message = card_tests.FakeMessage(user_id=user_id)
        query = SimpleNamespace(data=data, answer=mock.Mock(), edit_message_text=mock.Mock(),
                                edit_message_reply_markup=mock.Mock(), message=message)
        update = SimpleNamespace(callback_query=query, effective_message=message,
                                 effective_user=SimpleNamespace(id=user_id))
        with mock.patch.object(hm, "ALLOWED_USER_IDS", {USER, OTHER}):
            housing_card.handle_callback(update, self.context)
        if message.replies:
            return message.replies[-1][0], message.replies[-1][1]["reply_markup"], query
        if query.edit_message_text.called:
            call = query.edit_message_text.call_args
            return call.args[0], call.kwargs["reply_markup"], query
        return "", None, query

    def criteria(self, search_id):
        return housing_search_store.get_any(search_id)["criteria"]

    @staticmethod
    def datas(markup):
        return [button.callback_data for row in markup.inline_keyboard for button in row]

    def others(self):
        """Усе, що читають інші площадки: записи Immowelt і ImmoScout24."""
        return (repr(sorted(self.immowelt.filters.items())),
                repr(hm._LOCAL_SOURCE_MODULES["immoscout"][0].list_filters()))

    def test_empty_types_get_rooms_and_lose_nothing(self):
        sid = self.make()
        before, others = self.criteria(sid), self.others()
        self.assertFalse(matching.matches(ROOM, before, False))
        text, markup, query = self.press("hcard:wra:n")
        after = self.criteria(sid)
        self.assertTrue(matching.matches(ROOM, after, False))
        self.assertTrue(matching.matches(FLAT, after, False))
        self.assertEqual({k: v for k, v in after.items() if k != "wg_rooms"}, before)
        self.assertEqual(self.others(), others)
        self.assertFalse(sublet.wants_rooms(USER))              # інші площадки кімнат не надсилають
        self.assertFalse(matching.matches(dict(FLAT, to_date=object()), after, False))
        self.assertIn("до 700 €", text)
        query.edit_message_reply_markup.assert_called_once()    # кнопки новини прибрано, текст лишився
        query.edit_message_text.assert_not_called()
        self.press(self.datas(markup)[0])
        self.assertEqual(self.criteria(sid), before)            # рівно як було

    def test_pressing_twice_is_safe(self):
        sid = self.make()
        self.press("hcard:wra:n")
        once = self.criteria(sid)
        text, _markup, _query = self.press("hcard:wra:n")
        self.assertEqual(self.criteria(sid), once)
        self.assertIn("включены", text)
        self.press("hcard:wrz")
        self.press("hcard:wrz")
        self.assertNotIn("wg_rooms", self.criteria(sid))

    def test_explicit_rooms_stay_and_can_be_hidden_and_returned(self):
        sid = self.make(property_types=["room"])
        self.press("hcard:wra:n")
        self.assertEqual(self.criteria(sid)["property_types"], ["room"])
        self.assertNotIn("wg_rooms", self.criteria(sid))
        self.press(f"hcard:wrz:{sid}")
        self.assertFalse(matching.matches(ROOM, self.criteria(sid), True))
        self.assertEqual(self.criteria(sid)["property_types"], ["room"])
        self.press("hcard:wra")
        self.assertTrue(matching.matches(ROOM, self.criteria(sid), True))

    def test_minimum_area_is_for_flats_only_and_we_say_so(self):
        for area in (35, 50, 80):
            sid = self.make(min_area_m2=area)
            text, _markup, _query = self.press("hcard:wra:n")
            criteria = self.criteria(sid)
            self.assertTrue(matching.matches(ROOM, criteria, False), area)
            self.assertFalse(matching.matches(SMALL_FLAT, criteria, False), area)
            self.assertIn("минимальную площадь", text)
            self.assertEqual(criteria["min_area_m2"], area)
            housing_search_store.delete(sid, USER)

    def test_no_note_about_area_when_there_is_none(self):
        self.make()
        self.assertNotIn("минимальную площадь", self.press("hcard:wra:n")[0])

    def test_two_searches_paused_one_is_left_alone(self):
        first, second, third = self.make(), self.make(max_price_warm_eur=900, property_types=["apartment"]), self.make(active=False)
        text, markup, _query = self.press("hcard:wra:n")
        self.assertTrue(self.criteria(first)["wg_rooms"])
        self.assertTrue(self.criteria(second)["wg_rooms"])
        self.assertNotIn("wg_rooms", self.criteria(third))
        self.assertIn("до 700 €", text)
        self.assertIn("до 900 €", text)
        self.assertIn("На паузе", text)
        self.assertEqual(self.datas(markup)[0], f"hcard:wrz:{first}.{second}")

    def test_only_paused(self):
        sid = self.make(active=False)
        text, _markup, _query = self.press("hcard:wra:n")
        self.assertIn("на паузе", text)
        self.assertNotIn("wg_rooms", self.criteria(sid))

    def test_no_search_offers_to_create_one(self):
        text, markup, _query = self.press("hcard:wra:n")
        self.assertIn("нет фильтра", text)
        self.assertEqual(self.datas(markup), ["housing:self_add"])

    def test_unknown_state_changes_nothing(self):
        sid = self.make()
        with mock.patch.object(hm, "user_searches", return_value=[]):
            text, _markup, _query = self.press("hcard:wra:n")
        self.assertIn("Нажмите ещё раз", text)
        self.assertNotIn("wg_rooms", self.criteria(sid))

    def test_someone_elses_search_is_untouched(self):
        mine, foreign = self.make(), self.make(owner=OTHER, property_types=["room"])
        self.press("hcard:wra:n")
        self.press(f"hcard:wrz:{foreign}.{mine}")
        self.assertNotIn("wg_rooms", self.criteria(foreign))
        self.assertFalse(housing_search_store.set_criteria_key(foreign, USER, "wg_rooms", False))

    def test_place_outside_and_berlin(self):
        away = self.make(area=housing_area.find("Cottbus")[0])
        text, _markup, _query = self.press("hcard:wra:n")
        self.assertIn("только в Потсдаме и Берлине", text)
        self.assertNotIn("wg_rooms", self.criteria(away))
        berlin = self.make(area=housing_area.find("Berlin")[0])
        self.assertFalse(matching.region_wanted("berlin", self.criteria(berlin)))
        text, _markup, _query = self.press("hcard:wra:n")
        self.assertIn("не все новые", text)
        self.assertTrue(matching.region_wanted("berlin", self.criteria(berlin)))

    def test_without_subscription_nothing_is_promised(self):
        sid = self.make()
        self.enabled = set()
        text, markup, _query = self.press("hcard:wra:n")
        self.assertIn("подписка", text)
        self.assertEqual(self.datas(markup), ["housing:pay:start"])
        self.assertNotIn("wg_rooms", self.criteria(sid))

    def test_dismiss_only_removes_the_buttons(self):
        sid = self.make()
        before = self.criteria(sid)
        text, _markup, query = self.press("hcard:wrn")
        self.assertEqual(text, "")
        query.edit_message_reply_markup.assert_called_once()
        self.assertEqual(self.criteria(sid), before)

    def test_the_card_has_the_same_button(self):
        sid = self.make(min_area_m2=50)
        others = self.others()
        self.context.user_data["hcard"] = {"sid": sid}
        _text, markup, _query = self.press("hcard:open")
        self.assertIn("hcard:wr1", self.datas(markup))
        text, markup, _query = self.press("hcard:wr1")
        self.assertTrue(self.criteria(sid)["wg_rooms"])
        self.assertIn("Комнаты в WG включены", text)
        self.assertIn("hcard:wr0", self.datas(markup))
        self.press("hcard:wr0")
        self.assertNotIn("wg_rooms", self.criteria(sid))
        self.assertEqual(self.others(), others)
        self.enabled = set()
        self.assertNotIn("hcard:wr1", self.datas(self.press("hcard:open")[1]))

    def test_choice_survives_changing_the_card(self):
        sid = self.make()
        self.press("hcard:wra:n")
        self.context.user_data["hcard"] = {"sid": sid}
        self.press("hcard:v:max_price_warm_eur:900")
        self.assertTrue(self.criteria(sid)["wg_rooms"])
        self.assertEqual(self.criteria(sid)["max_price_warm_eur"], 900)

    def test_every_language_has_every_word(self):
        search = {"criteria": {"max_price_eur": 500, "min_area_m2": 50, "area": housing_area.find("Berlin")[0]}}
        for lang in i18n.SUPPORTED_LANGS:
            text = "\n".join(rooms.details([(1, search)], lang))
            self.assertNotIn("[[", text)
            self.assertNotIn("{", text)

    def test_many_searches_fit_into_a_button(self):
        data = rooms._off_data({"search_id": 100000 + i} for i in range(20))
        self.assertLessEqual(len(data), 64)


# Тести картки виконуються у своєму файлі; тут потрібен лише їхній setUp.
for _name in [name for name in dir(card_tests.HousingCardTest) if name.startswith("test_")]:
    setattr(RoomsTests, _name, None)


class GateTests(unittest.TestCase):
    def test_chosen_room_passes_the_common_sublet_rule(self):
        gate = housing_tier.DeliveryGate.__new__(housing_tier.DeliveryGate)
        gate._wants_rooms = {USER: False}
        room = {"title": "WG-Zimmer, 3er WG", "area_m2": 14}
        self.assertTrue(gate._sublet_unwanted(USER, room))
        self.assertFalse(gate._sublet_unwanted(USER, dict(room, room_chosen=True)))


class PaidSwitchTests(unittest.TestCase):
    def setUp(self):
        self.paid, self.clock = {USER}, 1000.0
        self.load = mock.Mock(side_effect=lambda: set(self.paid))
        self.cfg = {"housing_wg_source": "paid", "housing_wg_link": "paid"}
        for patch in (
            mock.patch.object(housing_tier, "premium_user_ids", self.load),
            mock.patch.object(link.time, "monotonic", side_effect=lambda: self.clock),
            mock.patch.object(link.switches, "_file_cfg", side_effect=lambda: self.cfg),
            mock.patch.dict(link._paid, {"at": None, "ids": frozenset()}),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_paid_people_only_and_the_list_is_asked_once_a_minute(self):
        for _ in range(50):
            self.assertTrue(link.source_enabled(USER))
            self.assertTrue(link.enabled(USER))
            self.assertFalse(link.source_enabled(OTHER))
        self.assertEqual(self.load.call_count, 1)
        self.assertFalse(link.source_enabled(None))
        self.assertFalse(link.source_enabled(0))

    def test_new_paid_gets_it_and_expired_loses_it(self):
        self.assertFalse(link.source_enabled(OTHER))
        self.paid = {OTHER}
        self.clock += 61
        self.assertTrue(link.source_enabled(OTHER))
        self.assertFalse(link.source_enabled(USER))

    def test_off_works_at_once(self):
        self.assertTrue(link.source_enabled(USER))
        self.cfg = {"housing_wg_source": False}
        self.assertFalse(link.source_enabled(USER))

    def test_database_error_keeps_the_previous_list(self):
        self.assertTrue(link.source_enabled(USER))
        self.load.side_effect = RuntimeError("locked")
        self.clock += 61
        self.assertTrue(link.source_enabled(USER))


if __name__ == "__main__":
    unittest.main()
