"""Проверки personal_backup.py на подставном дереве и подставном «Storage Box» (локальный каталог).

Запуск (нужны python3, gpg, zstd; на VPS — только во временном контейнере, не на живых базах):
  docker run --rm -v "$PWD":/src:ro python:3.12-alpine sh -c \
    "apk add --no-cache gnupg zstd tzdata >/dev/null && cp -r /src /w && cd /w && python -m unittest -v test_personal_backup"
"""
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import personal_backup as pb  # noqa: E402

GNUPG = tempfile.mkdtemp(prefix="pb-gnupg-")
os.chmod(GNUPG, 0o700)
os.environ["GNUPGHOME"] = GNUPG


def tearDownModule():
    subprocess.run(["gpgconf", "--kill", "gpg-agent"], capture_output=True)
    shutil.rmtree(GNUPG, ignore_errors=True)


def make_db(path, rows, wal=True):
    """База с таблицей transactions; при wal=True строки остаются в -wal (писатель открыт, как живой бот)."""
    c = sqlite3.connect(path)
    if wal:
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
    c.execute("create table if not exists transactions(id integer primary key, note text)")
    c.executemany("insert into transactions(note) values (?)", [(f"строка {i} " + "x" * 200,) for i in range(rows)])
    c.commit()
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="pb-test-"))
        for d in ("src/files/sub", "src/files/vendor", "box", "alerts"):
            (self.t / d).mkdir(parents=True)
        (self.t / "pass").write_text("test-passphrase\n")
        files = self.t / "src/files"
        (files / "a.json").write_text('{"x": 1}')
        (files / "sub/keep.txt").write_text("keep")
        (files / "vendor/big.bin").write_bytes(b"\0" * 1000)
        (files / "x.db").write_bytes(b"not here")
        (files / "y.json.bak-1").write_text("old")
        self.db = self.t / "src/finance.db"
        self.writer = make_db(self.db, 300)
        self.conf = self.t / "pb.conf"
        self.conf.write_text(
            "BOX=CHANGE_ME\n"
            f"PASSPHRASE_FILE={self.t}/pass\nWORK_DIR={self.t}/work\nALERTS={self.t}/alerts/admin_alerts.jsonl\n"
            f"LOCK={self.t}/lock\nZSTD_LEVEL=3\nMIN_FREE_MB=1\n"
            f"finance | sqlite | {self.db} | check=transactions\n"
            f"files   | dir    | {files} | exclude=*.db,vendor,*.bak*\n", encoding="utf-8")
        self.boxdir = self.t / "box/avtoceh-vps/personal"
        self.env = mock.patch.dict(os.environ, {"PB_BOX_LOCAL": str(self.t / "box"), "PB_NOW": "2026-12-24T04:15:00"})
        self.env.start()
        self.cfg, self.entries = pb.parse_conf(str(self.conf))

    def tearDown(self):
        self.env.stop()
        self.writer.close()
        shutil.rmtree(self.t, ignore_errors=True)

    def run_pb(self, *args, now=None):
        if now:
            os.environ["PB_NOW"] = now
        return pb.main(["--conf", str(self.conf), *args])

    def box(self):
        return sorted(os.listdir(self.boxdir)) if self.boxdir.exists() else []

    def alerts(self):
        p = self.t / "alerts/admin_alerts.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def fake(self, name, day: datetime, size=100):
        self.boxdir.mkdir(parents=True, exist_ok=True)
        fn = f"{name}-{day:%Y%m%d-%H%M%S}.db.zst.gpg"
        (self.boxdir / fn).write_bytes(os.urandom(size))
        return fn

    def decrypt(self, fn) -> bytes:
        buf = io.BytesIO()
        pb.decrypt_to(self.boxdir / fn, self.cfg, buf.write)
        return buf.getvalue()


