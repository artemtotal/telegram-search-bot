#!/usr/bin/env python3
"""Ночная внешняя копия личных баз Артёма на Storage Box (23.12.2026).

Зачем: ночная копия VPS (avtoceh-apps-backup.sh) берёт только рабочее (Автоцех). Справочник чата kb.db, база
Потсдамбота, рекламного бота, finance-keeper, bmw-finder, каталог мастеров, Inspector и остальные личные базы
лежали только на диске VPS: потеря диска = потеря всего личного.

Что делает (хост VPS, systemd personal-backup.timer 04:15 по Берлину, по одной базе за раз):
  sqlite — онлайн-копия (тот же механизм, что `sqlite3 .backup`; источник открывается только на чтение),
           PRAGMA integrity_check копии; повреждённая копия не заливается и старые копии не трогает;
  dir    — tar каталога (шаблоны exclude/include), glob — tar выбранных файлов (.env, compose);
  потом zstd → gpg (симметрично, AES256, тот же файл-пароль, что у копий Автоцеха) → проверка, что зашифрованное
  расшифровывается обратно в ту же копию (sha256) → заливка rsync на Box в BOX_DIR → сверка sha256 на Box.
  Срок хранения: 7 дневных + 4 недельных + 3 месячных (см. plan_keep), минимум MIN_KEEP последних не удаляется никогда.
  Старое удаляется только у той базы, чья свежая копия залита и проверена и не подозрительно мала.
Перед каждой базой: свободно в WORK_DIR не меньше размера базы ×2 + MIN_FREE_MB (запас для ботов), иначе база пропускается.
Часы под подозрением (на Box копия «из будущего» или самая свежая старше CLOCK_GAP_DAYS): копии льются, старое не удаляется.
Временные файлы убитого прошлого запуска убираются в начале следующего.

Ошибки: Артёму мгновенно ничего. Строка в копилку вечерней сводки Потсдамбота 21:00 (config/admin_alerts.jsonl,
тот же формат, что пишет user_jobs/admin_digest.queue и сторож potsdambot-guard).

Запуск:  personal_backup.py [--conf /etc/personal-backup.conf]          ночная копия
         personal_backup.py --check                                    проверка восстановления (раз в неделю)
         personal_backup.py --dry [--check]                            ничего не пишет: что бы сделал
         personal_backup.py --only potsdambot-kb,adbot                 только эти строки
Проверка без Box: PB_BOX_LOCAL=<каталог> (вместо ящика), PB_NOW=2026-12-24T04:15:00 (время по Берлину).
Выключить: systemctl disable --now personal-backup.timer personal-backup-check.timer
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import glob
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    BERLIN = ZoneInfo("Europe/Berlin")
except Exception:  # noqa: BLE001  нет tzdata: местное время сервера
    BERLIN = None

DEFAULTS = {
    "BOX": "",                       # u…@u….your-storagebox.de: как box= в avtoceh-apps-backup.sh (в git не кладём)
    "BOX_PORT": "23",
    "BOX_KEY": "/root/.ssh/id_storagebox_backup",
    "BOX_KNOWN_HOSTS": "/root/.ssh/known_hosts_storagebox",
    "BOX_DIR": "avtoceh-vps/personal",
    "BOX_BWLIMIT": "5000",           # КБ/с, как у копий Автоцеха
    "PASSPHRASE_FILE": "/opt/authentik/backup-passphrase.txt",
    "WORK_DIR": "/var/tmp/personal-backup",
    "ALERTS": "/var/lib/docker/volumes/tgbot_tgbot_data/_data/admin_alerts.jsonl",
    "LOCK": "/run/lock/personal-backup.lock",
    "KEEP_DAILY": "7",
    "KEEP_WEEKLY": "4",
    "KEEP_MONTHLY": "3",
    "MIN_KEEP": "3",
    "RATIO": "0.5",                  # свежая копия меньше RATIO × обычного размера — строка в сводку, старое не удаляем
    "CHECK_DROP": "0.05",            # проверка восстановления: строк в копии меньше боевой больше чем на 5 % — строка в сводку
    "STALE_DAYS": "2",               # проверка: последняя копия старше — строка в сводку
    "ZSTD_LEVEL": "10",
    "MIN_FREE_MB": "2048",           # 23.12 (проверка): после временных файлов на диске VPS должно остаться не меньше:
                                     # боты пишут свои базы на тот же диск (занят на 84 %)
    "CLOCK_GAP_DAYS": "3",           # самая свежая копия на Box старше — часы ушли вперёд (или копии стояли): ничего не удаляем
    "MAX_LINES": "3",                # ошибок за запуск больше — одна общая строка в сводку вместо 24 одинаковых
}
INTS = ("KEEP_DAILY", "KEEP_WEEKLY", "KEEP_MONTHLY", "MIN_KEEP", "STALE_DAYS", "ZSTD_LEVEL", "BOX_PORT", "BOX_BWLIMIT",
        "MIN_FREE_MB", "CLOCK_GAP_DAYS", "MAX_LINES")
FLOATS = ("RATIO", "CHECK_DROP")
KINDS = ("sqlite", "dir", "glob")
NAME_RX = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
TABLE_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
COPY_TAIL = r"-(?P<d>\d{8})-(?P<t>\d{6})\.(?P<ext>db|tar)\.(?P<comp>zst|gz)\.gpg"
# временные файлы этого сценария в WORK_DIR (остаются, если прошлый запуск убили: OOM, TimeoutStartSec, перезагрузка)
LEFTOVER_RX = re.compile(r"(check-)?[a-z0-9][a-z0-9-]{0,40}(\.(db|tar)|-\d{8}-\d{6}\.(db|tar)\.(zst|gz)\.gpg)(-journal)?")

# подменяется в проверках
def free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


class ConfError(Exception):
    pass


class Entry:
    def __init__(self, no: int, name: str, kind: str, src: str, opts: dict):
        self.no, self.name, self.kind, self.src = no, name, kind, src
        self.check = opts.get("check", [])
        self.exclude = opts.get("exclude", [])
        self.include = opts.get("include", [])
        self.rx = re.compile(re.escape(name) + COPY_TAIL + r"\Z")

    @property
    def ext(self) -> str:
        return "db" if self.kind == "sqlite" else "tar"


class Copy:
    __slots__ = ("name", "stamp", "size")

    def __init__(self, name: str, stamp: datetime, size: int):
        self.name, self.stamp, self.size = name, stamp, size


# ---------- настройки ----------
def parse_conf(path: str):
    cfg = dict(DEFAULTS)
    entries: list[Entry] = []
    seen = set()
    with open(path, encoding="utf-8") as fh:
        for no, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
            if "|" not in line:
                m = re.fullmatch(r"([A-Z_]+)\s*=\s*(.*)", line)
                if not m:
                    raise ConfError(f"строка {no}: не понимаю «{line}»")
                if m.group(1) not in DEFAULTS:
                    raise ConfError(f"строка {no}: неизвестная настройка {m.group(1)}")
                cfg[m.group(1)] = m.group(2).strip()
                continue
            f = [x.strip() for x in line.split("|")]
            if len(f) == 3:
                f.append("")
            if len(f) != 4:
                raise ConfError(f"строка {no}: нужно «имя | вид | источник | параметры»")
            name, kind, src, optstr = f
            if not NAME_RX.fullmatch(name):
                raise ConfError(f"строка {no}: имя «{name}» (латиница в нижнем регистре, цифры, «-»)")
            if name in seen:
                raise ConfError(f"строка {no}: имя {name} уже было")
            seen.add(name)
            if kind not in KINDS:
                raise ConfError(f"строка {no}: вид «{kind}» (нужно {', '.join(KINDS)})")
            if not src.startswith("/"):
                raise ConfError(f"строка {no}: источник — полный путь")
            opts: dict = {}
            for tok in optstr.split():
                k, sep, v = tok.partition("=")
                if not sep or k not in ("check", "exclude", "include"):
                    raise ConfError(f"строка {no}: параметр «{tok}» (check=, exclude=, include=)")
                opts[k] = [x for x in v.split(",") if x]
            if kind != "sqlite" and "check" in opts:
                raise ConfError(f"строка {no}: check= только у sqlite")
            if kind == "sqlite" and ("exclude" in opts or "include" in opts):
                raise ConfError(f"строка {no}: у sqlite не бывает exclude/include")
            if kind == "glob" and not opts.get("include"):
                raise ConfError(f"строка {no}: у glob нужен include=")
            for t in opts.get("check", []):
                if not TABLE_RX.fullmatch(t):
                    raise ConfError(f"строка {no}: таблица «{t}»")
            entries.append(Entry(no, name, kind, src, opts))
    for k in INTS:
        try:
            cfg[k] = int(cfg[k])
        except ValueError:
            raise ConfError(f"{k}={cfg[k]}: нужно целое") from None
    for k in FLOATS:
        try:
            cfg[k] = float(str(cfg[k]).replace(",", "."))
        except ValueError:
            raise ConfError(f"{k}={cfg[k]}: нужно число") from None
    if cfg["MIN_KEEP"] < 1 or cfg["KEEP_DAILY"] < cfg["MIN_KEEP"]:
        raise ConfError("MIN_KEEP ≥ 1 и KEEP_DAILY ≥ MIN_KEEP")
    if cfg["MIN_FREE_MB"] < 0 or cfg["CLOCK_GAP_DAYS"] < 1 or cfg["MAX_LINES"] < 1:
        raise ConfError("MIN_FREE_MB ≥ 0, CLOCK_GAP_DAYS ≥ 1, MAX_LINES ≥ 1")
    if not 0.1 <= cfg["RATIO"] <= 0.95:
        raise ConfError("RATIO от 0,1 до 0,95")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*", cfg["BOX_DIR"]) or ".." in cfg["BOX_DIR"].split("/"):
        raise ConfError(f"BOX_DIR={cfg['BOX_DIR']}")
    return cfg, entries


# ---------- хранилище ----------
class Box:
    """Storage Box по ssh/rsync/sftp (как avtoceh-apps-backup.sh и уборщик); PB_BOX_LOCAL — каталог вместо ящика."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.local = os.environ.get("PB_BOX_LOCAL", "")
        self.dir = cfg["BOX_DIR"].strip("/")
        if not self.local and (not cfg["BOX"] or "CHANGE_ME" in cfg["BOX"]):
            raise ConfError("BOX не задан: впишите адрес ящика (как box= в /usr/local/sbin/avtoceh-apps-backup.sh)")

    def _opts(self) -> list[str]:
        c = self.cfg
        return ["-i", c["BOX_KEY"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", f"UserKnownHostsFile={c['BOX_KNOWN_HOSTS']}", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30"]

    def ssh(self, cmd: str, timeout: int = 300):
        try:
            r = subprocess.run(["ssh", "-n", "-p", str(self.cfg["BOX_PORT"]), *self._opts(), self.cfg["BOX"], cmd],
                               capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            return 255, ""
        return r.returncode, r.stdout

    def _ldir(self) -> str:
        return os.path.join(self.local, *self.dir.split("/"))

    def ensure_dir(self) -> None:
        if self.local:
            os.makedirs(self._ldir(), exist_ok=True)
            return
        parts = self.dir.split("/")
        for i in range(1, len(parts) + 1):
            self.ssh("mkdir " + "/".join(parts[:i]))   # уже есть — ошибка, не страшно

    def list(self):
        """{имя файла: размер} или None (ящик не ответил)."""
        if self.local:
            d = self._ldir()
            if not os.path.isdir(d):
                return None
            return {e.name: e.stat().st_size for e in os.scandir(d) if e.is_file(follow_symlinks=False)}
        rc, out = self.ssh(f"ls -l {self.dir}")
        if rc != 0:
            return None
        res = {}
        for line in out.splitlines():
            f = line.split(None, 8)
            if len(f) == 9 and f[0].startswith("-") and f[4].isdigit():
                res[f[8]] = int(f[4])
        return res

    def put(self, src: Path, name: str) -> bool:
        if self.local:
            tmp = os.path.join(self._ldir(), f".{name}.part")
            shutil.copyfile(src, tmp)
            os.replace(tmp, os.path.join(self._ldir(), name))
            return True
        rsh = "ssh -p " + str(self.cfg["BOX_PORT"]) + " " + " ".join(shlex.quote(o) for o in self._opts())
        try:   # rsync пишет во временный файл и переименовывает: половинчатой копии под настоящим именем не бывает
            r = subprocess.run(["rsync", "--no-o", "--no-g", "--chmod=F600", "--timeout=300",
                                f"--bwlimit={self.cfg['BOX_BWLIMIT']}", "-e", rsh, str(src),
                                f"{self.cfg['BOX']}:{self.dir}/{name}"], capture_output=True, text=True, timeout=7200)
        except (subprocess.TimeoutExpired, OSError):
            return False
        return r.returncode == 0

    def get(self, name: str, dst: Path) -> bool:
        if self.local:
            try:
                shutil.copyfile(os.path.join(self._ldir(), name), dst)
                return True
            except OSError:
                return False
        rsh = "ssh -p " + str(self.cfg["BOX_PORT"]) + " " + " ".join(shlex.quote(o) for o in self._opts())
        try:
            r = subprocess.run(["rsync", "--timeout=300", "-e", rsh, f"{self.cfg['BOX']}:{self.dir}/{name}", str(dst)],
                               capture_output=True, text=True, timeout=7200)
        except (subprocess.TimeoutExpired, OSError):
            return False
        return r.returncode == 0

    def sha256(self, name: str):
        if self.local:
            try:
                return sha256_file(Path(self._ldir()) / name)
            except OSError:
                return None
        rc, out = self.ssh(f"sha256sum {self.dir}/{name}", timeout=1800)
        tok = out.split()[0] if rc == 0 and out.split() else ""
        return tok if re.fullmatch(r"[0-9a-f]{64}", tok) else None

    def rm(self, names: list[str]) -> list[str]:
        """Удалить файлы; вернуть те, что остались (не удалились или не удалось проверить)."""
        if not names:
            return []
        if self.local:
            bad = []
            for n in names:
                try:
                    os.remove(os.path.join(self._ldir(), n))
                except FileNotFoundError:
                    pass
                except OSError:
                    bad.append(n)
            return bad
        batch = "".join(f'-rm "{self.dir}/{n}"\n' for n in names)   # «-»: ошибка одного не обрывает остальные
        try:
            subprocess.run(["sftp", "-q", "-P", str(self.cfg["BOX_PORT"]), *self._opts(), "-b", "-", self.cfg["BOX"]],
                           input=batch, capture_output=True, text=True, timeout=1800)
        except (subprocess.TimeoutExpired, OSError):
            pass
        after = self.list()
        if after is None:
            return list(names)
        return [n for n in names if n in after]


# ---------- копии и срок хранения ----------
def parse_copies(e: Entry, listing: dict) -> list[Copy]:
    out = []
    for name, size in listing.items():
        m = e.rx.fullmatch(name)
        if not m:
            continue
        try:
            st = datetime.strptime(m.group("d") + m.group("t"), "%Y%m%d%H%M%S")
        except ValueError:
            continue
        out.append(Copy(name, st, size))
    out.sort(key=lambda c: (c.stamp, c.name), reverse=True)
    return out


def plan_keep(copies: list[Copy], cfg: dict) -> set[str]:
    """Какие копии оставить. copies — одной базы. Дневные: самая свежая копия каждого из KEEP_DAILY последних дней,
    где копии есть; недельные: самая свежая копия каждой из KEEP_WEEKLY последних недель (у полной недели это
    воскресенье); месячные: самая ранняя копия каждого из KEEP_MONTHLY последних месяцев (это 1-е число);
    MIN_KEEP самых свежих — всегда. Пропущенные ночи не сокращают хранение: считаются дни, где копия есть."""
    cs = sorted(copies, key=lambda c: (c.stamp, c.name), reverse=True)
    keep = {c.name for c in cs[:cfg["MIN_KEEP"]]}
    days: "OrderedDict" = OrderedDict()
    weeks: "OrderedDict" = OrderedDict()
    for c in cs:
        days.setdefault(c.stamp.date(), c)
        weeks.setdefault(tuple(c.stamp.isocalendar())[:2], c)
    keep |= {c.name for c in list(days.values())[:cfg["KEEP_DAILY"]]}
    keep |= {c.name for c in list(weeks.values())[:cfg["KEEP_WEEKLY"]]}
    months: dict = {}
    for c in reversed(cs):                       # от старых к новым: первая в месяце — самая ранняя
        months.setdefault((c.stamp.year, c.stamp.month), c)
    for key in sorted(months, reverse=True)[:cfg["KEEP_MONTHLY"]]:
        keep.add(months[key].name)
    return keep


# ---------- работа с файлами ----------
def sha256_file(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _match(pats: list[str], rel: str) -> bool:
    base = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(rel, p) or fnmatch.fnmatchcase(base, p) for p in pats)


def select_files(e: Entry) -> list[tuple[str, str]]:
    """[(полный путь, путь внутри архива)] для dir/glob. В исключённые каталоги не заходит."""
    out = []
    if e.kind == "glob":
        seen = set()
        for pat in e.include:
            for p in sorted(glob.glob(os.path.join(e.src, pat), recursive=True)):
                if os.path.isfile(p) and not os.path.islink(p) and p not in seen:
                    seen.add(p)
                    out.append((p, os.path.relpath(p, e.src).replace(os.sep, "/")))
        return out
    for root, dirs, files in os.walk(e.src, followlinks=False):
        rel_root = os.path.relpath(root, e.src).replace(os.sep, "/")
        rel_root = "" if rel_root == "." else rel_root + "/"
        dirs[:] = sorted(d for d in dirs if not _match(e.exclude, rel_root + d))
        for f in sorted(files):
            rel = rel_root + f
            p = os.path.join(root, f)
            if os.path.islink(p) or _match(e.exclude, rel):
                continue
            if e.include and not _match(e.include, rel):
                continue
            out.append((p, rel))
    return out


def source_size(e: Entry) -> int:
    if e.kind == "sqlite":
        return sum(os.path.getsize(p) for p in (e.src, e.src + "-wal") if os.path.exists(p))
    total = 0
    for p, _ in select_files(e):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total


def ro_uri(p) -> str:
    return Path(p).resolve().as_uri() + "?mode=ro"


def sqlite_copy(src: str, dst: Path) -> None:
    """Онлайн-копия (backup API, как `.backup`). Источник — только чтение; если так не открывается (WAL без -shm),
    обычное открытие, как у avtoceh-apps-backup.sh. Копия переводится из WAL в обычный журнал."""
    try:
        s = sqlite3.connect(ro_uri(src), uri=True, timeout=20)
        s.execute("select count(*) from sqlite_master").fetchone()
    except sqlite3.OperationalError:
        s = sqlite3.connect(src, timeout=20)
    try:
        d = sqlite3.connect(str(dst))
        try:
            s.backup(d)
            d.execute("pragma journal_mode=delete")
        finally:
            d.close()
    finally:
        s.close()


def integrity(p) -> str:
    try:
        c = sqlite3.connect(str(p))
        try:
            rows = c.execute("pragma integrity_check").fetchall()
        finally:
            c.close()
    except sqlite3.DatabaseError as ex:
        return f"{type(ex).__name__}: {ex}"
    return "ok" if rows == [("ok",)] else "; ".join(str(r[0]) for r in rows[:3])


def make_tar(e: Entry, dst: Path) -> tuple[int, int]:
    """→ (файлов в архиве, пропущено из-за ошибок чтения)."""
    n = skipped = 0
    with tarfile.open(dst, "w") as tf:
        info = f"источник: {e.src}\nвид: {e.kind}\n".encode()
        ti = tarfile.TarInfo(f"{e.name}/.SOURCE.txt")
        ti.size, ti.mtime = len(info), int(time.time())
        tf.addfile(ti, io.BytesIO(info))
        for p, rel in select_files(e):
            try:
                tf.add(p, arcname=f"{e.name}/{rel}", recursive=False)
                n += 1
            except OSError:      # файл исчез или меняется во время чтения: пропуск, не провал всей копии
                skipped += 1
    return n, skipped


def _comp_cmd(cfg: dict):
    if shutil.which("zstd"):
        return "zst", ["zstd", "-q", "-T2", f"-{cfg['ZSTD_LEVEL']}", "-c"]
    return "gz", ["gzip", "-6", "-c"]


def _decomp_cmd(name: str):
    return ["zstd", "-q", "-dc"] if ".zst." in name else ["gzip", "-dc"]


def encrypt(raw: Path, out: Path, cfg: dict) -> None:
    _, comp = _comp_cmd(cfg)
    with open(raw, "rb") as fin:
        p1 = subprocess.Popen(comp, stdin=fin, stdout=subprocess.PIPE)
        p2 = subprocess.Popen(["gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback", "--symmetric",
                               "--cipher-algo", "AES256", "--compress-algo", "none",
                               "--passphrase-file", cfg["PASSPHRASE_FILE"], "-o", str(out)],
                              stdin=p1.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p1.stdout.close()
        p2.wait()
        p1.wait()
    if p1.returncode or p2.returncode:
        raise RuntimeError(f"сжатие/шифрование: коды {p1.returncode}/{p2.returncode}")


def decrypt_to(src: Path, cfg: dict, sink) -> None:
    """Расшифровать и распаковать src, отдавая куски в sink(bytes)."""
    p1 = subprocess.Popen(["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
                           "--passphrase-file", cfg["PASSPHRASE_FILE"], "-d", str(src)],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p2 = subprocess.Popen(_decomp_cmd(src.name), stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p1.stdout.close()
    for chunk in iter(lambda: p2.stdout.read(1 << 20), b""):
        sink(chunk)
    p2.stdout.close()
    p2.wait()
    p1.wait()
    if p1.returncode or p2.returncode:
        raise RuntimeError(f"расшифровка/распаковка: коды {p1.returncode}/{p2.returncode}")


def decrypt_sha(src: Path, cfg: dict) -> str:
    h = hashlib.sha256()
    decrypt_to(src, cfg, h.update)
    return h.hexdigest()


def count_rows(p, tables: list[str], timeout_ms: int = 3000) -> dict:
    """{таблица: строк или None}; база открывается только на чтение."""
    res = {}
    c = sqlite3.connect(ro_uri(p), uri=True, timeout=timeout_ms / 1000)
    try:
        for t in tables:
            try:
                res[t] = c.execute(f'select count(*) from "{t}"').fetchone()[0]
            except sqlite3.DatabaseError:
                res[t] = None
    finally:
        c.close()
    return res


def mb(n: float) -> str:
    return f"{n / 1048576:.1f} МБ".replace(".", ",")


# ---------- сводка ----------
class Report:
    """Строки копятся за запуск и пишутся в копилку в конце (flush): до MAX_LINES — по одной на базу, больше — одна
    общая строка (общая беда вроде полного диска или сломанного gpg не должна дать 24 строки в сводке)."""

    def __init__(self, cfg: dict, dry: bool):
        self.cfg, self.dry, self.n = cfg, dry, 0
        self.buf: list[dict] = []

    def alert(self, source: str, title: str, detail: str) -> None:
        """Строка в копилку вечерней сводки 21:00 (не мгновенно)."""
        self.n += 1
        print(f"СВОДКА [{source}] {title}: {detail}", flush=True)
        if self.dry:
            return
        self.buf.append({"ts": time.time(), "source": f"personal-backup:{source}", "kind": "error",
                         "title": title[:120], "detail": detail[:200]})

    def flush(self) -> None:
        evs, self.buf = self.buf, []
        if not evs:
            return
        if len(evs) > self.cfg["MAX_LINES"]:
            names = [e["source"].split(":", 1)[1] for e in evs]
            evs = [{"ts": evs[-1]["ts"], "source": "personal-backup:many", "kind": "error",
                    "title": f"Копии личных баз: ошибок {len(evs)} за запуск (подробно: journalctl -u personal-backup)"[:120],
                    "detail": (f"{evs[0]['title']}: {evs[0]['detail']}; ещё: {', '.join(names[1:])}")[:200]}]
        self._write(evs)

    def _write(self, evs: list[dict]) -> None:
        path = self.cfg["ALERTS"]
        if not os.path.isdir(os.path.dirname(path)):   # том Потсдамбота пропал: не создаём фальшивый каталог
            print(f"копилка сводки недоступна: {path}", file=sys.stderr, flush=True)
            return
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in evs))
        except OSError as ex:
            print(f"копилка сводки: {type(ex).__name__}", file=sys.stderr, flush=True)


# ---------- ночная копия ----------
def backup_one(e: Entry, cfg: dict, box: Box, listing: dict, now: datetime, rep: Report, dry: bool):
    """→ (успех, список имён к удалению)."""
    work = Path(cfg["WORK_DIR"])
    ext_c, _ = _comp_cmd(cfg)
    fname = f"{e.name}-{now:%Y%m%d-%H%M%S}.{e.ext}.{ext_c}.gpg"
    prev = parse_copies(e, listing)

    def fail(why: str):
        rep.alert(e.name, f"Ночная копия «{e.name}» не сделана", why)
        return False, []

    if not os.path.exists(e.src):
        return fail(f"нет источника {e.src}")
    size = source_size(e)
    if e.kind != "sqlite" and size == 0 and not select_files(e):
        return fail(f"в {e.src} нечего копировать (всё исключено или пусто)")
    if not dry:
        work.mkdir(parents=True, exist_ok=True)
    free = free_bytes(str(work if work.exists() else work.parent))
    reserve = cfg["MIN_FREE_MB"] * 1048576
    if free < 2 * size + reserve:
        return fail(f"мало места: свободно {mb(free)}, нужно {mb(2 * size)} (размер ×2) + запас {mb(reserve)}; "
                    "база пропущена, старые копии целы")
    if dry:
        keep = plan_keep(prev + [Copy(fname, now.replace(tzinfo=None), 0)], cfg)
        drop = [c.name for c in prev if c.name not in keep]
        print(f"[dry] {e.name}: {e.kind} {mb(size)}, копий на Box {len(prev)}, после свежей удалил бы {len(drop)}", flush=True)
        return True, []
    raw = work / f"{e.name}.{e.ext}"
    enc = work / fname
    try:
        for p in (raw, enc):
            p.unlink(missing_ok=True)
        if e.kind == "sqlite":
            try:
                sqlite_copy(e.src, raw)
            except sqlite3.DatabaseError as ex:
                return fail(f"копия не снялась: {type(ex).__name__}: {ex}")
            chk = integrity(raw)
            if chk != "ok":
                return fail(f"копия повреждена (integrity_check: {chk[:120]}); старые копии не тронуты")
            note = ""
        else:
            n, skipped = make_tar(e, raw)
            if n == 0:
                return fail("в архив не попало ни одного файла")
            note = f", файлов {n}" + (f", пропущено {skipped}" if skipped else "")
        raw_sha, raw_size = sha256_file(raw), raw.stat().st_size
        encrypt(raw, enc, cfg)
        if decrypt_sha(enc, cfg) != raw_sha:
            return fail("зашифрованная копия не расшифровывается в исходную")
        raw.unlink()
        enc_sha, enc_size = sha256_file(enc), enc.stat().st_size
        if not box.put(enc, fname):
            return fail("не залилась на Storage Box")
        if box.sha256(fname) != enc_sha:
            return fail("на Storage Box не совпала контрольная сумма")
        print(f"{e.name}: {mb(raw_size)} → {mb(enc_size)}, залито {fname}{note}", flush=True)
        sizes = [c.size for c in prev[:7] if c.size > 0]
        med = statistics.median(sizes) if sizes else 0
        if med and enc_size < cfg["RATIO"] * med:
            rep.alert(e.name, f"Ночная копия «{e.name}» подозрительно мала",
                      f"{mb(enc_size)} при обычных {mb(med)}; старые копии не удаляю")
            return True, []
        keep = plan_keep(prev + [Copy(fname, now.replace(tzinfo=None), enc_size)], cfg)
        return True, [c.name for c in prev if c.name not in keep]
    except (OSError, RuntimeError) as ex:
        return fail(f"{type(ex).__name__}: {ex}")
    finally:
        for p in (raw, enc):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def clean_work(cfg: dict) -> int:
    """Убрать временные файлы прошлого запуска, который убили посреди работы (иначе они копятся на диске VPS).
    Трогает только файлы с именами этого сценария; вызывается под замком."""
    work = cfg["WORK_DIR"]
    n = 0
    if not os.path.isdir(work):
        return 0
    for e in os.scandir(work):
        if e.is_file(follow_symlinks=False) and LEFTOVER_RX.fullmatch(e.name):
            try:
                os.remove(e.path)
                n += 1
            except OSError:
                pass
    if n:
        print(f"убрал {n} временных файлов прошлого запуска в {work}", flush=True)
    return n


def clock_problem(listing: dict, entries: list[Entry], now: datetime, cfg: dict):
    """Причина не удалять старые копии в этот раз (часы сервера под подозрением) или None.
    Срок хранения считается от даты в имени: ушли часы — «свежая» копия получит чужую дату и вытеснит хорошие."""
    if not 2026 <= now.year <= 2100:
        return f"дата на сервере {now:%d.%m.%Y} неправдоподобна"
    stamps = [c.stamp for e in entries for c in parse_copies(e, listing)]
    if not stamps:
        return None                                   # первая ночь: удалять нечего
    mx = max(stamps)
    if mx > now + timedelta(hours=1):
        return f"на Box есть копия от {mx:%d.%m.%Y %H:%M} — позже текущего времени {now:%d.%m.%Y %H:%M}: часы сервера отстают?"
    if now - mx > timedelta(days=cfg["CLOCK_GAP_DAYS"]):
        return (f"самая свежая копия на Box от {mx:%d.%m.%Y}, сейчас {now:%d.%m.%Y}: часы ушли вперёд или копии "
                f"не шли больше {cfg['CLOCK_GAP_DAYS']} дн.")
    return None


def run_backup(cfg: dict, entries: list[Entry], box: Box, now: datetime, rep: Report, dry: bool) -> int:
    if not dry:
        clean_work(cfg)
    if not os.path.isfile(cfg["PASSPHRASE_FILE"]):
        rep.alert("all", "Ночная копия личных баз не сделана", f"нет файла-пароля {cfg['PASSPHRASE_FILE']}")
        return 1
    if not dry:
        box.ensure_dir()
    listing = box.list()
    if listing is None and dry:
        print("[dry] каталог на Box не читается (его ещё нет или ящик не ответил): считаю пустым", flush=True)
        listing = {}
    if listing is None:
        rep.alert("all", "Ночная копия личных баз не сделана", "Storage Box не ответил; старые копии целы")
        return 1
    clock = clock_problem(listing, entries, now, cfg)   # по списку ДО этой ночи
    ok = 0
    to_delete: list[str] = []
    for e in entries:
        good, drop = backup_one(e, cfg, box, listing, now, rep, dry)
        ok += good
        to_delete += drop
    if to_delete and clock:
        rep.alert("clock", "Копии личных баз: старые копии не удалял", f"{clock}; свежие копии залиты, "
                  f"удаление {len(to_delete)} старых отложено до ночи с верными часами")
        to_delete = []
    if to_delete and not dry:
        left = box.rm(to_delete)
        print(f"срок хранения: удалено {len(to_delete) - len(left)} старых копий" +
              (f", не удалились {len(left)}: {', '.join(left[:5])}" if left else ""), flush=True)
    after = listing if dry else (box.list() or {})
    mine = [n for n in after if any(e.rx.fullmatch(n) for e in entries)]
    total = sum(after[n] for n in mine)
    print(f"{'[dry] ' if dry else ''}итог {datetime.now():%Y-%m-%dT%H:%M:%S}: успешно {ok} из {len(entries)}, "
          f"на Box {len(mine)} файлов, {mb(total)}", flush=True)
    return 0 if ok == len(entries) else 1


# ---------- проверка восстановления ----------
def restore_test(e: Entry, newest: Copy, cfg: dict, box: Box, rep: Report, dry: bool) -> None:
    work = Path(cfg["WORK_DIR"])
    live_size = source_size(e) if os.path.exists(e.src) else 0
    need = newest.size + 2 * max(live_size, newest.size) + cfg["MIN_FREE_MB"] * 1048576
    if not dry:
        work.mkdir(parents=True, exist_ok=True)
    free = free_bytes(str(work if work.exists() else work.parent))
    if free < need:
        rep.alert(e.name, f"Проверка восстановления «{e.name}» пропущена", f"мало места: свободно {mb(free)}, нужно {mb(need)}")
        return
    if dry:
        print(f"[dry] {e.name}: скачал бы {newest.name} и сравнил {', '.join(e.check)}", flush=True)
        return
    enc = work / f"check-{newest.name}"
    db = work / f"check-{e.name}.db"
    try:
        if not box.get(newest.name, enc):
            rep.alert(e.name, f"Проверка восстановления «{e.name}» не прошла", f"не скачалась {newest.name}")
            return
        with open(db, "wb") as fh:
            decrypt_to(enc, cfg, fh.write)
        enc.unlink()
        chk = integrity(db)
        if chk != "ok":
            rep.alert(e.name, f"Проверка восстановления «{e.name}» не прошла", f"копия {newest.name} повреждена: {chk[:120]}")
            return
        copy_n = count_rows(db, e.check)
        try:
            live_n = count_rows(e.src, e.check)
        except sqlite3.DatabaseError as ex:
            live_n = {t: None for t in e.check}
            print(f"{e.name}: боевая база не читается ({type(ex).__name__}), сравнение пропущено", flush=True)
        bad = []
        for t in e.check:
            c, l = copy_n.get(t), live_n.get(t)
            if c is None:
                bad.append(f"{t}: нет в копии")
            elif l is not None and l > 0 and c < l * (1 - cfg["CHECK_DROP"]):
                bad.append(f"{t}: в копии {c}, в боевой {l}")
        line = ", ".join(f"{t} {copy_n.get(t)}/{live_n.get(t)}" for t in e.check)
        print(f"{e.name}: восстановление {newest.name} ok? {'нет' if bad else 'да'} (копия/боевая: {line})", flush=True)
        if bad:
            rep.alert(e.name, f"Проверка восстановления «{e.name}»: копия меньше боевой", "; ".join(bad))
    except (OSError, RuntimeError) as ex:
        rep.alert(e.name, f"Проверка восстановления «{e.name}» не прошла", f"{type(ex).__name__}: {ex}")
    finally:
        for p in (enc, db):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def run_check(cfg: dict, entries: list[Entry], box: Box, now: datetime, rep: Report, dry: bool) -> int:
    if not dry:
        clean_work(cfg)
    listing = box.list()
    if listing is None:
        rep.alert("all", "Проверка копий личных баз не прошла", "Storage Box не ответил")
        return 1
    start = rep.n
    naive_now = now.replace(tzinfo=None)
    for e in entries:
        copies = parse_copies(e, listing)
        if not copies:
            rep.alert(e.name, f"Нет ни одной копии «{e.name}» на Storage Box", "ночная копия не идёт?")
            continue
        age = (naive_now - copies[0].stamp).total_seconds() / 86400
        if age > cfg["STALE_DAYS"]:
            rep.alert(e.name, f"Последняя копия «{e.name}» старая", f"{copies[0].stamp:%d.%m %H:%M}, ночная копия не идёт?")
        if e.kind == "sqlite" and e.check:
            restore_test(e, copies[0], cfg, box, rep, dry)
    return 0 if rep.n == start else 1


# ---------- запуск ----------
def now_berlin() -> datetime:
    env = os.environ.get("PB_NOW")
    if env:
        return datetime.fromisoformat(env)
    return datetime.now(BERLIN).replace(tzinfo=None) if BERLIN else datetime.now()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ночная копия личных баз на Storage Box")
    ap.add_argument("--conf", default="/etc/personal-backup.conf")
    ap.add_argument("--check", action="store_true", help="проверка восстановления вместо копии")
    ap.add_argument("--dry", action="store_true", help="ничего не писать, только показать")
    ap.add_argument("--only", default="", help="имена через запятую")
    a = ap.parse_args(argv)
    try:
        cfg, entries = parse_conf(a.conf)
        if a.only:
            want = set(a.only.split(","))
            unknown = want - {e.name for e in entries}
            if unknown:
                raise ConfError(f"нет таких строк: {', '.join(sorted(unknown))}")
            entries = [e for e in entries if e.name in want]
        box = Box(cfg)
    except (ConfError, OSError) as ex:
        print(f"настройки: {ex}", file=sys.stderr)
        return 2
    with open(cfg["LOCK"], "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("уже идёт другой запуск", flush=True)
            return 0
        rep = Report(cfg, a.dry)
        now = now_berlin()
        try:
            if a.check:
                return run_check(cfg, entries, box, now, rep, a.dry)
            return run_backup(cfg, entries, box, now, rep, a.dry)
        finally:
            rep.flush()


if __name__ == "__main__":
    raise SystemExit(main())
