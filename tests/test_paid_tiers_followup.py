"""Тарифы, доделки 09.12.2026: строки «бесплатной версии больше нет», предупреждение до даты, переход на другой
тариф без ожидания конца срока, общие поиски второго аккаунта, отзыв приглашения. Внешний ИИ не вызывается."""

import json
import os
import string
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import i18n
from database import HousingAccessUser, HousingEndHint, HousingPayment
from user_handlers import housing_monitor, housing_payment
from user_jobs import (
    housing_access_store, housing_guest_store, housing_pay_store, housing_tier, housing_tiers,
)

try:
    from test_paid_tiers import ADMIN, BOTU, Base_, FREE, GUEST, MAXU, OLD, PLAIN, PLUSU, _user
except ImportError:  # запуск как tests.test_paid_tiers_followup
    from tests.test_paid_tiers import ADMIN, BOTU, Base_, FREE, GUEST, MAXU, OLD, PLAIN, PLUSU, _user

PAST = {"HOUSING_FREE_END": "2020-01-01"}      # бесплатная версия «уже кончилась»
FUTURE = {"HOUSING_FREE_END": "2099-01-01"}


def add_months(dt, n):
    return dt + timedelta(days=30 * n)


class EndedTextsTest(Base_):
    KEYS = [
        "housing.access.expired_free", "housing.trial.stopped", "housing.access.stop_text", "housing.pay.provisional_ended",
        "housing.matches.free_count", "housing.locked.text", "housing.faq.text", "pay.report.warn", "housing.card.only_one_active",
        "housing.card.second_paid", "web.only_one_active", "web.second_paid", "web.free_banner", "housing.free.footer",
        "pay.report.vanished", "housing.digest.missed", "housing.missed.notice", "support.choose", "housing.trial.gone",
    ]

    def test_every_ended_text_exists_in_all_languages_and_is_not_the_old_one(self):
        for key in self.KEYS:
            for lang in ("uk", "ru", "de"):
                ended = i18n._TRANSLATIONS[lang].get(key + ".ended")
                self.assertTrue(ended, (key, lang))
                self.assertNotEqual(ended, i18n._TRANSLATIONS[lang][key], (key, lang))

    def test_ended_texts_say_no_free_version_and_never_promise_a_delay(self):
        for key in self.KEYS:
            for lang, bad in (("ru", "задерж"), ("uk", "затримк"), ("de", "Verzögerung")):
                text = i18n._TRANSLATIONS[lang][key + ".ended"]
                self.assertNotIn(bad, text, (key, lang))
                self.assertNotIn("~2", text, (key, lang))

    def test_tiers_off_or_before_the_date_the_old_text_stays(self):
        old = i18n._TRANSLATIONS["ru"]["housing.access.expired_free"].format(hours=2, price=5)
        self.assertEqual(i18n.t("housing.access.expired_free", "ru", hours=2, price=5), old)       # тарифы выключены
        self.tiers_env(**FUTURE)
        self.assertEqual(i18n.t("housing.access.expired_free", "ru", hours=2, price=5), old)       # дата не прошла

    def test_ended_texts_need_no_other_arguments_than_the_old_ones(self):
        """Лишний {…} в новой строке оставил бы человеку сырой шаблон (i18n.t не падает)."""
        fields = lambda text: {name for _t, name, _f, _c in string.Formatter().parse(text) if name}    # noqa: E731
        for key in self.KEYS:
            if key == "housing.faq.text":
                continue
            for lang in ("uk", "ru", "de"):
                old, new = (fields(i18n._TRANSLATIONS[lang][k]) for k in (key, key + ".ended"))
                extra = {"free_end"} if key == "pay.report.warn" else set()
                self.assertLessEqual(new, old | extra, (key, lang))

    def test_support_text_stops_calling_the_bot_free(self):
        for lang, bad in (("ru", "есплатный"), ("uk", "езкоштовний"), ("de", "kostenlos")):
            self.assertNotIn(bad, i18n._TRANSLATIONS[lang]["support.choose.ended"])

    def test_after_the_date_the_ended_text_is_used_everywhere_even_with_extra_arguments(self):
        self.tiers_env(**PAST)
        text = i18n.t("housing.access.expired_free", "ru", hours=2, price=5)
        self.assertIn("бесплатной версии больше нет", text)
        self.assertNotIn("задерж", text)
        self.assertIn("больше нет", i18n.t("housing.free.footer", "ru", hours=2, price=5))
        self.assertIn("Bot", i18n.t("tier.line.free_ended", "ru"))            # что входит в какой тариф
        for tier_word in ("5 €", "10 €", "15 €"):
            self.assertIn(tier_word, i18n.t("tier.line.free_ended", "uk"))

    def test_faq_keeps_its_other_questions_and_changes_only_the_price_answer(self):
        self.tiers_env(**PAST)
        for lang in ("uk", "ru", "de"):
            old = i18n._TRANSLATIONS[lang]["housing.faq.text"]
            new = i18n._TRANSLATIONS[lang]["housing.faq.text.ended"]
            self.assertEqual(new.count("<b>"), old.count("<b>"), lang)
            self.assertIn("{btn_self_manage}", new)
            self.assertIn("{btn_request_access}", new)
            self.assertNotIn("{p1}", new)
            self.assertIn("Plus", new)

    def test_status_line_for_a_free_person_after_the_date(self):
        self.tiers_env(**PAST)
        line = housing_monitor._tier_line(FREE, "ru")
        self.assertIn("Bot, 5", line)
        self.assertIn("Max, 15", line)