class TestBackup(Base):
    def test_copy_includes_wal_rows_and_is_encrypted(self):
        self.assertEqual(self.run_pb(), 0)
        names = self.box()
        fin = [n for n in names if n.startswith("finance-")]
        self.assertEqual(fin, ["finance-20261224-041500.db.zst.gpg"])
        raw = (self.boxdir / fin[0]).read_bytes()
        self.assertNotIn(b"SQLite format 3", raw)          # на Box только шифрованное
        self.assertNotIn("строка".encode(), raw)
        out = self.t / "restored.db"
        out.write_bytes(self.decrypt(fin[0]))
        c = sqlite3.connect(out)
        self.assertEqual(c.execute("select count(*) from transactions").fetchone()[0], 300)   # строки из -wal тоже
        self.assertEqual(c.execute("pragma journal_mode").fetchone()[0], "delete")
        c.close()
        self.assertEqual(self.alerts(), [])
        self.assertFalse(any((self.t / "work").iterdir()))   # временные файлы убраны

    def test_live_db_untouched(self):
        before = (self.db.stat().st_size, os.path.getsize(str(self.db) + "-wal"))
        self.run_pb()
        self.assertEqual(before, (self.db.stat().st_size, os.path.getsize(str(self.db) + "-wal")))

    def test_dir_archive_excludes(self):
        self.run_pb()
        fn = [n for n in self.box() if n.startswith("files-")][0]
        self.assertTrue(fn.endswith(".tar.zst.gpg"))
        with tarfile.open(fileobj=io.BytesIO(self.decrypt(fn))) as tf:
            got = sorted(tf.getnames())
        self.assertEqual(got, ["files/.SOURCE.txt", "files/a.json", "files/sub/keep.txt"])

    def test_dry_writes_nothing(self):
        self.fake("finance", datetime(2026, 12, 1, 4, 15))
        before = self.box()
        self.assertEqual(self.run_pb("--dry"), 0)
        self.assertEqual(self.box(), before)
        self.assertFalse((self.t / "work").exists())
        self.assertEqual(self.alerts(), [])

    def test_only(self):
        self.run_pb("--only", "files")
        self.assertEqual([n for n in self.box() if n.startswith("finance-")], [])
        self.assertEqual(self.run_pb("--only", "nope"), 2)


