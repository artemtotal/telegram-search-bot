"""Скрипт правил чату 23.12.2026: міняє лише рекламу, ціни, оплату й додає Барахолку; решта сторінки дослівно."""
import copy
import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location("publish_rules_2026_12_23",
                                              os.path.join(HERE, "..", "tools", "publish_rules_2026_12_23.py"))
pr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr)

BOT = {"tag": "a", "attrs": {"href": "https://t.me/AdvertisingPotsdam_bot", "target": "_blank"},
       "children": ["@AdvertisingPotsdam_bot"]}
ADMIN = {"tag": "a", "attrs": {"href": "https://t.me/example_admin", "target": "_blank"}, "children": ["@example_admin"]}


def li(*children):
    return {"tag": "li", "children": list(children)}


def h4(text):
    return {"tag": "h4", "attrs": {"id": text.replace(" ", "-")}, "children": [text]}


def page():
    """Так, як getPage віддає сторінку: id у заголовках, target у посиланнях, strong замість b."""
    return {"path": "Pravila-chatu-Potsdam-11-07", "url": "https://telegra.ph/Pravila-chatu-Potsdam-11-07",
            "title": "Правила чату «Потсдам»", "author_name": "Чат «Потсдам»", "content": [
                {"tag": "p", "children": ["Вступ."]},
                h4("🤖 Корисне в чаті"),
                {"tag": "ul", "children": [
                    li("Потбот: ", {"tag": "strong", "children": ["«Потбот» і пару слів"]}, "."),
                    li("📢 Реклама в чаті — через ", copy.deepcopy(BOT), " або ", copy.deepcopy(ADMIN), " (див. п. 1)."),
                ]},
                h4("1. Реклама 📢"),
                {"tag": "ul", "children": [
                    li("1.1 Розміщення реклами не частіше ніж 1 раз на 3 дні."),
                    li(pr.OLD_1_2),
                    li("1.4 Реклама від некомерційних організацій розміщується безкоштовно! 🙌"),
                    li(pr.OLD_1_5[0], copy.deepcopy(ADMIN), " або через бота ", copy.deepcopy(BOT), pr.OLD_1_5[1]),
                ]},
                h4("4. Теми 🗂️"),
                {"tag": "ul", "children": [
                    li("4.1 Тема «Загальні питання» — для питань."),
                    li("4.2 Тема «Болталка» — просто для спілкування."),
                ]},
                h4("10. Зв'язок з адміністрацією 📬"),
                {"tag": "ul", "children": [li("10.2 Пропозиції надсилайте в особисті ", copy.deepcopy(ADMIN), ".")]},
            ]}