class EndHintTest(Base_):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 20, 12, 0)

    def hint(self, user=FREE, now=None, lang="ru"):
        return housing_tiers.end_hint(user, lang, now or self.now)

    def test_one_line_with_the_date_not_more_often_than_every_three_days(self):
        self.tiers_env()
        first = self.hint()
        self.assertIn("01.01.2027", first)
        self.assertTrue(first.startswith("\n\n"))
        self.assertEqual(first.count("\n"), 2)                                  # одна строка
        self.assertEqual(self.hint(now=self.now + timedelta(days=2, hours=23)), "")
        self.assertIn("01.01.2027", self.hint(now=self.now + timedelta(days=3)))

    def test_each_person_has_their_own_counter(self):
        self.tiers_env()
        self.assertTrue(self.hint(user=FREE))
        self.assertTrue(self.hint(user=PLAIN))
        self.assertEqual(self.hint(user=FREE), "")

    def test_off_by_the_switch_by_tiers_off_and_after_the_date(self):
        self.assertEqual(self.hint(), "")                                       # тарифы выключены
        self.tiers_env(HOUSING_FREE_END_HINT="0")
        self.assertEqual(self.hint(), "")
        self.tiers_env(HOUSING_FREE_END_HINT="1")
        self.assertEqual(self.hint(now=datetime(2026, 12, 31, 23, 0)), "")      # дата прошла
        self.assertTrue(self.hint())

    def test_the_line_is_in_all_languages(self):
        self.tiers_env()
        for lang in ("uk", "ru", "de"):
            self.assertIn("01.01.2027", self.hint(user=100 + len(lang) + ord(lang[0]), lang=lang))

    def test_free_footer_gets_the_line_under_the_flat_once(self):
        self.tiers_env(**FUTURE)
        with mock.patch.object(housing_tier.i18n, "get_lang", return_value="ru"), \
                mock.patch("user_jobs.housing_free_hints.enabled", return_value=False):
            first = housing_tier.free_footer(FREE)
            second = housing_tier.free_footer(FREE)
        self.assertIn("2099", first)
        self.assertNotIn("2099", second)
        self.assertIn("~", second)                                              # прежняя строка про задержку на месте

    def test_without_tiers_the_footer_is_unchanged(self):
        with mock.patch.object(housing_tier.i18n, "get_lang", return_value="ru"), \
                mock.patch("user_jobs.housing_free_hints.enabled", return_value=False):
            text = housing_tier.free_footer(FREE)
        self.assertNotIn("бесплатной версии не будет", text)
        session = self.factory()
        self.assertEqual(session.query(HousingEndHint).count(), 0)
        session.close()