class TestRetention(Base):
    def test_plan_gfs_daily_weekly_monthly(self):
        end = datetime(2026, 12, 24, 4, 15)          # четверг
        copies = [pb.Copy(f"c{i}", end - timedelta(days=i), 1) for i in range(120)]
        keep = {c.stamp.date().isoformat() for c in copies if c.name in pb.plan_keep(copies, self.cfg)}
        days = {(end - timedelta(days=i)).date().isoformat() for i in range(7)}            # 18–24.12
        sundays = {"2026-12-20", "2026-12-13", "2026-12-06"}                                # + неделя 21–27.12 (24.12)
        months = {"2026-12-01", "2026-11-01", "2026-10-01"}
        self.assertEqual(keep, days | sundays | months)
        self.assertLessEqual(len(keep), 14)

    def test_plan_minimum_three(self):
        d = datetime(2026, 9, 1, 4, 0)
        copies = [pb.Copy(f"c{i}", d + timedelta(minutes=i), 1) for i in range(5)]   # пять копий в один день
        keep = pb.plan_keep(copies, self.cfg)
        # дневная оставила бы одну (c4), месячная — самую раннюю в месяце (c0); минимум добавляет c3 и c2
        self.assertEqual(keep, {"c4", "c3", "c2", "c0"})
        self.assertEqual(pb.plan_keep(copies[:2], self.cfg), {"c0", "c1"})   # меньше минимума — не удаляется ничего

    def test_prune_on_box_matches_plan_and_spares_foreign(self):
        start = datetime(2026, 11, 14, 4, 15)
        old = [self.fake("finance", start + timedelta(days=i)) for i in range(40)]    # 14.11 – 23.12
        self.boxdir.joinpath("notes.txt").write_text("чужое")
        self.boxdir.joinpath("financex-20261101-041500.db.zst.gpg").write_bytes(b"x" * 100)
        self.boxdir.joinpath("finance-20261101.db.zst.gpg").write_bytes(b"x" * 100)   # не наш шаблон
        self.assertEqual(self.run_pb(), 0)
        entry = self.entries[0]
        now = [pb.Copy(n, datetime.strptime(n[8:23], "%Y%m%d-%H%M%S"), 1)
               for n in old + ["finance-20261224-041500.db.zst.gpg"]]
        want = pb.plan_keep(now, self.cfg)
        got = {n for n in self.box() if entry.rx.fullmatch(n)}
        self.assertEqual(got, want)
        self.assertGreater(len(old) + 1 - len(got), 20)        # старое действительно удалилось
        for foreign in ("notes.txt", "financex-20261101-041500.db.zst.gpg", "finance-20261101.db.zst.gpg"):
            self.assertIn(foreign, self.box())

    def test_clock_behind_no_prune(self):
        # на Box уже есть копия «из будущего» (часы сервера отстали): старое в эту ночь не удаляется
        start = datetime(2026, 11, 24, 4, 15)
        old = [self.fake("finance", start + timedelta(days=i)) for i in range(30)]     # 24.11 – 23.12
        old.append(self.fake("finance", datetime(2026, 12, 30, 4, 15)))
        self.assertEqual(self.run_pb(), 0)
        for n in old:
            self.assertIn(n, self.box())
        a = self.alerts()
        self.assertEqual([x["source"] for x in a], ["personal-backup:clock"])
        self.assertIn("отстают", a[0]["detail"])

    def test_clock_jumped_forward_no_prune_then_recovers(self):
        start = datetime(2026, 11, 1, 4, 15)
        old = [self.fake("finance", start + timedelta(days=i)) for i in range(30)]     # 01.11 – 30.11, сейчас 24.12
        self.assertEqual(self.run_pb(), 0)
        for n in old:
            self.assertIn(n, self.box())
        self.assertEqual([x["source"] for x in self.alerts()], ["personal-backup:clock"])
        # следующая ночь: свежая копия есть (вчера) — срок хранения работает как обычно
        self.assertEqual(self.run_pb(now="2026-12-25T04:15:00"), 0)
        left = [n for n in self.box() if n.startswith("finance-")]
        self.assertLess(len(left), len(old))
        self.assertIn("finance-20261225-041500.db.zst.gpg", left)

    def test_suspiciously_small_copy_keeps_old(self):
        start = datetime(2026, 11, 1, 4, 15)
        old = [self.fake("finance", start + timedelta(days=i), size=200_000) for i in range(30)]
        self.assertEqual(self.run_pb(), 0)
        for n in old:
            self.assertIn(n, self.box())
        self.assertIn("finance-20261224-041500.db.zst.gpg", self.box())
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertIn("мала", a[0]["title"])


