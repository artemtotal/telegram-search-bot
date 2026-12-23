"""Автопроверка чеков жилья (23.12.2026, А2): off как раньше, shadow строка в карточке, auto - та же кнопка
«Дозволити» без владельца; откат «не прийшло»; строка в вечернюю сводку. Модель подменена, сети нет."""
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, HousingAccessUser, HousingPayment
from user_handlers import housing_monitor, housing_payment, pay_autocheck
from user_jobs import housing_access_store, housing_pay_store, housing_packages, housing_tier, user_settings_store
from user_jobs import receipt_check as rc

ADMIN = 999
USER = 777


def _user(user_id=USER):
    return SimpleNamespace(id=user_id, first_name="Olena", last_name="", username="olena")


def _callback(data, user_id=USER):
    query = mock.MagicMock()
    query.data = data
    return SimpleNamespace(callback_query=query, effective_user=_user(user_id), effective_message=query.message)


def _photo(user_id=USER, caption=None, message_id=55):
    message = mock.MagicMock()
    message.chat_id = user_id
    message.message_id = message_id
    message.caption = caption
    return SimpleNamespace(callback_query=None, effective_user=_user(user_id), effective_message=message)


def _png(seed=0):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (200, 400), "white")
    ImageDraw.Draw(img).rectangle([10, 10 + seed * 7, 190, 60 + seed * 7], fill=(seed * 20 % 255, 0, 0))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def answer(amount=730, op="OP-10001", minutes_ago=5, **kw):
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    data = {"is_receipt": True, "status": "success", "amount": amount, "currency": "UAH",
            "datetime": when.astimezone(rc._tz("Europe/Kyiv")).strftime("%Y-%m-%d %H:%M"),
            "recipient_name": "Тарасюк В.", "recipient_card_last4": "1111", "payer_card_last4": "5555",
            "operation_id": op, "font_consistent": True, "background_uniform": True, "unclear": [], "edit_signs": [],
            "looks_genuine": True}
    data.update(kw)
    return data


class _PayBase(unittest.TestCase):
    MODULES = (housing_payment, housing_access_store, housing_tier, user_settings_store, housing_pay_store, pay_autocheck)

    def setUp(self):
        self.engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self._saved = [(m, m.DBSession) for m in self.MODULES]
        for module in self.MODULES:
            module.DBSession = sessionmaker(bind=self.engine)
        self.tmp = tempfile.TemporaryDirectory()
        self.answer = answer()
        self.files = [_png(1)]
        self.patches = [
            mock.patch.object(housing_payment, 'PAY_CARD', '4111111111111111'),
            mock.patch.object(housing_payment, 'PAY_CARD_HOLDER', 'Тарасюк'),
            mock.patch.object(housing_payment, 'ADMIN_ID', ADMIN),
            mock.patch.object(housing_payment, 'eur_uah_rate', return_value=48.3),
            mock.patch.object(housing_monitor, '_set_all_filters_active_for_user'),
            mock.patch.object(housing_monitor, '_notify_user_access_granted'),
            mock.patch.object(housing_packages, 'enabled', return_value=False),
            mock.patch.object(pay_autocheck, 'JOURNAL_PATH', os.path.join(self.tmp.name, "own.db")),
            mock.patch.object(pay_autocheck, 'PEER_JOURNALS', [os.path.join(self.tmp.name, "adbot.db")]),
            mock.patch.object(pay_autocheck, 'ADBOT_DB', ""),
            mock.patch.object(pay_autocheck, '_journal', {}),
            mock.patch.object(pay_autocheck, '_submit', side_effect=lambda fn, *a: fn(*a)),
            mock.patch.object(pay_autocheck, 'gateway', return_value=rc.Gateway(url="http://gateway")),
            mock.patch.object(pay_autocheck, '_download', side_effect=lambda bot, msg: (self.files[-1], f"u{msg.message_id}")),
            mock.patch.object(pay_autocheck, '_referral_pending', return_value=False),
            mock.patch.object(rc, 'ask_model', side_effect=lambda *a, **k: (self.answer, "fake/model")),
            mock.patch.dict(os.environ, {"PAY_AUTO_MODE": "", "PAY_AUTO_MAX_PER_30D": ""}),
        ]
        for patch in self.patches:
            patch.start()
        self.context = SimpleNamespace(bot=mock.MagicMock(), bot_data={}, user_data={})

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        for module, session in self._saved:
            module.DBSession = session
        self.engine.dispose()
        self.tmp.cleanup()

    def _session(self):
        return sessionmaker(bind=self.engine)()

    def _payment(self, payment_id):
        return housing_payment.get_payment(payment_id)

    def _pay(self, months=3, user_id=USER, message_id=55):
        housing_payment.handle_callback(_callback(f"housing:pay:m:{months}", user_id), self.context)
        photo = _photo(user_id, caption="оплатила", message_id=message_id)
        housing_payment.handle_receipt(photo, self.context)
        session = self._session()
        try:
            return session.query(HousingPayment).order_by(HousingPayment.id.desc()).first().id, photo
        finally:
            session.close()

    def _admin_cards(self):
        return [c.kwargs for c in self.context.bot.copy_message.call_args_list if c.kwargs.get("chat_id") == ADMIN]

    def _decisions(self):
        return [r["decision"] for r in pay_autocheck.journal()._read("SELECT decision FROM pay_auto_log ORDER BY id")]


