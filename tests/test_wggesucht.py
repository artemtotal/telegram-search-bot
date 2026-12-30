"""Джерело WG-Gesucht (30.12.2026): розбір, підбір, межі обходу, доставка. Уся розмітка й дані вигадані, мережі немає."""

import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import i18n
from database import Base
from user_handlers import housing_wg_link as link
from user_jobs import (
    housing_area, housing_photo_fallback, housing_tier, wggesucht_matching as matching, wggesucht_monitor as monitor,
    wggesucht_parser as parser, wggesucht_store as store,
)

USER, OTHER = 501, 502
ROBOTS = "User-agent: *\nDisallow: /api/\nDisallow: /agb.html\n"
ROOM_ONLY = {"property_types": ["room"]}


def card(key, title="Helles Zimmer mit Balkon", path="wg-zimmer-in-Potsdam-Babelsberg", price="450 &euro;", size="16 m&sup2;",
         kind="3er WG", city="Potsdam", district="Babelsberg", dates="01.02.2030", living="2 Frauen", wanted="1\nMann",
         classes="wgg-list-card offer_list_item  ", image="https://img.wg-gesucht.de/media/x.small.jpg"):
    mates = f'''<div id="flatmates-{key}" class="display-none"><div>Ihre zukünftigen Mitbewohner</div>
        <span class="material-symbols-outlined ms-fill" aria-hidden="true">woman</span> {living}
        <div>Freier Platz</div><span class="material-symbols-outlined x" aria-hidden="true">man</span>{wanted}</div>
        <div class="asset_favourite auth_required"></div>''' if living else ""
    return f'''<a
        id="liste-details-ad-{key}" class="{classes}" data-id="{key}" href="/{path}.{key}.html" aria-label="x">
      <img src="img/d.gif" data-src="{image}">{mates}
      <div id="card-1-price"><span class="card-main-text">{price}</span><span class="card-subtitle">/Monat</span>
        <span class="material-symbols-outlined ms-20px" aria-hidden="true">straighten</span><span class="card-subtitle">{size}</span></div>
      <span class="card-main-text card-offer-title-text" title="t">{title}</span>
      <div id="card-1-details" class="d" title="t"><span ><span class="text-nowrap">
        <span class="material-symbols-outlined ms-16px" aria-hidden="true">bedroom_child</span> {kind}</span>
        <span class="text-nowrap"><span class="material-symbols-outlined ms-16px" aria-hidden="true">map</span>
        {city}</span> {district}
        <span class="text-nowrap"><span class="material-symbols-outlined ms-16px" aria-hidden="true">location_on</span>
        Musterweg 7</span></span></div>
      <div id="card-1-dates" class="a"><span>{dates}</span></div>
      <div class="user-name" title="Max Mustermann">Max Mustermann</div></a><div class="printonly">Musterweg 7</div>'''


def page(*cards):
    return "<html><title>WG-Zimmer</title>recaptcha.net " + "".join(cards) + "</html>"


def parse_one(**kwargs):
    region = kwargs.pop("region", "potsdam")
    found = parser.parse_page(page(card("1001", **kwargs)), region)["listings"]
    return found[0] if found else None


def flat(**kwargs):
    base = dict(path="wohnungen-in-Potsdam-Golm", kind="2-Zimmer-Wohnung", living="", district="Golm", title="Wohnung")
    return parse_one(**dict(base, **kwargs))


