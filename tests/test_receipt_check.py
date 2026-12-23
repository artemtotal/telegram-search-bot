"""Общий модуль автопроверки чеков (23.12.2026): сверка, получатель, повторы, журнал. Без сети и без модели.
Тот же файл теста лежит в обоих репозиториях (Потсдамбот и рекламный бот)."""
import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

try:
    from user_jobs import receipt_check as rc
except ImportError:  # рекламный бот
    from app import receipt_check as rc

NOW = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)


def kyiv(dt):
    zone = rc._tz("Europe/Kyiv")
    return dt.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def model_answer(**kw):
    data = {"is_receipt": True, "status": "success", "amount": 250, "commission": None, "total": None, "currency": "UAH",
            "datetime": kyiv(NOW - timedelta(minutes=10)), "recipient_name": "Коваленко О.", "recipient_card_last4": "4321",
            "payer_name": "Іван П.", "payer_card_last4": "5555", "bank": "monobank", "operation_id": "4K7H-PX29-1MQA",
            "font_consistent": True, "background_uniform": True, "unclear": [], "edit_signs": [], "looks_genuine": True}
    data.update(kw)
    return data


EXP = rc.Expected(amount=250, payee_names=["Коваленко О."], card_last4="4321", chosen_at=NOW - timedelta(hours=1))
RULES = rc.Rules(max_amount=6300, max_per_30d=2)


def reasons(**kw):
    return [code for code, _ in rc.compare(rc.Reading.from_model(model_answer(**kw)), EXP, RULES, NOW)]


def png(color=(255, 255, 255), text_box=None):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (300, 600), color)
    d = ImageDraw.Draw(img)
    d.rectangle([20, 20, 280, 80], fill=(20, 20, 20))
    if text_box:
        d.rectangle(text_box, fill=(0, 0, 0))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


class CompareTests(unittest.TestCase):
    def test_matching_receipt_has_no_reasons(self):
        self.assertEqual(reasons(), [])

    def test_amount_and_commission(self):
        self.assertEqual(reasons(amount=200), ["amount_diff"])
        # бот комиссию не показывал: допуск только на явно показанную комиссию (итог = сумма + комиссия)
        self.assertEqual(reasons(amount=None, total=252.5, commission=2.5), [])
        self.assertEqual(reasons(amount=None, total=252.5, commission=None), ["amount_diff"])
        self.assertEqual(reasons(amount="250,00"), [])
        self.assertEqual(reasons(amount=None), ["amount_missing"])

    def test_text_of_amount_reason(self):
        found = rc.compare(rc.Reading.from_model(model_answer(amount=200)), EXP, RULES, NOW)
        self.assertEqual(rc.reasons_text(found, "ru"), "сумма 200 вместо 250")
        self.assertEqual(rc.reasons_text(found, "uk"), "сума 200 замість 250")

    def test_dates(self):
        self.assertIn("date_old", reasons(datetime=kyiv(NOW - timedelta(days=3))))
        self.assertIn("date_future", reasons(datetime=kyiv(NOW + timedelta(hours=1))))
        self.assertEqual(reasons(datetime=kyiv(NOW + timedelta(minutes=5))), [])   # часы телефона спешат
        self.assertIn("before_choice", reasons(datetime=kyiv(NOW - timedelta(hours=3))))
        self.assertIn("time_missing", reasons(datetime="2026-12-23"))
        old = rc.compare(rc.Reading.from_model(model_answer(datetime=kyiv(NOW - timedelta(days=3)))), EXP, RULES, NOW)
        self.assertIn("дата 3 дн. назад", rc.reasons_text(old, "ru"))

    def test_status_currency(self):
        self.assertEqual(reasons(status="pending"), ["status_pending"])
        self.assertEqual(reasons(status="failed"), ["status_failed"])
        self.assertEqual(reasons(status="???"), ["status_unknown"])
        self.assertEqual(reasons(currency="EUR"), ["currency"])
        self.assertEqual(reasons(currency="грн"), [])

    def test_payee(self):
        self.assertEqual(reasons(recipient_card_last4="9876"), ["payee_card"])
        self.assertEqual(reasons(recipient_name="Петренко І.", recipient_card_last4=None), ["payee_name"])
        self.assertEqual(reasons(recipient_name=None, recipient_card_last4=None), ["payee_missing"])
        self.assertEqual(reasons(recipient_name="Коваленко Олена", recipient_card_last4=None), [])
        self.assertEqual(reasons(recipient_name="KOVALENKO O.", recipient_card_last4=None), [])
        # «Олена К.» - только инициалы фамилии: без карты не верим
        self.assertEqual(reasons(recipient_name="Олена К.", recipient_card_last4=None), ["payee_initials"])
        self.assertEqual(reasons(recipient_name="Олена К."), [])

    def test_first_name_form(self):
        self.assertEqual(rc.name_match("Валерій М.", ["Мещеряков В."]), "initials")
        self.assertEqual(rc.name_match("Валерій М.", ["Мещеряков Валерій"]), "full")
        self.assertEqual(rc.name_match("Мещеряков В.", ["Мещеряков В."]), "full")
        self.assertEqual(rc.name_match("Мещеряков", ["Мещеряков В."]), "full")
        self.assertEqual(rc.name_match("Мещеряко В.", ["Мещеряков В."]), "full")      # одна опечатка
        self.assertEqual(rc.name_match("Петров П.", ["Мещеряков В."]), "none")
        self.assertEqual(rc.name_match("", ["Мещеряков В."]), "absent")

    def test_model_doubts(self):
        self.assertEqual(reasons(unclear=["amount"]), ["unclear"])
        self.assertEqual(reasons(unclear=["total", "bank"]), [])          # неважные поля
        self.assertEqual(reasons(font_consistent=False), ["edited"])
        self.assertEqual(reasons(background_uniform=False), ["edited"])
        self.assertEqual(reasons(looks_genuine=False), ["not_genuine"])
        self.assertEqual(reasons(is_receipt=False), ["not_receipt"])