class PlanPurchaseTest(unittest.TestCase):
    NOW = datetime(2027, 3, 1)
    EXP = NOW + timedelta(days=200)

    def plan(self, cur, new, months=1, nxt=None, switch=None, expiry=None):
        return housing_tiers.plan_purchase(cur, nxt, switch, expiry or self.EXP, new, months, self.NOW, add_months)

    def test_nothing_running_is_a_plain_start(self):
        self.assertEqual(housing_tiers.plan_purchase("plus", None, None, None, "max", 1, self.NOW, add_months), ("max", None, None))
        self.assertEqual(housing_tiers.plan_purchase("plus", None, None, self.NOW - timedelta(days=1), "bot", 1, self.NOW, add_months),
                         ("bot", None, None))

    def test_same_tier_is_an_ordinary_renewal(self):
        self.assertEqual(self.plan("plus", "plus"), ("plus", None, None))

    def test_higher_tier_starts_at_once_then_the_rest_of_the_old_one(self):
        self.assertEqual(self.plan("legacy", "max", 3), ("max", "legacy", add_months(self.NOW, 3)))
        self.assertEqual(self.plan("bot", "plus", 1), ("plus", "bot", add_months(self.NOW, 1)))

    def test_lower_tier_waits_for_the_end_of_the_old_term(self):
        self.assertEqual(self.plan("max", "bot", 1), ("max", "bot", self.EXP))

    def test_buying_the_current_part_or_the_tail_of_a_planned_switch(self):
        switch = self.NOW + timedelta(days=30)
        self.assertEqual(self.plan("max", "max", 1, nxt="legacy", switch=switch), ("max", "legacy", add_months(switch, 1)))
        self.assertEqual(self.plan("max", "legacy", 1, nxt="legacy", switch=switch), ("max", "legacy", switch))

    def test_third_tier_collapses_the_rest_to_the_lower_one(self):
        switch = self.NOW + timedelta(days=30)
        # max (до switch) + legacy (хвост), покупают plus: остаток становится legacy, plus ниже legacy -> ждёт конца
        self.assertEqual(self.plan("max", "plus", 1, nxt="legacy", switch=switch), ("legacy", "plus", self.EXP))