class PatchTests(unittest.TestCase):
    def test_changes_only_ads_prices_payment_and_adds_flea_market(self):
        old = page()["content"]
        new, done = pr.patch(old)
        self.assertEqual(done, ["Корисне: реклама", "1.2 ціни", "1.5 оплата", "4.3 Барахолка"])
        before, after = pr.render(old), pr.render(new)
        changed = [line for line in after if line not in before]
        self.assertEqual(len(changed), 4)
        self.assertEqual(len(after), len(before) + 1)
        text = "\n".join(after)
        self.assertNotIn("3 євро", text)
        self.assertNotIn("2,5 євро", text)
        self.assertIn("раз на два тижні", text)
        self.assertIn("«Продавець на місяць»", text)
        # реклама й оплата — лише через бота; адмін лишається тільки в розділі «Зв'язок»
        ads = [line for line in after if "Реклама в чаті" in line or line.startswith("• 1.")]
        self.assertFalse(any("example_admin" in line for line in ads))
        self.assertIn("• 10.2 Пропозиції надсилайте в особисті @example_admin.", after)
        # усе, що не міняли, — дослівно (з точністю до службових id/target від Telegraph)
        untouched = [line for line in before if "Реклама в чаті" not in line and not line.startswith(("• 1.2", "• 1.5"))]
        self.assertEqual([line for line in after if line in untouched], untouched)
        self.assertTrue(pr.same(pr.patch(new)[0], new))

    def test_4_3_goes_right_after_4_2(self):
        new, _ = pr.patch(page()["content"])
        lines = pr.render(new)
        i = next(k for k, line in enumerate(lines) if line.startswith("• 4.2"))
        self.assertTrue(lines[i + 1].startswith("• 4.3 Тема «Барахолка»"))

    def test_second_run_changes_nothing(self):
        new, _ = pr.patch(page()["content"])
        again, done = pr.patch(new)
        self.assertEqual(done, [])
        self.assertTrue(pr.same(again, new))

    def test_unexpected_text_stops_without_sending(self):
        p = page()
        p["content"][4]["children"][1] = li("1.2 Інші ціни.")
        with self.assertRaises(pr.PageChanged):
            pr.patch(p["content"])

    def test_sent_content_has_only_allowed_attrs(self):
        new, _ = pr.patch(page()["content"])
        dumped = json.dumps(new, ensure_ascii=False)
        self.assertNotIn('"target"', dumped)
        self.assertNotIn('"id"', dumped)
        self.assertIn('"href"', dumped)

    def test_original_input_is_not_mutated(self):
        old = page()["content"]
        snapshot = copy.deepcopy(old)
        pr.patch(old)
        self.assertEqual(old, snapshot)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token = os.path.join(self.tmp.name, "telegraph.json")
        with open(self.token, "w", encoding="utf-8") as fh:
            json.dump({"token": "secret-token-value", "path": "Pravila-chatu-Potsdam-11-07"}, fh)
        self.live = page()
        self.calls = []

        def fake_api(method, **params):
            self.calls.append((method, params))
            self.live["content"] = params["content"]
            return {"path": params["path"]}

        def fake_get(path):
            return copy.deepcopy(self.live)

        self.patches = [mock.patch.object(pr, "api", fake_api), mock.patch.object(pr, "get_page", fake_get),
                        mock.patch.object(pr.time, "sleep", lambda s: None)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_main(self, *argv):
        with mock.patch("sys.stdout") as out:
            code = pr.main(list(argv))
        printed = "".join(str(c.args[0]) for c in out.write.call_args_list if c.args)
        return code, printed

    def test_dry_sends_nothing_and_needs_no_token(self):
        code, out = self.run_main("--dry", "--token-file", os.path.join(self.tmp.name, "none.json"))
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [])
        self.assertIn("4.3 Барахолка", out)

    def test_apply_saves_backup_then_restore_brings_old_page_back(self):
        original = copy.deepcopy(self.live["content"])
        code, out = self.run_main("--apply", "--token-file", self.token)
        self.assertEqual(code, 0)
        self.assertNotIn("secret-token-value", out)
        self.assertEqual([m for m, _ in self.calls], ["editPage"])
        self.assertEqual(self.calls[0][1]["path"], "Pravila-chatu-Potsdam-11-07")
        self.assertEqual(self.calls[0][1]["title"], "Правила чату «Потсдам»")
        backups = [f for f in os.listdir(self.tmp.name) if f.startswith("rules_page.bak-")]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(self.tmp.name, backups[0]), encoding="utf-8") as fh:
            self.assertTrue(pr.same(json.load(fh)["content"], original))
        self.assertIn("раз на два тижні", "\n".join(pr.render(self.live["content"])))

        code, out = self.run_main("--restore", os.path.join(self.tmp.name, backups[0]), "--token-file", self.token)
        self.assertEqual(code, 0)
        self.assertNotIn("secret-token-value", out)
        self.assertTrue(pr.same(self.live["content"], original))

    def _like_telegraph(self):
        """Підставний editPage, який, як справжній Telegraph, сам дописує id до заголовків і target до посилань."""
        def dress(node):
            if isinstance(node, str):
                return node
            out = copy.deepcopy(node)
            if out["tag"] in ("h3", "h4"):
                out["attrs"] = {"id": "".join(out["children"]).replace(" ", "-")}
            if out["tag"] == "a":
                out["attrs"] = dict(out.get("attrs") or {}, target="_blank")
            if out.get("children"):
                out["children"] = [dress(c) for c in out["children"]]
            return out

        def fake_api(method, **params):
            self.calls.append((method, params))
            self.live["content"] = [dress(n) for n in params["content"]]
            return {"path": params["path"]}
        return fake_api

    def test_restore_returns_page_byte_for_byte(self):
        original = json.dumps(self.live, ensure_ascii=False, sort_keys=True)
        with mock.patch.object(pr, "api", self._like_telegraph()):
            self.assertEqual(self.run_main("--apply", "--token-file", self.token)[0], 0)
            backup = [f for f in os.listdir(self.tmp.name) if f.startswith("rules_page.bak-")][0]
            with open(os.path.join(self.tmp.name, backup), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["content"], json.loads(original)["content"])  # копія дослівна
            self.assertNotEqual(json.dumps(self.live, ensure_ascii=False, sort_keys=True), original)
            self.assertEqual(self.run_main("--restore", os.path.join(self.tmp.name, backup),
                                           "--token-file", self.token)[0], 0)
        self.assertEqual(json.dumps(self.live, ensure_ascii=False, sort_keys=True), original)
        self.assertEqual(self.calls[-1][1]["title"], "Правила чату «Потсдам»")
        self.assertEqual(self.calls[-1][1]["author_name"], "Чат «Потсдам»")

    def test_restore_accepts_saved_getpage_answer(self):
        """Запасна копія з ПК (rules-old.json) — відповідь getPage цілком: {"ok": true, "result": {...}}."""
        original = json.dumps(self.live["content"], ensure_ascii=False, sort_keys=True)
        wrapped = os.path.join(self.tmp.name, "rules-old.json")
        with open(wrapped, "w", encoding="utf-8") as fh:
            json.dump({"ok": True, "result": copy.deepcopy(self.live)}, fh, ensure_ascii=False)
        with mock.patch.object(pr, "api", self._like_telegraph()):
            self.run_main("--apply", "--token-file", self.token)
            code, out = self.run_main("--restore", wrapped, "--token-file", self.token)
        self.assertEqual(code, 0)
        self.assertNotIn("secret-token-value", out)
        self.assertEqual(json.dumps(self.live["content"], ensure_ascii=False, sort_keys=True), original)

    def test_useful_line_says_paid_ads_only(self):
        """Безкоштовна реклама благодійників (1.4) іде без бота, тож «лише через бота» — про платну."""
        new, _ = pr.patch(page()["content"])
        self.assertIn("• 📢 Платна реклама в чаті — лише через @AdvertisingPotsdam_bot (див. п. 1).", pr.render(new))

    def test_apply_on_changed_page_sends_nothing(self):
        self.live["content"][4]["children"][1] = li("1.2 Хтось уже поміняв ціни.")
        code, _ = self.run_main("--apply", "--token-file", self.token)
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.startswith("rules_page.bak-")], [])


if __name__ == "__main__":
    unittest.main()