class ParserTests(unittest.TestCase):
    def test_room_facts(self):
        item = parse_one(dates="01.02.2030 - 31.05.2030")
        self.assertEqual((item["kind"], item["price_warm_eur"], item["area_m2"], item["wg_size"]), ("room", 450.0, 16.0, 3))
        self.assertEqual((item["district"], item["living"], item["wanted"]), ("Babelsberg", "w2", "m1"))
        self.assertEqual((item["from_date"], item["to_date"]), (date(2030, 2, 1), date(2030, 5, 31)))
        self.assertEqual(item["tags"], "balcony,bright")
        self.assertEqual(item["detail_url"], "https://www.wg-gesucht.de/wg-zimmer-in-Potsdam-Babelsberg.1001.html")

    def test_flat_facts(self):
        item = flat(price="1.130 &euro;", size="50,5 m&sup2;", kind="2,5-Zimmer-Wohnung")
        self.assertEqual((item["kind"], item["price_warm_eur"], item["area_m2"], item["rooms"]), ("flat", 1130.0, 50.5, 2.5))

    def test_no_names_streets_or_ad_text_are_taken(self):
        text = repr(parse_one(title="Zimmer bei Erika, Tel. 0331 5550100, Balkon"))
        for private in ("Mustermann", "Musterweg", "Erika", "5550100"):
            self.assertNotIn(private, text)

    def test_free_text_instead_of_a_district_is_not_kept(self):
        for text in (".", "0331 5550100", "Anruf bei max@example.org", "x" * 41):
            self.assertEqual(parse_one(district=text)["district"], "", text)
        self.assertEqual(store.neutral_address({"region": "potsdam", "district": "Potsdam West"}), "Potsdam West")
        self.assertEqual(store.neutral_address({"region": "potsdam", "district": "Golm"}), "Potsdam, Golm")

    def test_unwanted_offers_are_dropped(self):
        for title in ("Tausche Zimmer gegen Wohnung", "Wohnungsswap", "Ich suche ein Zimmer", "Suche WG in Potsdam",
                      "Student sucht Zimmer", "Ein Bett ist frei", "Bedspace in shared room", "*Reserviert* Zimmer"):
            self.assertIsNone(parse_one(title=title), title)
        for title in ("WG sucht Mitbewohner", "Suche Nachmieter für Zimmer", "Wir suchen eine Mitbewohnerin"):
            self.assertIsNotNone(parse_one(title=title), title)

    def test_a_few_days_are_not_housing(self):
        self.assertIsNone(parse_one(dates="01.02.2030 - 08.02.2030"))
        self.assertIsNotNone(parse_one(dates="01.02.2030 - 28.02.2030"))

    def test_partner_ads_are_dropped(self):
        self.assertIsNone(parse_one(classes="wgg-list-card offer_list_item campaign_click "))

    def test_only_pictures_of_the_portal(self):
        self.assertIsNone(parse_one(image="https://example.org/x.jpg")["cover_image_url"])

    def test_contradictory_furniture_is_not_guessed(self):
        self.assertEqual(parse_one(title="möbliert oder unmöbliert")["tags"], "")
        self.assertEqual(parse_one(title="Teilmöbliertes Zimmer")["tags"], "part_furnished")

    def test_empty_page_is_an_error_and_human_check_is_seen(self):
        with self.assertRaises(parser.PageError):
            parser.parse_page("<html></html>", "potsdam")
        self.assertTrue(parser.is_human_check("<title>Bitte bestätigen Sie, dass Sie ein Mensch sind</title>"))
        self.assertFalse(parser.is_human_check(page(card("1"))))