class UntilFoundUpgradeTest(Base_):
    """Купивший «пока не найду» (legacy, срок до года) переходит на тариф без ожидания конца пакета."""
    MODULES = Base_.MODULES + (housing_monitor,)

    def setUp(self):
        super().setUp()
        self.tiers_env()
        for p in (
            mock.patch.object(housing_payment, "PAY_CARD", "4111111111111111"),
            mock.patch.object(housing_payment, "ADMIN_ID", ADMIN),
            mock.patch.object(housing_payment, "eur_uah_rate", return_value=50.0),
            mock.patch.object(housing_monitor, "_set_all_filters_active_for_user"),
            mock.patch.object(housing_monitor, "_notify_user_access_granted"),
            mock.patch.object(housing_monitor, "ADMIN_ID", ADMIN),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.context = SimpleNamespace(bot=mock.MagicMock(), bot_data={}, user_data={})
        self.access(OLD, None)                                            # legacy: tier пустой
        session = self.factory()
        self.old_expiry = datetime.utcnow() + timedelta(days=300)
        session.query(HousingAccessUser).get(OLD).expires_at = self.old_expiry
        session.commit()
        session.close()

    def cb(self, data, user_id):
        query = mock.MagicMock()
        query.data = data
        return SimpleNamespace(callback_query=query, effective_user=_user(user_id), effective_message=query.message)

    def buy(self, tier, months, user=OLD):
        housing_payment.handle_callback(self.cb(f"housing:pay:tm:{tier}:{months}", user), self.context)
        session = self.factory()
        pid = session.query(HousingPayment).order_by(HousingPayment.id.desc()).first().id
        session.close()
        housing_payment.handle_callback(self.cb(f"housing:pay:ok:{pid}", ADMIN), self.context)

    def row(self, user=OLD):
        session = self.factory()
        try:
            row = session.query(HousingAccessUser).get(user)
            session.expunge(row)
            return row
        finally:
            session.close()

    def test_the_tier_screen_is_open_to_a_legacy_holder_and_keeps_the_rest_of_the_term(self):
        update = self.cb("housing:pay:start", OLD)
        housing_payment.show_tiers(update, self.context)
        text = update.callback_query.edit_message_text.call_args[0][0]
        self.assertIn("Залишок терміну збережеться", text)

    def test_max_starts_at_once_and_the_legacy_rest_follows(self):
        self.buy("max", 1)
        row = self.row()
        self.assertEqual(housing_tiers.tier_of(OLD), "max")                     # сразу, не ждём конца пакета
        self.assertEqual((row.tier, row.tier_next), ("max", "legacy"))
        self.assertGreater(row.expires_at, self.old_expiry + timedelta(days=25))   # остаток сохранён, месяц добавлен
        self.assertTrue(housing_tiers.can(OLD, housing_tiers.SCAM))
        # через месяц max закончился, остаток идёт как раньше (legacy): папка есть, перевода и проверки нет
        later = row.tier_switch_at + timedelta(seconds=1)
        with mock.patch.object(housing_tiers, "datetime") as dt:
            dt.utcnow.return_value = later
            self.assertEqual(housing_tiers.row_tier(OLD), housing_tiers.LEGACY)
            self.assertEqual(housing_tiers.tier_state(OLD, later), (housing_tiers.LEGACY, None, None))

    def test_before_the_switch_row_tier_is_max(self):
        self.buy("max", 1)
        self.assertEqual(housing_tiers.row_tier(OLD), "max")

    def test_second_account_follows_the_owner_effective_tier(self):
        self.buy("max", 1)
        invite = housing_guest_store.create_invite(OLD)
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "ok")
        row = self.row()
        self.assertTrue(housing_guest_store.is_active_guest(GUEST))
        # после перехода на legacy подписка на двоих у владельца больше не действует
        later = row.tier_switch_at + timedelta(seconds=1)
        with mock.patch("user_jobs.housing_guest_store.datetime") as gd, mock.patch.object(housing_tiers, "datetime") as td:
            gd.utcnow.return_value = td.utcnow.return_value = later
            self.assertFalse(housing_guest_store.is_active_guest(GUEST))

    def test_lower_tier_bought_by_a_max_holder_waits(self):
        self.buy("max", 1)
        self.buy("bot", 1)
        row = self.row()
        # было: max (1 мес) -> legacy; bot ниже legacy: остаток сводится к legacy, bot ждёт конца
        self.assertEqual(row.tier, "legacy")
        self.assertEqual(row.tier_next, "bot")
        self.assertEqual(housing_tiers.tier_of(OLD), housing_tiers.LEGACY)

    def sent_texts(self):
        return [c.kwargs.get("text", "") for c in self.context.bot.send_message.call_args_list]

    def test_max_payment_hands_the_owner_the_friend_link_right_away(self):
        from user_handlers import housing_max
        with mock.patch.object(housing_max, "_invite_link", return_value="https://t.me/bot?start=gsAAA"):
            self.buy("max", 1)
        texts = [t for t in self.sent_texts() if "gsAAA" in t]
        self.assertEqual(len(texts), 1)
        self.assertIsNotNone(housing_guest_store.current_for_owner(OLD))

    def test_other_tiers_do_not_get_the_friend_link(self):
        from user_handlers import housing_max
        with mock.patch.object(housing_max, "_invite_link", return_value="https://t.me/bot?start=gsAAA"):
            self.buy("plus", 1)
        self.assertFalse([t for t in self.sent_texts() if "gsAAA" in t])

    def test_the_friend_gets_the_same_max_until_the_owner_term_ends(self):
        self.buy("max", 1)
        invite = housing_guest_store.create_invite(OLD)
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "ok")
        for feature in (housing_tiers.LETTER, housing_tiers.MAPPE, housing_tiers.REPLY, housing_tiers.SCAM, housing_tiers.SITE):
            self.assertTrue(housing_tiers.can(GUEST, feature), feature)
        self.assertFalse(housing_tiers.can(GUEST, housing_tiers.INVITE))      # третьего пригласить нельзя
        self.assertIsNone(housing_tiers.search_limit(GUEST))
        for lang in ("uk", "ru", "de"):
            text = i18n._TRANSLATIONS[lang]["tier.guest.invite"]
            self.assertIn("Max", text)
            self.assertIn("{link}", text)

    def test_same_tier_renewal_changes_nothing_but_the_term(self):
        self.access(MAXU, "max")
        before = self.row(MAXU).expires_at
        self.buy("max", 3, MAXU)
        row = self.row(MAXU)
        self.assertEqual((row.tier, row.tier_next, row.tier_switch_at), ("max", None, None))
        self.assertGreater(row.expires_at, before + timedelta(days=85))