class TestFailures(Base):
    def seed(self):
        start = datetime(2026, 11, 1, 4, 15)
        return [self.fake("finance", start + timedelta(days=i)) for i in range(30)]

    def test_low_space_skips_and_keeps_old(self):
        old = self.seed()
        with mock.patch.object(pb, "free_bytes", lambda p: 10):
            self.assertEqual(self.run_pb(), 1)
        self.assertEqual(self.box(), sorted(old))
        a = self.alerts()
        self.assertEqual({x["source"] for x in a}, {"personal-backup:finance", "personal-backup:files"})
        self.assertTrue(all("мало места" in x["detail"] for x in a))

    def test_corrupt_db_does_not_replace_good_copies(self):
        old = self.seed()
        self.writer.close()
        bad = self.t / "src/bad.db"
        make_db(bad, 2000, wal=False).close()
        with open(bad, "r+b") as fh:                 # испортить страницы b-дерева в середине файла
            fh.seek(4096 * 5)
            fh.write(b"\xff" * 4096 * 3)
        self.conf.write_text(self.conf.read_text(encoding="utf-8").replace(str(self.db), str(bad)), encoding="utf-8")
        self.assertEqual(self.run_pb(), 1)
        fin = [n for n in self.box() if n.startswith("finance-")]
        self.assertEqual(fin, sorted(old))           # ни новой копии, ни удалений
        self.assertTrue(any(n.startswith("files-") for n in self.box()))   # остальное скопировалось
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["source"], "personal-backup:finance")
        self.assertRegex(a[0]["detail"], "поврежден|не снялась")
        self.assertFalse(any((self.t / "work").iterdir()))

    def test_missing_source(self):
        self.writer.close()
        os.remove(self.db)
        for suf in ("-wal", "-shm"):
            if os.path.exists(str(self.db) + suf):
                os.remove(str(self.db) + suf)
        self.assertEqual(self.run_pb(), 1)
        self.assertIn("нет источника", self.alerts()[0]["detail"])

    def test_box_unreachable_one_line(self):
        old = self.seed()
        with mock.patch.object(pb.Box, "list", lambda self: None):
            self.assertEqual(self.run_pb(), 1)
        self.assertEqual(self.box(), sorted(old))
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["source"], "personal-backup:all")

    def test_checksum_mismatch_no_prune(self):
        old = self.seed()
        with mock.patch.object(pb.Box, "sha256", lambda self, n: "0" * 64):
            self.assertEqual(self.run_pb(), 1)
        for n in old:
            self.assertIn(n, self.box())
        self.assertTrue(any("контрольная сумма" in x["detail"] for x in self.alerts()))

    def test_alert_format_matches_admin_digest(self):
        with mock.patch.object(pb, "free_bytes", lambda p: 10):
            self.run_pb()
        for ev in self.alerts():
            float(ev["ts"])
            self.assertTrue(ev["source"].startswith("personal-backup:"))
            self.assertEqual(ev["kind"], "error")
            self.assertLessEqual(len(ev["title"]), 120)
            self.assertLessEqual(len(ev["detail"]), 200)

    def test_disk_reserve_kept(self):
        # 23.12 (проверка): места на «размер ×2» хватает, но после копии на диске VPS осталось бы меньше запаса — пропуск
        old = self.seed()
        self.conf.write_text(self.conf.read_text(encoding="utf-8") + "MIN_FREE_MB=2048\n", encoding="utf-8")
        with mock.patch.object(pb, "free_bytes", lambda p: 1 << 30):     # 1 ГБ свободно: база в разы меньше
            self.assertEqual(self.run_pb(), 1)
        self.assertEqual(self.box(), sorted(old))
        self.assertTrue(all("запас" in x["detail"] for x in self.alerts()))
        self.assertEqual(len(self.alerts()), 2)

    def test_many_failures_one_line(self):
        body = self.conf.read_text(encoding="utf-8")
        for i in range(4):
            body += f"gone{i} | sqlite | {self.t}/nope{i}.db\n"
        self.conf.write_text(body, encoding="utf-8")
        self.assertEqual(self.run_pb(), 1)
        a = self.alerts()
        self.assertEqual(len(a), 1)                      # 4 ошибки — одна строка в сводке, не четыре
        self.assertEqual(a[0]["source"], "personal-backup:many")
        self.assertIn("ошибок 4", a[0]["title"])
        self.assertIn("gone3", a[0]["detail"])
        self.assertTrue(any(n.startswith("finance-") for n in self.box()))   # остальные базы скопированы

    def test_leftovers_of_killed_run_removed(self):
        work = self.t / "work"
        work.mkdir()
        for n in ("finance-20261223-041500.db.zst.gpg", "finance.db", "check-files-20261220-041500.tar.zst.gpg", "keep.txt"):
            (work / n).write_bytes(b"x" * 10)
        self.assertEqual(self.run_pb(), 0)
        self.assertEqual(sorted(os.listdir(work)), ["keep.txt"])    # чужое не тронуто

    def test_no_alerts_dir_no_fake_volume(self):
        shutil.rmtree(self.t / "alerts")
        with mock.patch.object(pb, "free_bytes", lambda p: 10):
            self.run_pb()
        self.assertFalse((self.t / "alerts").exists())