class MatchingTests(unittest.TestCase):
    def test_room_goes_only_to_those_who_chose_rooms(self):
        room = parse_one()
        self.assertTrue(matching.matches(room, ROOM_ONLY, True))
        for types in ([], ["apartment"], ["house"]):
            self.assertFalse(matching.matches(room, {"property_types": types}, True), types)

    def test_temporary_flat_follows_the_common_rule(self):
        temporary, normal = flat(dates="01.02.2030 - 31.05.2030"), flat()
        self.assertTrue(matching.matches(normal, {}, False))
        self.assertFalse(matching.matches(temporary, {}, False))
        self.assertTrue(matching.matches(temporary, {}, True))
        self.assertFalse(matching.matches(normal, ROOM_ONLY, True))

    def test_price_and_area(self):
        room = parse_one()
        self.assertTrue(matching.matches(room, dict(ROOM_ONLY, max_price_warm_eur=450), True))
        self.assertFalse(matching.matches(room, dict(ROOM_ONLY, max_price_warm_eur=449), True))
        self.assertFalse(matching.matches(room, dict(ROOM_ONLY, max_price_eur=300), True))
        self.assertTrue(matching.matches(room, dict(ROOM_ONLY, min_area_m2=50), True))     # межа — для квартир
        self.assertFalse(matching.matches(room, dict(ROOM_ONLY, max_area_m2=15), True))
        self.assertFalse(matching.matches(flat(size="40 m&sup2;"), {"min_area_m2": 50}, True))
        self.assertTrue(matching.matches(room, dict(ROOM_ONLY, min_rooms=2), True))

    def test_place_is_never_guessed(self):
        berlin, werder = housing_area.find("Berlin")[0], housing_area.find("Werder (Havel)")[0]
        potsdam = parse_one()
        self.assertTrue(matching.place_matches(potsdam, {}))
        self.assertFalse(matching.place_matches(potsdam, {"area": berlin}))
        self.assertFalse(matching.place_matches(potsdam, {"area": werder}))
        neighbour = parse_one(district="Stahnsdorf")
        self.assertFalse(matching.place_matches(neighbour, {}))
        self.assertTrue(matching.place_matches(neighbour, {"area": housing_area.find("Stahnsdorf")[0]}))

    def test_berlin_bezirke(self):
        berlin = housing_area.find("Berlin")[0]
        pankow = dict(berlin, bezirke=["Pankow"])
        known = parse_one(region="berlin", city="Berlin", district="Prenzlauer Berg", path="wg-zimmer-in-Berlin")
        unknown = parse_one(region="berlin", city="Berlin", district="Irgendwo", path="wg-zimmer-in-Berlin")
        self.assertTrue(matching.place_matches(known, {"area": pankow}))
        self.assertFalse(matching.place_matches(known, {"area": dict(berlin, bezirke=["Mitte"])}))
        self.assertTrue(matching.place_matches(unknown, {"area": berlin}))
        self.assertFalse(matching.place_matches(unknown, {"area": pankow}))
        self.assertFalse(matching.place_matches(known, {}))

    def test_every_ortsteil_points_to_a_real_bezirk(self):
        self.assertEqual(set(matching._ORTSTEILE), set(housing_area.berlin_bezirke()))

    def test_potsdam_districts(self):
        self.assertTrue(matching.place_matches(parse_one(), {"districts": ["Babelsberg"]}))
        self.assertFalse(matching.place_matches(parse_one(), {"districts": ["Golm"]}))
        self.assertTrue(matching.place_matches(parse_one(district="Waldstadt"), {"districts": ["Waldstadt I"]}))
        self.assertFalse(matching.place_matches(parse_one(district=""), {"districts": ["Golm"]}))

    def test_berlin_is_read_only_for_room_seekers_there(self):
        berlin = housing_area.find("Berlin")[0]
        self.assertFalse(matching.region_wanted("berlin", {"area": berlin}))
        self.assertFalse(matching.region_wanted("berlin", ROOM_ONLY))
        self.assertTrue(matching.region_wanted("berlin", dict(ROOM_ONLY, area=berlin)))
        self.assertFalse(matching.region_wanted("potsdam", dict(ROOM_ONLY, area=berlin)))
        self.assertTrue(matching.region_wanted("potsdam", {}))

    def test_card_in_every_language(self):
        room = dict(parse_one(dates="01.02.2030 - 31.05.2030"), address="Potsdam, Babelsberg")
        for lang in i18n.SUPPORTED_LANGS:
            for item in (room, dict(flat(), address="Potsdam, Golm"), dict(parse_one(wanted="3 Geschlecht egal"), address="Potsdam")):
                text = matching.format_card(item, lang, today=date(2029, 1, 1))
                self.assertNotIn("[[", text)
                self.assertNotIn("{", text)
                self.assertIn("WG-Gesucht", text)
            self.assertIn("01.02.2030 – 31.05.2030", matching.format_card(room, lang))

    def test_every_tag_has_words(self):
        for lang in i18n.SUPPORTED_LANGS:
            for key in parser.TAG_KEYS:
                self.assertNotIn("[[", i18n.t(f"housing.wgs.tag.{key}", lang))