class PayAutoTest(_PayBase):
    # --- off --------------------------------------------------------------------------------
    def test_off_is_exactly_as_before(self):
        payment_id, photo = self._pay()
        rc.ask_model.assert_not_called()
        cards = self._admin_cards()
        self.assertEqual(len(cards), 1)
        self.assertNotIn("🤖", cards[0]["caption"])
        self.assertEqual(self._payment(payment_id).status, "sent")
        self.assertIsNotNone(self._payment(payment_id).provisional_until)
        self.assertFalse(os.path.exists(pay_autocheck.JOURNAL_PATH))

    # --- auto -------------------------------------------------------------------------------
    def test_auto_accepts_matching_receipt_like_the_owner_button(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        payment_id, photo = self._pay()
        payment = self._payment(payment_id)
        self.assertEqual(payment.status, "approved")
        self.assertIsNotNone(payment.expires_at)
        self.assertEqual(self._admin_cards(), [])
        self.assertFalse([c for c in self.context.bot.send_message.call_args_list if c.kwargs.get("chat_id") == ADMIN])
        housing_monitor._notify_user_access_granted.assert_called_once()
        photo.effective_message.reply_text.assert_not_called()       # только обычное «підписку ввімкнено»
        self.assertEqual(self._decisions(), ["auto_approved"])

    def test_auto_mismatch_goes_to_owner_as_before_with_reason(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        self.answer = answer(amount=200)
        payment_id, photo = self._pay()
        cards = self._admin_cards()
        self.assertEqual(len(cards), 1)
        self.assertIn("🤖 Не прийняв сам: сума 200 замість 730.", cards[0]["caption"])
        self.assertIn(f"housing:pay:ok:{payment_id}", str(cards[0]["reply_markup"]))
        payment = self._payment(payment_id)
        self.assertEqual(payment.status, "sent")
        self.assertIsNotNone(payment.provisional_until)              # день миттєвих - как раньше
        photo.effective_message.reply_text.assert_called_once()
        self.assertEqual(self._decisions(), ["owner"])

    def test_model_down_is_as_before(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        self.answer = None
        payment_id, _ = self._pay()
        self.assertIn("модель недоступна", self._admin_cards()[0]["caption"])
        self.assertEqual(self._payment(payment_id).status, "sent")

    def test_limit_per_30_days(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        pay_autocheck.journal().set_setting("per30", "1")
        first, _ = self._pay()
        self.assertEqual(self._payment(first).status, "approved")
        self.answer, self.files = answer(op="OP-20002", minutes_ago=1), [_png(2)]
        second, _ = self._pay(months=1, message_id=56)
        self.assertEqual(self._payment(second).status, "sent")
        self.assertIn("вже 1 автооплат за 30 днів", self._admin_cards()[-1]["caption"])

    def test_repeat_receipt_and_receipt_from_ad_bot(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        rc.Journal(pay_autocheck.PEER_JOURNALS[0], "adbot").remember(
            payment_id=3, user_id=1, log_id=None, reading=rc.Reading.from_model(answer(op="AD-55555")),
            fp=rc.Fingerprint(sha256="other"))
        self.answer = answer(op="AD-55555")
        payment_id, _ = self._pay()
        self.assertEqual(self._payment(payment_id).status, "sent")
        self.assertIn("(реклама)", self._admin_cards()[-1]["caption"])

    def test_referral_goes_to_owner(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        pay_autocheck._referral_pending.return_value = True
        payment_id, _ = self._pay()
        self.assertEqual(self._payment(payment_id).status, "sent")
        self.assertIn("за запрошенням", self._admin_cards()[-1]["caption"])

    def test_env_mode_wins_over_command(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        with mock.patch.dict(os.environ, {"PAY_AUTO_MODE": "off"}):
            self.assertEqual(pay_autocheck.mode(), "off")
        self.assertEqual(pay_autocheck.mode(), "auto")

    # --- shadow -----------------------------------------------------------------------------
    def test_shadow_writes_line_and_owner_decides(self):
        pay_autocheck.journal().set_setting("mode", "shadow")
        payment_id, _ = self._pay()
        self.assertIn("🤖 Я б прийняв сам.", self._admin_cards()[0]["caption"])
        self.assertEqual(self._payment(payment_id).status, "sent")
        self.answer, self.files = answer(amount=250, op="OP-3", minutes_ago=60 * 24 * 3), [_png(3)]
        self._pay(months=1, user_id=778, message_id=57)
        self.assertIn("🤖 Я б не прийняв: дата 3 дн. тому", self._admin_cards()[-1]["caption"])
        self.assertEqual(self._decisions(), ["shadow_yes", "shadow_no"])
        self.assertIn("принял бы 1 из 2", pay_autocheck.daily_line())

    # --- откат, сводка, неделя ------------------------------------------------------------------
    def test_rollback_restores_access_and_tells_the_person_as_reject(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        payment_id, _ = self._pay()
        log_id = pay_autocheck.week_items()[0]["id"]
        text, keyboard = pay_autocheck.week_message()
        self.assertIn("730 грн", text)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"payauto:undo:{log_id}")
        line = pay_autocheck.daily_line()
        self.assertTrue(line.startswith("Оплаты: 1 приняты сами (730 грн), 0 ждут тебя"), line)
        result = pay_autocheck.rollback(self.context.bot, log_id)
        self.assertIn("Отменено", result)
        self.assertEqual(self._payment(payment_id).status, "rejected")
        session = self._session()
        try:
            row = session.query(HousingAccessUser).get(USER)
            self.assertFalse(row.active)                                   # доступа до оплаты не было
        finally:
            session.close()
        told = [c for c in self.context.bot.send_message.call_args_list if c.kwargs.get("chat_id") == USER]
        self.assertTrue(told)
        self.assertEqual(pay_autocheck.week_items(), [])
        self.assertEqual(pay_autocheck.rollback(self.context.bot, log_id), "Уже отменено.")

    def test_rollback_keeps_earlier_paid_time(self):
        until = datetime.utcnow() + timedelta(days=40)
        housing_access_store.grant_access(USER, "Olena", expires_at=until)
        pay_autocheck.journal().set_setting("mode", "auto")
        self._pay()
        log_id = pay_autocheck.week_items()[0]["id"]
        pay_autocheck.rollback(self.context.bot, log_id)
        session = self._session()
        try:
            row = session.query(HousingAccessUser).get(USER)
            self.assertTrue(row.active)
            self.assertLess(abs((row.expires_at - until).total_seconds()), 1)
        finally:
            session.close()

    def test_site_receipt_is_taken_and_approved_without_the_card(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        housing_payment.handle_callback(_callback("housing:pay:m:3"), self.context)
        payment = housing_payment.open_payment(USER)
        send_media = mock.Mock()
        self.assertTrue(pay_autocheck.take_site_receipt(self.context.bot, payment, USER, _png(4), "сайт", send_media))
        send_media.assert_not_called()
        self.assertEqual(self._payment(payment.id).status, "approved")

    def test_stale_check_goes_to_owner(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        housing_payment.handle_callback(_callback("housing:pay:m:3"), self.context)
        payment = housing_payment.open_payment(USER)
        housing_payment._set_status(payment.id, "sent")
        pay_autocheck.journal().log(payment_id=payment.id, user_id=USER, mode="auto", decision="checking", reasons=[],
                                    reading=None, expected=None, outcome=json.dumps({"chat_id": USER, "message_id": 77}),
                                    now=datetime.now(timezone.utc) - timedelta(minutes=20))
        pay_autocheck.stale_job(self.context)
        card = self._admin_cards()[-1]
        self.assertEqual(card["message_id"], 77)
        self.assertIn("обірвалась", card["caption"])
        self.assertEqual(self._decisions(), ["owner"])

    def test_command_switches_mode_only_for_admin(self):
        def run(text, user_id):
            update = SimpleNamespace(effective_user=_user(user_id), effective_message=mock.MagicMock(text=text))
            pay_autocheck.command(update, self.context)
            return update.effective_message.reply_text

        run("/payauto auto", USER)
        self.assertEqual(pay_autocheck.mode(), "off")
        reply = run("/payauto shadow", ADMIN)
        self.assertEqual(pay_autocheck.mode(), "shadow")
        self.assertIn("Режим: <b>shadow</b>", reply.call_args.args[0])

    # --- независимая проверка 23.12: гонки, повторное нажатие, общий предел, пропущенное воскресенье ------
    def test_same_receipt_from_two_accounts_at_once_is_accepted_once(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        state = {"inner": False}

        def ask(*a, **k):
            if not state["inner"]:
                state["inner"] = True
                self._pay(months=3, user_id=778, message_id=60)   # второй аккаунт, тот же файл, пока первый ждёт модель
            return self.answer, "fake/model"

        rc.ask_model.side_effect = ask
        first, _ = self._pay()
        session = self._session()
        try:
            statuses = sorted(p.status for p in session.query(HousingPayment).all())
        finally:
            session.close()
        self.assertEqual(statuses, ["approved", "sent"])
        self.assertIn("чек уже був", self._admin_cards()[-1]["caption"])

    def test_owner_button_after_auto_does_not_grant_twice(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        payment_id, _ = self._pay()
        expires = self._payment(payment_id).expires_at
        ok, _ = pay_autocheck._press(self.context.bot, payment_id, approve=True)   # «Дозволити» ещё раз
        self.assertTrue(ok)
        self.assertEqual(self._payment(payment_id).expires_at, expires)
        session = self._session()
        try:
            self.assertLess(abs((session.query(HousingAccessUser).get(USER).expires_at - expires).total_seconds()), 1)
        finally:
            session.close()

    def test_total_cap_per_week_goes_to_owner(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        pay_autocheck.journal().set_setting("per7", "1")
        first, _ = self._pay()
        self.assertEqual(self._payment(first).status, "approved")
        self.answer, self.files = answer(op="OP-40004", payer_card_last4="6666"), [_png(5)]
        second, _ = self._pay(months=3, user_id=778, message_id=58)
        self.assertEqual(self._payment(second).status, "sent")
        self.assertIn("вже 1 автооплат за 7 днів у боті", self._admin_cards()[-1]["caption"])

    def test_weekly_list_survives_a_missed_sunday(self):
        j = pay_autocheck.journal()
        now = datetime.now(timezone.utc)
        j.log(payment_id=1, user_id=USER, mode="auto", decision="auto_approved", reasons=[], reading=None,
              expected=rc.Expected(amount=730), now=now - timedelta(days=10))
        j.set_setting("week_sent_at", rc._iso(now - timedelta(days=14)))
        pay_autocheck.weekly_job(self.context)
        sent = [c for c in self.context.bot.send_message.call_args_list if c.kwargs.get("chat_id") == ADMIN]
        self.assertEqual(len(sent), 1)
        self.assertIn("730 грн", sent[0].kwargs["text"])
        pay_autocheck.weekly_job(self.context)                       # уже показан - второй раз не приходит
        self.assertEqual(len([c for c in self.context.bot.send_message.call_args_list
                              if c.kwargs.get("chat_id") == ADMIN]), 1)

    # --- стык с истечением «жду чек» (housing_stale_states, ветка жилья 23.12) --------------------------
    def test_receipt_to_an_expired_payment_is_not_checked(self):
        pay_autocheck.journal().set_setting("mode", "auto")
        housing_payment.handle_callback(_callback("housing:pay:m:3"), self.context)
        payment = housing_payment.open_payment(USER)
        housing_payment._set_status(payment.id, "expired")
        housing_payment.handle_receipt(_photo(), self.context)
        rc.ask_model.assert_not_called()
        self.assertEqual(self._payment(payment.id).status, "expired")
        self.assertEqual(self._decisions(), [])

    def test_expiry_job_during_the_check_does_not_touch_the_receipt(self):
        import database
        from user_jobs import housing_stale_states

        pay_autocheck.journal().set_setting("mode", "auto")
        counted = []

        def ask(*a, **k):   # пока модель читает чек, вечернее истечение (даже «через месяц») его не трогает
            with mock.patch.object(database, "DBSession", sessionmaker(bind=self.engine)):
                counted.append(housing_stale_states.expire_payments(datetime.utcnow() + timedelta(days=30)))
            return self.answer, "fake/model"

        rc.ask_model.side_effect = ask
        payment_id, _ = self._pay()
        self.assertEqual(counted, [0])
        self.assertEqual(self._payment(payment_id).status, "approved")

    def test_expiry_job_first_then_receipt_is_not_checked(self):
        # порядок «сначала истечение, потом чек»: настоящее задание 20:40, оплата без чека старше недели
        import database
        from user_jobs import housing_stale_states

        pay_autocheck.journal().set_setting("mode", "auto")
        housing_payment.handle_callback(_callback("housing:pay:m:3"), self.context)
        session = self._session()
        try:
            row = session.query(HousingPayment).order_by(HousingPayment.id.desc()).first()
            payment_id = row.id
            row.created_at = datetime.utcnow() - timedelta(days=8)
            session.commit()
        finally:
            session.close()
        with mock.patch.object(database, "DBSession", sessionmaker(bind=self.engine)):
            self.assertEqual(housing_stale_states.expire_payments(), 1)
        housing_payment.handle_receipt(_photo(caption="оплатила"), self.context)
        rc.ask_model.assert_not_called()
        self.assertEqual(self._payment(payment_id).status, "expired")
        self.assertEqual(self._decisions(), [])

    def test_receipt_first_then_expiry_job_keeps_it_for_the_owner(self):
        # порядок «сначала чек, потом истечение»: проверка в тени кончилась, чек ждёт владельца («sent»);
        # задание 20:40 даже через месяц его не трогает
        import database
        from user_jobs import housing_stale_states

        pay_autocheck.journal().set_setting("mode", "shadow")
        payment_id, _ = self._pay()
        self.assertEqual(self._payment(payment_id).status, "sent")
        with mock.patch.object(database, "DBSession", sessionmaker(bind=self.engine)):
            self.assertEqual(housing_stale_states.expire_payments(datetime.utcnow() + timedelta(days=30)), 0)
        self.assertEqual(self._payment(payment_id).status, "sent")
        self.assertEqual(self._decisions(), ["shadow_yes"])

    def test_payment_closed_during_the_check_goes_to_the_owner(self):
        pay_autocheck.journal().set_setting("mode", "auto")

        def ask(*a, **k):
            session = self._session()
            try:
                row = session.query(HousingPayment).order_by(HousingPayment.id.desc()).first()
                row.status = "expired"
                session.commit()
            finally:
                session.close()
            return self.answer, "fake/model"

        rc.ask_model.side_effect = ask
        payment_id, _ = self._pay()
        # сам не принял; карточка владельцу, как при старом пути (чек есть - решает он, статус снова «sent»)
        self.assertNotEqual(self._payment(payment_id).status, "approved")
        cards = self._admin_cards()
        self.assertEqual(len(cards), 1)
        self.assertIn("оплата вже не чекає чека", cards[0]["caption"])
        self.assertEqual(self._decisions(), ["owner"])

    def test_default_limit_is_the_most_expensive_offer(self):
        self.assertEqual(pay_autocheck.rules().max_amount, housing_payment.amount_uah(6, 48.3))


class DigestItemTests(_PayBase):
    """24.12.2026: строка «Оплаты» в сводке 21:00 по правилам тишины (как kb_auto.digest_item)."""

    def window(self):
        until = datetime.utcnow() + timedelta(minutes=1)
        return until - timedelta(days=1), until

    def item(self, weekly=False, now=None):
        since, until = self.window()
        return pay_autocheck.digest_item(since, until, weekly=weekly, now=now)

    def set_mode(self, value):
        update = SimpleNamespace(effective_user=_user(ADMIN), effective_message=mock.MagicMock(text=f"/payauto {value}"))
        pay_autocheck.command(update, self.context)

    def decide_all(self):
        session = self._session()
        try:
            ids = [p.id for p in session.query(HousingPayment).filter(HousingPayment.status == "sent").all()]
        finally:
            session.close()
        for payment_id in ids:
            housing_payment._set_status(payment_id, "approved")

    def test_off_gives_no_line_and_no_file(self):
        self.assertIsNone(self.item())
        self.assertIsNone(self.item(weekly=True))
        self.assertFalse(os.path.exists(pay_autocheck.JOURNAL_PATH))

    def test_off_old_digest_queues_nothing(self):
        with mock.patch("user_jobs.admin_digest.queue") as queue, mock.patch.dict(os.environ, {"QUIET_RULES": "0"}):
            pay_autocheck.daily_line_job(self.context)
        queue.assert_not_called()

    def test_shadow_first_days_every_evening_even_without_receipts(self):
        self.set_mode("shadow")
        item = self.item()
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 1 из 7", item["text"])
        self.assertIn("проверка в тени: чеков не было", item["text"])

    def test_shadow_counts_would_accept_x_of_y(self):
        self.set_mode("shadow")
        self._pay()
        self.answer, self.files = answer(amount=250, op="OP-3", minutes_ago=60 * 24 * 3), [_png(3)]
        self._pay(months=1, user_id=778, message_id=57)
        self.decide_all()                                             # владелец уже нажал кнопки
        item = self.item()
        self.assertEqual(item["kind"], "info")
        self.assertIn("принял бы 1 из 2", item["text"])
        self.assertNotIn("ждут тебя", item["text"])

    def test_receipts_waiting_for_the_owner_need_him(self):
        self.set_mode("shadow")
        self._pay()
        item = self.item()
        self.assertEqual(item["kind"], "need")
        self.assertIn("ждут тебя: 1", item["text"])
        self.assertIn("принял бы 1 из 1", item["text"])

    def test_after_seven_days_only_weekly(self):
        self.set_mode("auto")
        pay_autocheck.journal().set_setting("mode_since", rc._iso(datetime.now(timezone.utc) - timedelta(days=8)))
        self._pay()                                                   # принят сам, ждать нечего
        self.assertIsNone(self.item())
        item = self.item(weekly=True)
        self.assertEqual((item["key"], item["kind"]), ("week:pay_auto", "week"))
        self.assertIn("приняты сами 1 (730 грн)", item["text"])
        self.assertIn("за неделю", item["text"])

    def test_new_mode_starts_a_new_period(self):
        self.set_mode("shadow")
        pay_autocheck.journal().set_setting("mode_since", rc._iso(datetime.now(timezone.utc) - timedelta(days=9)))
        self.assertIsNone(self.item())
        self.set_mode("auto")
        item = self.item()
        self.assertEqual(item["kind"], "info")
        self.assertIn("день 1 из 7 (режим: auto)", item["text"])
        self.set_mode("auto")                                         # повтор без перерыва дату не трогает
        self.assertIn("день 1 из 7", self.item()["text"])

    def test_env_mode_is_noticed_by_the_digest(self):
        with mock.patch.dict(os.environ, {"PAY_AUTO_MODE": "shadow"}):
            item = self.item()
        self.assertIn("день 1 из 7 (режим: shadow)", item["text"])

    def test_quiet_rules_do_not_put_the_line_into_the_alert_queue(self):
        self.set_mode("shadow")
        self._pay()
        with mock.patch("user_jobs.admin_digest.queue") as queue, mock.patch.dict(os.environ, {"QUIET_RULES": "1"}):
            pay_autocheck.daily_line_job(self.context)
        queue.assert_not_called()
        with mock.patch("user_jobs.admin_digest.queue") as queue, mock.patch.dict(os.environ, {"QUIET_RULES": "0"}):
            pay_autocheck.daily_line_job(self.context)
        self.assertEqual(queue.call_args.args[0], "pay_auto:day")


if __name__ == "__main__":
    unittest.main()