class TestCheck(Base):
    def test_restore_check_ok_then_drop(self):
        self.assertEqual(self.run_pb(), 0)
        self.assertEqual(self.run_pb("--check", now="2026-12-24T05:15:00"), 0)
        self.assertEqual(self.alerts(), [])
        self.writer.executemany("insert into transactions(note) values (?)", [("новая",)] * 100)   # +33 %
        self.writer.commit()
        self.assertEqual(self.run_pb("--check", now="2026-12-24T05:20:00"), 1)
        a = self.alerts()
        self.assertEqual(len(a), 1)
        self.assertIn("transactions: в копии 300, в боевой 400", a[0]["detail"])
        self.assertFalse(any((self.t / "work").iterdir()))

    def test_small_growth_is_fine(self):
        self.run_pb()
        self.writer.executemany("insert into transactions(note) values (?)", [("новая",)] * 10)   # +3 %
        self.writer.commit()
        self.assertEqual(self.run_pb("--check", now="2026-12-24T05:15:00"), 0)

    def test_stale_and_missing(self):
        self.run_pb("--only", "finance", now="2026-12-20T04:15:00")
        self.assertEqual(self.run_pb("--check", now="2026-12-24T05:15:00"), 1)
        titles = [x["title"] for x in self.alerts()]
        self.assertTrue(any("старая" in t for t in titles))
        self.assertTrue(any("Нет ни одной копии «files»" in t for t in titles))


class TestConf(unittest.TestCase):
    def parse(self, body):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False, encoding="utf-8") as fh:
            fh.write(body)
        try:
            return pb.parse_conf(fh.name)
        finally:
            os.remove(fh.name)

    def test_errors(self):
        for body in ("a | sqlite | /x\na | sqlite | /y\n", "A | sqlite | /x\n", "a | dir | /x | check=t\n",
                     "a | glob | /x\n", "a | sqlite | rel/x\n", "NOPE=1\n", "a | sqlite | /x | check=bad-name\n",
                     "MIN_KEEP=0\n", "KEEP_DAILY=2\n", "BOX_DIR=../x\n", "a | zip | /x\n", "MIN_FREE_MB=-1\n",
                     "CLOCK_GAP_DAYS=0\n"):
            with self.assertRaises(pb.ConfError, msg=body):
                self.parse(body)

    def test_repo_conf_parses(self):
        cfg, entries = pb.parse_conf(os.path.join(os.path.dirname(os.path.abspath(__file__)), "personal-backup.conf"))
        names = [e.name for e in entries]
        for must in ("potsdambot-kb", "potsdambot-bot", "adbot", "finance", "bmw-cars", "mastera-files", "inspector",
                     "novosti", "german", "tourbot", "papa-bot", "bots-config"):
            self.assertIn(must, names)
        self.assertEqual([e.check for e in entries if e.name == "potsdambot-kb"], [["cards", "batches"]])
        with self.assertRaises(pb.ConfError):      # адрес ящика не вписан — без PB_BOX_LOCAL не запускается
            with mock.patch.dict(os.environ, {"PB_BOX_LOCAL": ""}):
                pb.Box(cfg)

    def test_name_prefix_does_not_capture_other_entry(self):
        a = pb.Entry(1, "potsdambot", "sqlite", "/x", {})
        self.assertIsNone(a.rx.fullmatch("potsdambot-kb-20261224-041500.db.zst.gpg"))
        self.assertIsNotNone(a.rx.fullmatch("potsdambot-20261224-041500.db.zst.gpg"))


if __name__ == "__main__":
    unittest.main()