class FakeSite:
    """Відповіді площадки: robots.txt і сторінки списку. Рахує запити."""

    def __init__(self):
        self.pages = {"potsdam": [page(card("1001"))], "berlin": [page(card("2001", city="Berlin", district="Mitte", path="wg-zimmer-in-Berlin"))]}
        self.calls, self.code, self.robots, self.headers = [], 200, ROBOTS, {}

    def get(self, url):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return SimpleNamespace(status_code=200, text=self.robots, headers={})
        region = "berlin" if "Berlin" in url else "potsdam"
        number = int(url.rsplit(".", 2)[1])
        pages = self.pages[region]
        text = pages[number] if number < len(pages) else "<html></html>"
        return SimpleNamespace(status_code=self.code, text=text, headers=self.headers, encoding="", raise_for_status=lambda: None)

    @property
    def lists(self):
        return [url for url in self.calls if "robots" not in url]


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        session = sessionmaker(bind=self.engine)
        self.site, self.on, self.bot = FakeSite(), {USER}, mock.MagicMock()
        self.now = datetime(2030, 1, 10, 12, 0)
        self.searches = [self.search(1, USER, ROOM_ONLY), self.search(2, OTHER, ROOM_ONLY)]
        self.paused = set()
        gate = mock.MagicMock()
        gate.due.side_effect = lambda *_a, **_k: self.due
        gate.finish.side_effect = lambda text, *_a: text
        gate.keyboard.return_value = None
        self.gate, self.due = gate, True
        from user_handlers import housing_monitor as hm
        for patch in (
            mock.patch.object(store, "DBSession", session),
            mock.patch.object(store, "utc_now", side_effect=lambda: self.now),
            mock.patch.object(monitor, "_get", side_effect=self.site.get),
            mock.patch.object(monitor.time, "sleep"),
            mock.patch.object(monitor, "_enabled", side_effect=lambda user_id: user_id in self.on),
            mock.patch.object(monitor.housing_search_store, "list_all", side_effect=lambda: self.searches),
            mock.patch.object(monitor.sublet, "wants_rooms", return_value=True),
            mock.patch.object(monitor.housing_tier, "premium_user_ids", return_value={USER, OTHER}),
            mock.patch.object(monitor.housing_tier, "is_gone", return_value=False),
            mock.patch.object(monitor.housing_tier, "DeliveryGate", return_value=gate),
            mock.patch.object(monitor.i18n, "get_lang", return_value="ru"),
            mock.patch.object(monitor.admin_digest, "queue"),
            mock.patch.object(monitor.alert_cooldown, "due", return_value=True),
            mock.patch.object(monitor.alert_cooldown, "mark"),
            mock.patch.object(hm, "user_searches", side_effect=lambda uid: [s for s in self.searches if s["user_id"] == uid]),
            mock.patch.object(hm, "_search_paused", side_effect=lambda s: s["search_id"] in self.paused),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        monitor._robots.update(at=0.0, parser=None)

    @staticmethod
    def search(search_id, user_id, criteria):
        return {"search_id": search_id, "user_id": user_id, "criteria": criteria, "members": [], "coops": []}

    def scan(self, minutes=25):
        self.now += timedelta(minutes=minutes)
        self.site.calls.clear()
        self.bot.reset_mock()
        return monitor.check_job(SimpleNamespace(bot=self.bot))

    def show(self, *keys, region="potsdam"):
        self.site.pages[region] = [page(*[card(key) for key in keys])]

    def test_nobody_enabled_means_no_requests(self):
        self.on.clear()
        self.assertEqual(self.scan()["enabled"], 0)
        self.assertEqual(self.site.calls, [])

    def test_first_pass_is_silent_then_only_new_ones_come_once(self):
        self.site.pages["potsdam"] = [page(card("1001")), page(card("1002"))]
        self.assertEqual(self.scan()["sent"], 0)
        self.assertEqual(len(self.site.lists), 3)        # дві сторінки й порожня за ними
        self.show("1003", "1002", "1001")                # 1002 «оновили», воно сплило нагору
        self.assertEqual(self.scan()["sent"], 1)
        self.assertEqual(len(self.site.lists), 1)
        self.assertEqual(self.bot.send_photo.call_args.kwargs["chat_id"], USER)
        self.assertEqual(self.scan()["sent"], 0)

    def test_message_links_to_the_original_and_names_the_source(self):
        self.scan()
        self.show("1003")
        self.scan()
        sent = self.bot.send_photo.call_args.kwargs
        self.assertIn("Источник: WG-Gesucht", sent["caption"])
        self.assertTrue(sent["reply_markup"].inline_keyboard[0][0].url.endswith(".1003.html"))
        self.assertTrue(sent["photo"].startswith("https://img.wg-gesucht.de/"))

    def test_rooms_button_brings_rooms_past_the_common_sublet_rule(self):
        self.searches = [self.search(1, USER, {"property_types": [], "wg_rooms": True, "min_area_m2": 50})]
        monitor.sublet.wants_rooms.return_value = False
        self.scan()
        self.show("1003")
        self.assertEqual(self.scan()["sent"], 1)
        self.assertIs(self.gate.due.call_args.args[1]["room_chosen"], True)

    def test_refused_photo_falls_back_to_text(self):
        self.scan()
        self.show("1003")
        self.bot.send_photo.side_effect = RuntimeError("no picture")
        self.assertEqual(self.scan()["sent"], 1)
        self.bot.send_message.assert_called_once()

    def test_berlin_only_for_a_room_seeker_there(self):
        self.scan()
        self.assertFalse(any("Berlin" in url for url in self.site.calls))
        self.searches.append(self.search(3, USER, dict(ROOM_ONLY, area=housing_area.find("Berlin")[0])))
        self.scan()
        self.assertTrue(any("Berlin" in url for url in self.site.calls))

    def test_bumped_old_ads_of_berlin_are_not_new(self):
        self.searches = [self.search(1, USER, dict(ROOM_ONLY, area=housing_area.find("Berlin")[0]))]
        berlin = dict(city="Berlin", district="Mitte", path="wg-zimmer-in-Berlin")
        self.scan()
        self.site.pages["berlin"] = [page(card("1500", **berlin), card("2002", **berlin))]
        self.assertEqual(self.scan()["sent"], 1)
        self.assertIn(".2002.html", self.bot.send_photo.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url)

    def test_refusal_or_human_check_stops_requests_for_an_hour_and_longer(self):
        self.scan()
        for code, text in ((403, None), (429, None), (302, None), (200, "<title>dass Sie ein Mensch sind</title>")):
            store.record_status("pause", "ok")
            self.site.code = code
            if text:
                self.site.pages["potsdam"] = [text]
            self.assertEqual(self.scan()["ok"], 0, code)
            self.assertEqual(len(self.site.lists), 1, code)       # без повтору
            self.scan(minutes=59)
            self.assertEqual(self.site.calls, [], code)
        self.scan(minutes=2)
        self.assertEqual(len(self.site.lists), 1)
        self.assertEqual(store.pause()[1], 2)
        self.scan(minutes=100)
        self.assertEqual(self.site.calls, [])                     # друга відмова — вже дві години

    def test_long_retry_after_is_respected(self):
        self.site.code, self.site.headers = 429, {"Retry-After": str(5 * 3600)}
        self.scan()
        self.assertEqual(store.pause()[0], self.now + timedelta(hours=5))

    def test_success_clears_the_pause(self):
        self.site.code = 403
        self.scan()
        self.site.code = 200
        self.scan(minutes=61)
        self.assertEqual(store.pause(), (None, 0))

    def test_robots_ban_stops_the_source(self):
        self.site.robots = "User-agent: *\nDisallow: /\n"
        self.assertEqual(self.scan()["ok"], 0)
        self.assertEqual(self.site.lists, [])

    def test_list_pages_are_allowed_by_todays_rules_and_api_is_never_used(self):
        self.scan()
        self.assertTrue(self.site.lists)
        self.assertFalse(any("/api/" in url or "/agb" in url for url in self.site.calls))

    def test_after_a_long_gap_old_ones_are_not_new(self):
        self.scan()
        self.show("1003")
        self.assertEqual(self.scan(minutes=7 * 60)["sent"], 0)
        self.show("1004", "1003")
        self.assertEqual(self.scan()["sent"], 1)

    def test_person_added_later_gets_nothing_old(self):
        self.scan()
        self.show("1003")
        self.scan()
        self.on.add(OTHER)
        self.assertEqual(self.scan()["sent"], 0)
        self.show("1004")
        self.assertEqual(self.scan()["sent"], 2)

    def test_switching_off_works_in_the_middle(self):
        self.scan()
        self.show("1003")
        self.bot.send_photo.side_effect = lambda **_k: self.on.clear()
        self.show("1003", "1004", "1005")
        self.assertEqual(self.scan()["sent"], 1)
        self.scan()
        self.assertEqual(self.site.calls, [])

    def test_paused_search_gets_nothing(self):
        self.scan()
        self.paused.add(1)
        self.show("1003")
        self.assertEqual(self.scan()["sent"], 0)
        self.assertEqual(self.site.calls, [])

    def test_quiet_night_keeps_the_offer_until_morning(self):
        self.scan()
        self.show("1003")
        self.due = False
        self.assertEqual(self.scan()["sent"], 0)
        self.due = True
        self.assertEqual(self.scan(minutes=300)["sent"], 1)

    def test_no_more_than_the_limit_per_scan(self):
        self.scan()
        self.show(*[str(3000 + i) for i in range(20)])
        self.assertEqual(self.scan()["sent"], monitor.MAX_PER_SCAN)

    def test_admin_hears_only_after_a_day_of_failures(self):
        self.scan()
        self.site.code = 500
        self.site.get = None
        with mock.patch.object(monitor, "_get", side_effect=monitor.requests.ConnectionError("down")):
            self.scan()
            monitor.admin_digest.queue.assert_not_called()
            self.scan(minutes=25 * 60)
            monitor.admin_digest.queue.assert_called_once()

    def test_old_rows_are_deleted(self):
        self.scan()
        self.assertEqual(store.known_keys(), {"1001"})
        self.show("1009")
        self.scan(minutes=61 * 24 * 60)
        self.assertEqual(store.known_keys(), {"1009"})


class BoundaryTests(unittest.TestCase):
    def test_request_is_honest_and_never_goes_through_a_proxy(self):
        with mock.patch.object(monitor.requests, "Session") as session:
            monitor._get("https://www.wg-gesucht.de/x")
        made = session.return_value
        self.assertIs(made.trust_env, False)
        kwargs = made.get.call_args.kwargs
        self.assertNotIn("proxies", kwargs)
        self.assertIs(kwargs["allow_redirects"], False)
        self.assertNotIn("Chrome", kwargs["headers"]["User-Agent"])

    def test_interval_is_never_shorter_than_twenty_minutes(self):
        self.assertGreaterEqual(monitor.CHECK_INTERVAL_SECONDS, 20 * 60)
        self.assertGreaterEqual(monitor.PAUSE_MIN, timedelta(hours=1))

    def test_pictures_are_never_downloaded_by_the_bot(self):
        with mock.patch("requests.get") as get:
            self.assertIsNone(housing_photo_fallback.fetch("https://img.wg-gesucht.de/media/x.jpg"))
        get.assert_not_called()

    def test_stored_columns_hold_no_personal_fields(self):
        names = {column.name for column in store.WgGesuchtListing.__table__.columns}
        self.assertFalse(names & {"name", "author", "phone", "street", "description", "text"})

    def test_source_switch_is_separate_and_changes_the_words(self):
        with mock.patch.object(link.switches, "_file_cfg", return_value={"housing_wg_source": [USER]}):
            self.assertTrue(link.source_enabled(USER))
            self.assertFalse(link.source_enabled(OTHER))
            self.assertFalse(link.enabled(USER))
            self.assertIn("бот берёт и с WG-Gesucht", link.hint(USER, "ru"))
            self.assertEqual(link.hint(OTHER, "ru"), "")
            self.assertEqual(link.type_question(OTHER, "ru"), i18n.t("housing.ptype.question", "ru"))
            self.assertEqual(len(link.card_row(ROOM_ONLY, USER, "ru", "x")), 1)
        with mock.patch.object(link.switches, "_file_cfg", return_value={"housing_wg_link": True}):
            self.assertIn("не читает", link.hint(USER, "ru"))
        self.assertIn("бот присылает сам", link.screen(None, "ru", "x", True)[0])

    def test_real_gate_lets_a_room_through_only_to_room_seekers(self):
        gate = housing_tier.DeliveryGate.__new__(housing_tier.DeliveryGate)
        gate._wants_rooms = {USER: True, OTHER: False}
        listing = {"title": store.neutral_title({"kind": "room", "wg_size": 3}), "area_m2": 16}
        self.assertFalse(gate._sublet_unwanted(USER, listing))
        self.assertTrue(gate._sublet_unwanted(OTHER, listing))


if __name__ == "__main__":
    unittest.main()