class SharedSearchesTest(Base_):
    def setUp(self):
        super().setUp()
        self.tiers_env()
        self.access(MAXU, "max")
        self.invite = housing_guest_store.create_invite(MAXU)
        housing_guest_store.accept(self.invite.code, GUEST)
        self.owner_searches = [{"search_id": 7, "user_id": MAXU, "criteria": {}, "items": [], "members": [], "coops": []}]

    def shared(self, user):
        with mock.patch.object(housing_monitor, "user_searches", return_value=self.owner_searches) as call:
            result = housing_monitor.shared_searches(user)
        return result, call

    def test_guest_sees_the_owner_searches(self):
        result, call = self.shared(GUEST)
        self.assertEqual([s["search_id"] for s in result], [7])
        call.assert_called_once_with(MAXU)

    def test_the_owner_and_others_have_no_shared_searches(self):
        for user in (MAXU, PLAIN, FREE):
            self.assertEqual(self.shared(user)[0], [])

    def test_tiers_off_nothing_is_shared(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertEqual(self.shared(GUEST)[0], [])

    def test_after_the_owner_revokes_the_guest_sees_nothing(self):
        self.assertTrue(housing_guest_store.revoke(MAXU))
        self.assertEqual(self.shared(GUEST)[0], [])

    def test_bot_list_for_a_guest_shows_the_shared_block(self):
        with mock.patch.object(housing_monitor, "user_searches", return_value=self.owner_searches), \
                mock.patch("user_handlers.housing_card.card_text", return_value="CARD7"):
            text = housing_monitor._shared_text(GUEST, "ru")
        self.assertIn("Общие поиски", text)
        self.assertIn("CARD7", text)
        self.assertEqual(housing_monitor._shared_text(PLAIN, "ru"), "")

    def test_the_text_exists_in_all_languages(self):
        for lang in ("uk", "ru", "de"):
            self.assertIn("tier.guest.shared_title", i18n._TRANSLATIONS[lang])


class RevokeInviteTest(Base_):
    def test_owner_can_cancel_an_unused_link_and_it_stops_working(self):
        self.tiers_env()
        self.access(MAXU, "max")
        invite = housing_guest_store.create_invite(MAXU)
        self.assertTrue(housing_guest_store.revoke(MAXU))
        self.assertEqual(housing_guest_store.accept(invite.code, GUEST), "unknown")
        self.assertIsNone(housing_guest_store.current_for_owner(MAXU))

    def test_revoke_button_is_there_for_the_invite_and_for_the_guest(self):
        sent = []
        self.tiers_env()
        self.access(MAXU, "max")
        with mock.patch.object(housing_max, "_send", side_effect=lambda bot, uid, text, kb=None, **kw: sent.append(kb)), \
                mock.patch.object(housing_max, "_invite_link", return_value="https://t.me/x?start=gsAAA"):
            housing_max.show_guest(mock.MagicMock(), MAXU)
            invite_buttons = [b.callback_data for row in sent[-1].inline_keyboard for b in row]
            housing_guest_store.accept(housing_guest_store.current_for_owner(MAXU).code, GUEST)
            housing_max.show_guest(mock.MagicMock(), MAXU)
            guest_buttons = [b.callback_data for row in sent[-1].inline_keyboard for b in row]
        self.assertIn("housing:max:grevoke", invite_buttons)
        self.assertIn("housing:max:grevoke", guest_buttons)


class SiteBridgeTest(Base_):
    MODULES = Base_.MODULES

    def setUp(self):
        super().setUp()
        self.tiers_env()
        self.access(OLD, None)
        self.access(MAXU, "max")
        self.access(BOTU, "bot")
        self.access(PLUSU, "plus")
        import site_bridge
        self.bridge = site_bridge

    def test_the_plan_tells_whether_the_site_is_open(self):
        from site_bridge import housing
        with mock.patch.dict(os.environ, FUTURE):
            self.assertTrue(housing.plan(FREE, "uk", {})["site_open"])        # бесплатному до даты открыт
            self.assertFalse(housing.plan(BOTU, "uk", {})["site_open"])       # тариф bot: без сайта
        with mock.patch.dict(os.environ, PAST):
            self.assertFalse(housing.plan(FREE, "uk", {})["site_open"])       # бесплатному после даты закрыт
            self.assertTrue(housing.plan(PLUSU, "uk", {})["site_open"])
            self.assertTrue(housing.plan(OLD, "uk", {})["site_open"])
            self.assertTrue(housing.plan(MAXU, "uk", {})["site_open"])

    def test_the_tier_lock_is_marked_for_the_site(self):
        with mock.patch.dict(os.environ, PAST):
            with self.assertRaises(self.bridge.Paywall) as cm:
                self.bridge._tier_gate("housing", "feed", FREE, "uk")
        self.assertEqual(cm.exception.extra, {"feature": "site", "tier": True})
        self.assertIn("Plus", cm.exception.message)

    def test_old_locks_are_not_marked(self):
        self.assertNotIn("tier", self.bridge.Paywall("letter", "x").extra)

    def info(self, uid):
        from site_bridge import pay
        with mock.patch.object(housing_payment, "enabled", return_value=True),                 mock.patch.object(housing_payment, "eur_uah_rate", return_value=50.0),                 mock.patch.object(housing_payment, "ADMIN_ID", ADMIN):
            return pay.info(uid, "ru", {})

    def test_pay_info_has_tiers_and_the_current_tier(self):
        data = self.info(PLUSU)
        self.assertEqual([t["code"] for t in data["tiers"]], ["bot", "plus", "max"])
        self.assertEqual((data["tier"], data["tier_name"], data["packages"]), ("plus", "Plus", []))
        self.assertIsNone(data["tier_next"])

    def test_every_tier_card_carries_its_feature_lines_and_the_plan_has_prices(self):
        from site_bridge import housing, pay
        cards = {t["code"]: t for t in pay._tiers("ru", 50.0)}
        self.assertEqual((len(cards["bot"]["features"]), len(cards["plus"]["features"]), len(cards["max"]["features"])), (4, 6, 6))
        self.assertFalse(any(line.startswith("▫") for line in cards["plus"]["features"]))
        plan = housing.plan(BOTU, "ru", {})
        self.assertEqual(plan["prices"], {"bot": 5, "plus": 10, "max": 15})
        self.assertEqual(plan["tier_name"], "Bot")
        self.assertIsNone(housing.plan(FREE, "ru", {})["tier_name"])

    def test_until_found_holder_is_not_blocked_from_buying_a_tier(self):
        with mock.patch.object(housing_payment, "until_found_expiry", return_value=datetime.utcnow() + timedelta(days=200)):
            data = self.info(OLD)
        self.assertIsNone(data["until_found"])
        self.assertNotIn("until_found_text", data)
        self.assertEqual(len(data["tiers"]), 3)
        self.assertEqual(data["tier"], "legacy")

    def test_pay_info_shows_the_planned_switch(self):
        before = housing_tiers.tier_state(OLD)
        housing_tiers.apply_purchase(OLD, "max", 1, before, datetime.utcnow() + timedelta(days=30), add_months)
        data = self.info(OLD)
        self.assertEqual((data["tier"], data["tier_next"]), ("max", "legacy"))
        self.assertTrue(data["tier_switch"])

    def test_tiers_off_pay_info_is_as_before(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            data = self.info(PLUSU)
        self.assertEqual(data["tiers"], [])
        self.assertNotIn("tier", data)


class CompareBlockTest(Base_):
    """Блок «сколько стоит у других»: цены из файла данных, свежесть, только настоящие числа."""
    NOW = datetime(2026, 12, 10)

    def setUp(self):
        super().setUp()
        self.tiers_env()
        import tempfile
        self.dir = tempfile.mkdtemp()

    def data(self, portals=None, **kw):
        import json
        portals = portals if portals is not None else [
            {"name": "Portal A Plus", "eur_month": {"3": 29.99, "12": 12.99}, "show": [12, 3], "source_kind": "reviews", "checked": "09.12.2026"},
            {"name": "Portal B Plus", "eur_month": {"1": 20.9, "12": 13.9}, "show": [12, 1], "source_kind": "official", "checked": "09.12.2026"}]
        path = os.path.join(self.dir, "c.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"portals": portals, **kw}, fh)
        patcher = mock.patch.dict(os.environ, {"HOUSING_TIER_COMPARE_FILE": path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def block(self, lang="ru", now=None):
        from user_jobs import housing_compare
        return housing_compare.lines(lang, now or self.NOW)

    def info_compare(self):
        from site_bridge import pay
        with mock.patch.object(housing_payment, "enabled", return_value=True), \
                mock.patch.object(housing_payment, "eur_uah_rate", return_value=50.0), \
                mock.patch.object(housing_payment, "ADMIN_ID", ADMIN):
            return pay.info(FREE, "ru", {})["compare"]

    def test_the_shipped_data_renders_exactly_the_agreed_russian_text(self):
        from user_handlers import housing_monitor
        n = len(housing_monitor.AVAILABLE_SOURCE_KEYS)
        b = self.block()
        self.assertEqual(b["lines"], [
            "ImmoScout24 Suchen+: от 12,99 € в месяц при оплате за год, 29,99 € в месяц при оплате на 3 месяца. Только одна площадка.",
            "WG-Gesucht Plus: от 13,90 € в месяц при оплате за год, 20,90 € за один месяц. Только одна площадка.",
            "Наш бот: от 5 € в месяц, при оплате за год 3,50 € в месяц. %d площадок сразу." % n])
        self.assertEqual(b["note"], "Цены площадок на декабрь 2026 года: WG-Gesucht по официальной странице, ImmoScout24 по независимым обзорам; "
                                    "точную цену площадка показывает при оформлении.")
        text = housing_payment.tiers_text(FREE, "ru")
        self.assertNotIn("Immowelt", text)
        self.assertNotIn("Kleinanzeigen", text)
        self.assertEqual(self.info_compare()["lines"], b["lines"])

    def test_every_portal_row_has_source_date_and_reliability(self):
        import json
        from user_jobs import housing_compare
        with open(housing_compare.PACKED, encoding="utf-8") as fh:
            rows = json.load(fh)["portals"]
        self.assertEqual([r["name"] for r in rows], ["ImmoScout24 Suchen+", "WG-Gesucht Plus"])
        for r in rows:
            self.assertTrue(r["source"] and r["checked"] and r["reliability"] in ("high", "medium", "low") and r["source_kind"] in ("official", "reviews"))

    def test_our_year_price_is_computed_from_the_tier_settings(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIER_PRICE_BOT": "6", "HOUSING_TIER_DISCOUNTS": "1:0,12:50"}):
            self.assertIn("от 6 € в месяц, при оплате за год 3 € в месяц", self.block()["lines"][-1])
        with mock.patch.dict(os.environ, {"HOUSING_TIER_DISCOUNTS": "1:0,3:20"}):          # годового срока нет: строка без годовой цены
            self.assertNotIn("за год", self.block()["lines"][-1])

    def test_all_languages_use_the_german_number_format(self):
        self.assertIn("ab 12,99 € im Monat bei Zahlung für ein Jahr", self.block("de")["lines"][0])
        self.assertIn("від 12,99 € на місяць при оплаті за рік", self.block("uk")["lines"][0])
        self.assertIn("3,50 €", self.block("de")["lines"][-1])
        self.assertIn("Dezember 2026", self.block("de")["note"])
        self.assertIn("грудень 2026 року", self.block("uk")["note"])

    def test_an_old_check_date_does_not_hide_anything_and_stays_in_the_footnote(self):
        for now in (datetime(2027, 4, 9), datetime(2030, 1, 1)):
            b = self.block(now=now)
            self.assertIsNotNone(b)
            self.assertEqual(len(b["lines"]), 3)
            self.assertIn("декабрь 2026 года", b["note"])
        self.data(portals=[{"name": "Old Plus", "eur_month": {"12": 10}, "show": [12], "source_kind": "official", "checked": "01.06.2024"}])
        b = self.block()
        self.assertIn("Old Plus", b["lines"][0])
        self.assertIn("июнь 2024 года", b["note"])

    def test_the_comparison_is_the_first_thing_in_the_tier_message_and_the_message_fits_telegram(self):
        for lang in ("uk", "ru", "de"):
            text = housing_payment.tiers_text(PLAIN, lang)
            title = i18n._TRANSLATIONS[lang]["tier.compare.title"]
            self.assertTrue(text.startswith("<b>%s</b>" % title), lang)
            self.assertLess(text.index(title), text.index(i18n._TRANSLATIONS[lang]["tier.pick.title"][:12].replace("💳 <b>", "")), lang)
            self.assertLess(text.index("Suchen+"), text.index("Plus"), lang)
            self.assertLess(len(text), 4096, lang)           # лимит сообщения Telegram
            self.assertLess(len(text), 3000, lang)           # с запасом
        # с текущим тарифом (строка «сейчас у вас…») тоже влезает
        self.access(PLUSU, "plus")
        for lang in ("uk", "ru", "de"):
            self.assertLess(len(housing_payment.tiers_text(PLUSU, lang)), 4096, lang)

    def test_a_missing_bad_or_junk_price_or_date_drops_the_portal(self):
        for bad in (None, 0, -5, True, "20", []):
            self.data(portals=[{"name": "P", "eur_month": {"12": bad}, "show": [12], "checked": "09.12.2026"}])
            self.assertIsNone(self.block(), bad)
        self.data(portals=[{"name": "P", "eur_month": {"12": 10}, "show": [12], "checked": ""}])
        self.assertIsNone(self.block())
        self.data(portals=[{"name": "P", "eur_month": {"12": 10}, "show": [12, 3], "checked": "09.12.2026"}])      # цена срока 3 не подтверждена
        self.assertIsNone(self.block())

    def test_the_switch_and_a_broken_file(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIER_COMPARE": "0"}):
            self.assertIsNone(self.block())
            self.assertEqual(housing_compare_text(), "")
        with open(os.path.join(self.dir, "c.json"), "w") as fh:
            fh.write("{not json")
        with mock.patch.dict(os.environ, {"HOUSING_TIER_COMPARE_FILE": os.path.join(self.dir, "c.json")}):
            self.assertIsNotNone(self.block())      # битый файл: берётся упакованный

    def test_tiers_off_the_site_gets_no_compare(self):
        with mock.patch.dict(os.environ, {"HOUSING_TIERS": "0"}):
            self.assertIsNone(self.info_compare())

    def test_the_site_cash_note_is_in_the_requested_language(self):
        from site_bridge import pay
        for lang, word in (("ru", "Нет украинской карты"), ("de", "Keine ukrainische Karte"), ("uk", "Немає української карти")):
            with mock.patch.object(housing_payment, "enabled", return_value=True), \
                    mock.patch.object(housing_payment, "eur_uah_rate", return_value=50.0), \
                    mock.patch.object(housing_payment, "ADMIN_ID", ADMIN):
                self.assertIn(word, pay.info(FREE, lang, {})["cash_note"])


def housing_compare_text():
    from user_jobs import housing_compare
    return housing_compare.text("ru")


from user_handlers import housing_max       # noqa: E402  (нужен только последнему тесту)

if __name__ == "__main__":
    unittest.main()