class ModelAnswerTests(unittest.TestCase):
    def test_json_in_fences(self):
        self.assertEqual(rc.parse_json_answer('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(rc.parse_json_answer('вот: {"a": 2} готово'), {"a": 2})
        self.assertIsNone(rc.parse_json_answer("нет"))

    def test_first_model_down_second_answers(self):
        calls = []

        def post(url, key, payload, timeout):
            calls.append(payload["model"])
            if payload["model"] == "a":
                raise OSError("down")
            return {"choices": [{"message": {"content": '{"is_receipt": true}'}}]}

        parsed, model = rc.ask_model("http://x", "", ["a", "b"], text="квитанція", post=post)
        self.assertEqual((parsed, model, calls), ({"is_receipt": True}, "b", ["a", "b"]))
        self.assertEqual(rc.ask_model("", "", ["a"], text="x", post=post), (None, ""))


class FileTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(rc.kind_of(b"\xff\xd8\xff\xe0abc"), "jpg")
        self.assertEqual(rc.kind_of(png()), "png")
        self.assertEqual(rc.kind_of(b"%PDF-1.7 ..."), "pdf")
        self.assertIsNone(rc.kind_of(b"hello"))

    def test_pdf_signs_without_pypdf_text(self):
        data = b"%PDF-1.4\n1 0 obj << /Producer (iLovePDF) >> endobj\n%%EOF\nmore\n%%EOF\n"
        _, signs = rc.pdf_text(data)
        self.assertIn("pdf_revisions", signs)
        self.assertIn("pdf_editor:ilovepdf", signs)

    def test_perceptual_copy_is_close(self):
        a = rc.dhash256(png())
        self.assertEqual(len(a), 64)
        from PIL import Image

        with Image.open(io.BytesIO(png())) as img:
            out = io.BytesIO()
            img.convert("RGB").resize((280, 560)).save(out, "JPEG", quality=80)
        self.assertLessEqual(rc.hamming(a, rc.dhash256(out.getvalue())), rc.PHASH_THRESHOLD)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.own = os.path.join(self.tmp.name, "own.db")
        self.peer = os.path.join(self.tmp.name, "peer.db")
        self.j = rc.Journal(self.own, "potsdambot", [self.peer])

    def tearDown(self):
        self.tmp.cleanup()

    def reading(self, **kw):
        return rc.Reading.from_model(model_answer(**kw))

    def test_same_operation_number_is_a_repeat_even_in_the_other_bot(self):
        rc.Journal(self.peer, "adbot").remember(payment_id=5, user_id=1, log_id=None, reading=self.reading(),
                                                fp=rc.Fingerprint(sha256="x"), now=NOW - timedelta(days=11))
        dup = self.j.find_duplicate(1, self.reading(), rc.Fingerprint(sha256="y"), now=NOW)
        self.assertEqual(dup, ("12.12", "adbot"))
        text = rc.reasons_text([("duplicate", {"date": dup[0], "bot": dup[1]})], "ru")
        self.assertEqual(text, "чек уже был 12.12 (реклама)")

    def test_same_payment_resend_is_not_a_repeat(self):
        self.j.remember(payment_id=1, user_id=1, log_id=None, reading=self.reading(), fp=rc.Fingerprint(sha256="x"))
        self.assertIsNone(self.j.find_duplicate(1, self.reading(), rc.Fingerprint(sha256="x")))

    def test_amount_minute_payer_bundle(self):
        self.j.remember(payment_id=1, user_id=1, log_id=None, reading=self.reading(operation_id=None),
                        fp=rc.Fingerprint(sha256="x"))
        self.assertIsNotNone(self.j.find_duplicate(2, self.reading(operation_id=None), rc.Fingerprint(sha256="z")))
        self.assertIsNone(self.j.find_duplicate(2, self.reading(operation_id=None, payer_card_last4="7777"),
                                                rc.Fingerprint(sha256="z")))

    def test_similar_picture_with_other_number_is_not_a_repeat(self):
        ph = rc.dhash256(png())
        self.j.remember(payment_id=1, user_id=1, log_id=None, reading=self.reading(), fp=rc.Fingerprint(phash=ph))
        other = self.reading(operation_id="ZZZZ-1111", datetime=kyiv(NOW - timedelta(minutes=3)))
        self.assertIsNone(self.j.find_duplicate(2, other, rc.Fingerprint(phash=ph), now=NOW))
        unread = self.reading(operation_id=None, datetime=None, payer_card_last4=None)
        self.assertIsNotNone(self.j.find_duplicate(2, unread, rc.Fingerprint(phash=ph), now=NOW))

    def test_peer_unreadable(self):
        with open(self.peer, "wb") as fh:
            fh.write(b"not a database at all, definitely not sqlite" * 50)
        with self.assertRaises(rc.PeerUnreadable):
            self.j.find_duplicate(1, self.reading(), rc.Fingerprint(sha256="y"))

    def test_counts_stats_and_rollback(self):
        exp = rc.Expected(amount=250)
        a = self.j.log(payment_id=1, user_id=7, mode="auto", decision="auto_approved", reasons=[], reading=None,
                       expected=exp, now=NOW - timedelta(days=1))
        self.j.log(payment_id=2, user_id=7, mode="auto", decision="owner", reasons=[("amount_diff", {})], reading=None,
                   expected=exp, now=NOW - timedelta(hours=1))
        self.assertEqual(self.j.auto_count(7, 30, NOW), 1)
        stats = self.j.day_stats(NOW - timedelta(days=2), NOW)
        self.assertEqual((stats["auto"], stats["auto_sum"], stats["owner"]), (1, 250.0, 1))
        self.assertTrue(self.j.mark_rolled_back(a))
        self.assertFalse(self.j.mark_rolled_back(a))
        self.assertEqual(self.j.auto_count(7, 30, NOW), 0)
        self.assertEqual(rc.peer_stats(self.own, NOW - timedelta(days=2), NOW)["owner"], 1)
        self.assertIsNone(rc.peer_stats(self.peer, NOW - timedelta(days=2), NOW))

    def test_check_end_to_end_with_fake_model(self):
        def ask(url, key, models, **kw):
            return model_answer(), "fake"

        gw = rc.Gateway(url="http://x")
        v = rc.check(png(), unique_id="u1", payment_id=1, user_id=9, expected=EXP, rules=RULES, gateway=gw,
                     journal=self.j, now=NOW, ask=ask)
        self.assertTrue(v.accept, v.reasons)
        self.j.remember(payment_id=1, user_id=9, log_id=None, reading=v.reading, fp=v.fp)
        again = rc.check(png(), unique_id="u2", payment_id=2, user_id=9, expected=EXP, rules=RULES, gateway=gw,
                         journal=self.j, now=NOW, ask=ask)
        self.assertEqual([c for c, _ in again.reasons], ["duplicate"])
        down = rc.check(png(), unique_id="u3", payment_id=3, user_id=9, expected=EXP, rules=RULES, gateway=gw,
                        journal=self.j, now=NOW, ask=lambda *a, **k: (None, ""))
        self.assertIn("model_down", [c for c, _ in down.reasons])
        self.assertEqual([c for c, _ in rc.check(b"hello", unique_id="", payment_id=4, user_id=9, expected=EXP,
                                                  rules=RULES, gateway=gw, journal=self.j, now=NOW, ask=ask).reasons],
                         ["format"])
        big = rc.Expected(amount=9000, payee_names=["Коваленко О."], card_last4="4321")
        v = rc.check(png((250, 250, 250)), unique_id="u5", payment_id=5, user_id=10, expected=big, rules=RULES,
                     gateway=gw, journal=self.j, now=NOW, ask=lambda *a, **k: (model_answer(amount=9000,
                                                                                            operation_id="Q-77777"), "f"))
        self.assertIn("limit_sum", [c for c, _ in v.reasons])

    def test_owner_lines(self):
        self.assertEqual(rc.owner_line("off", []), "")
        self.assertEqual(rc.owner_line("auto", []), "")
        self.assertEqual(rc.owner_line("shadow", [], "uk"), "🤖 Я б прийняв сам.")
        self.assertEqual(rc.owner_line("auto", [("amount_diff", {"got": "200", "exp": "250"})], "ru"),
                         "🤖 Не принял сам: сумма 200 вместо 250.")


if __name__ == "__main__":
    unittest.main()
