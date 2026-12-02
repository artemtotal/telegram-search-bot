#!/usr/bin/env python3
"""Сторож «Потсдамбот не отвечает людям» (02.12.2026, просьба Артёма).

Живёт на ХОСТЕ VPS вне контейнера бота (systemd potsdambot-guard.timer, раз в 5 минут), без сети кроме одного
сообщения при тревоге, без браузера, питон stdlib. Состояние: /var/lib/potsdambot-guard/state.json.

Что значит «не отвечает» (любое из условий, пороги в CFG):
  а) контейнер tgbot не работает (>=10 мин, самолечение раньше: через 5 мин один `docker compose up -d`, не чаще раза
     в час) или перезапускается по кругу (>=3 старта за 30 мин); Docker не отвечает;
  а2) бот жив, но не пишет отметку жизни config/health_beat.json дольше 3 мин (зависание), счёт тревоги от 10 мин;
  б) нет успешного getUpdates дольше 10 мин (Telegram не доставляет обновления; бот на polling);
  в) вопросы к базе знаний, на которые бот обязан ответить (отметку ставит обработчик): >=2 человека ждут дольше
     10 мин, либо один ждёт дольше 30 мин и после него бот никому не отвечал, либо обработчик упал 3 раза подряд;
     служебные и необязательные входящие не считаются; нет входящих = нет тревоги;
  г) модель недоступна: бот отвечает заглушкой «спробуйте за годину» непрерывно >=30 мин (>=3 раза) — отдельной строкой.

Сообщение Артёму: @Inspektor_gadget_agent (личное), одно при сбое, повтор не чаще раза в 2 часа, одно «снова
отвечает, простой N мин». С 23:00 до 07:00 по Берлину не шлёт: если сбой ещё идёт, шлёт в 07:00. Событие в любом
случае пишется в копилку config/admin_alerts.jsonl, откуда попадает в вечернюю сводку 21:00.

Запуск: potsdambot_guard.py            рабочий проход
        potsdambot_guard.py --dry      ничего не пишет и не шлёт, печатает что видит и «всё в порядке»
Выключить: systemctl disable --now potsdambot-guard.timer
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CFG = {
    "container": "tgbot",
    "compose_dir": "/opt/bots/potsdambot",
    "beat_path": "/var/lib/docker/volumes/tgbot_tgbot_data/_data/health_beat.json",
    "alerts_path": "/var/lib/docker/volumes/tgbot_tgbot_data/_data/admin_alerts.jsonl",
    "state_path": "/var/lib/potsdambot-guard/state.json",
    "env_path": "/opt/bots/inspector/.env",          # токен @Inspektor_gadget_agent и ADMIN_USER_ID (значения не печатаем)
    "start_grace": 300,        # после старта контейнера отметки не проверяем
    "beat_stale": 180,         # отметка жизни старше этого = процесс завис
    "beat_stale_alert": 600,
    "down_heal_after": 300,    # контейнер лежит столько — один compose up
    "down_alert_after": 600,
    "heal_cooldown": 3600,
    "loop_window": 1800,
    "loop_starts": 3,
    "poll_gap": 600,
    "unanswered_each": 600,    # 02.12: обязательный ответ, ждут дольше 10 мин
    "unanswered_two": 2,
    "unanswered_single": 1800,
    "err_streak": 3,
    "err_keep": 3600,
    "ai_streak": 1800,
    "ai_min_n": 3,
    "ai_keep": 10800,
    "repeat_every": 7200,
    "clear_after": 600,        # тихо столько, чтобы считать сбой закончившимся
    "quiet_from": 23,
    "quiet_to": 7,
}


# ---------- вспомогательное ----------

def berlin_hour(ts: float) -> int:
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(ZoneInfo("Europe/Berlin")).hour


def berlin_hm(ts: float) -> str:
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(ZoneInfo("Europe/Berlin")).strftime("%H:%M")


def minutes(seconds: float) -> int:
    return max(0, int(seconds // 60))


def dur(seconds: float) -> str:
    m = minutes(seconds)
    return f"{m // 60} ч {m % 60:02d} мин" if m >= 60 else f"{m} мин"


def is_quiet(ts: float, hour_fn=berlin_hour) -> bool:
    h = hour_fn(ts)
    return h >= CFG["quiet_from"] or h < CFG["quiet_to"]


# ---------- сбор данных (единственное место, где трогаем систему) ----------

def parse_docker_time(value: str) -> float:
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", value or "")
    if not m:
        return 0.0
    return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def gather_container() -> dict:
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f",
             "{{.State.Status}}|{{.State.Running}}|{{.State.Restarting}}|{{.State.StartedAt}}|{{.RestartCount}}",
             CFG["container"]],
            capture_output=True, text=True, timeout=25)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"docker не ответил: {type(exc).__name__}"}
    if out.returncode != 0:
        err = (out.stderr or "").lower()
        if "no such" in err:
            return {"status": "missing", "running": False, "restarting": False, "started_at": 0.0, "restart_count": 0}
        return {"error": "docker не отвечает"}
    status, running, restarting, started, rc = (out.stdout.strip().split("|") + [""] * 5)[:5]
    return {"status": status, "running": running == "true", "restarting": restarting == "true",
            "started_at": parse_docker_time(started), "restart_count": int(rc or 0)}


def gather_beat() -> dict | None:
    try:
        with open(CFG["beat_path"], encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return None


def gather(now: float) -> dict:
    return {"container": gather_container(), "beat": gather_beat()}


# ---------- логика (чистая, без ввода-вывода) ----------

def new_state() -> dict:
    return {"conds": {}, "clear_since": None, "incident": None, "history": [],
            "last_compose_up": 0.0, "version": 1}


def starts_in_window(history: list, now: float) -> int:
    n = 0
    prev = None
    for ts, started, rc in history:
        if prev is not None and started != prev[1]:
            delta = rc - prev[2]
            n += delta if delta > 0 and started >= prev[1] else 1
        prev = (ts, started, rc)
    return n


def evaluate_conditions(snap: dict, st: dict, now: float) -> dict:
    """Возвращает {ключ: {onset, ready, text}} активных условий. Обновляет st['history']."""
    conds: dict = {}
    c = snap["container"]
    beat = snap.get("beat")

    if c.get("error"):
        since = st["conds"].get("container_down", {}).get("onset", now)
        conds["container_down"] = {"onset": since, "ready": now - since >= CFG["down_alert_after"], "text": c["error"]}
        return conds

    # история стартов для «по кругу»
    hist = st["history"]
    row = [now, c["started_at"], c["restart_count"]]
    if not hist or hist[-1][1] != row[1] or hist[-1][2] != row[2]:
        hist.append(row)
    else:
        hist[-1][0] = now
    st["history"] = [h for h in hist if now - h[0] <= CFG["loop_window"] + 600][-20:]
    n_starts = starts_in_window([h for h in st["history"] if now - h[0] <= CFG["loop_window"] + 300], now)

    if c["restarting"] or (c["running"] and n_starts >= CFG["loop_starts"]):
        onset = st["conds"].get("restart_loop", {}).get("onset", now)
        text = (f"контейнер перезапускается по кругу ({max(n_starts, 1)} стартов за {CFG['loop_window'] // 60} мин)")
        conds["restart_loop"] = {"onset": onset, "ready": True, "text": text}

    if not c["running"] and not c["restarting"]:
        onset = st["conds"].get("container_down", {}).get("onset", now)
        what = "контейнер tgbot не найден" if c.get("status") == "missing" else f"контейнер tgbot остановлен ({c.get('status')})"
        conds["container_down"] = {"onset": onset, "ready": now - onset >= CFG["down_alert_after"], "text": what}
        return conds

    if now - c["started_at"] < CFG["start_grace"]:
        return conds   # только что стартовал: отметки ещё не пишутся

    beat_fresh = bool(beat) and now - float(beat.get("now", 0)) <= CFG["beat_stale"] \
        and float(beat.get("started", 0)) >= c["started_at"] - 120
    if not beat_fresh:
        last = float(beat.get("now", 0)) if beat else 0.0
        onset = max(last, c["started_at"] + CFG["start_grace"]) if last < c["started_at"] else last
        onset = st["conds"].get("beat_stale", {}).get("onset", onset)
        conds["beat_stale"] = {"onset": onset, "ready": now - onset >= CFG["beat_stale_alert"],
                               "text": "бот работает, но не подаёт признаков жизни (завис)"}
        return conds

    poll = float(beat.get("last_poll_ok", 0)) or c["started_at"]
    if now - poll > CFG["poll_gap"]:
        conds["no_poll"] = {"onset": poll, "ready": True,
                            "text": f"бот не получает обновления от Telegram ({minutes(now - poll)} мин без опроса)"}

    # в) только вопросы, на которые обработчик ОБЯЗАН ответить (отметку ставит сам бот, см. health_beat)
    pend = sorted(float(v) for v in (beat.get("pending") or {}).values())
    people = {}
    for key, v in (beat.get("pending") or {}).items():
        people.setdefault(str(key).split(":")[0], float(v))
    ages = [now - t for t in people.values()]
    late = [a for a in ages if a >= CFG["unanswered_each"]]
    last_answer = float(beat.get("last_answer", 0))
    err_n, err_last = int(beat.get("err_n", 0)), float(beat.get("err_last", 0))
    if len(late) >= CFG["unanswered_two"]:
        conds["unanswered"] = {"onset": pend[0], "ready": True,
                               "text": f"вопросы людей зависли: {len(late)} чел. ждут ответа, самому давнему {minutes(max(ages))} мин"}
    elif pend and max(ages) >= CFG["unanswered_single"] and last_answer < pend[0]:
        conds["unanswered"] = {"onset": pend[0], "ready": True,
                               "text": f"вопрос завис {minutes(max(ages))} мин, других ответов за это время не было"}
    if err_n >= CFG["err_streak"] and now - err_last <= CFG["err_keep"]:
        conds["handler_errors"] = {"onset": err_last, "ready": True,
                                   "text": f"обработчик вопросов упал {err_n} раз подряд"}

    ai = beat.get("ai") or {}
    since, last, n = float(ai.get("busy_since", 0)), float(ai.get("busy_last", 0)), int(ai.get("busy_n", 0))
    if since and n >= CFG["ai_min_n"] and now - since >= CFG["ai_streak"] and now - last <= CFG["ai_keep"]:
        conds["ai_down"] = {"onset": since, "ready": True,
                            "text": f"модель недоступна: бот отвечает заглушкой «спробуйте за годину» ({n} раз за {minutes(last - since)} мин)"}
    return conds


PRIORITY = ["container_down", "restart_loop", "beat_stale", "no_poll", "unanswered", "handler_errors"]


def headline(conds: dict) -> str:
    for k in PRIORITY:
        if k in conds and conds[k]["ready"]:
            return conds[k]["text"]
    for k in PRIORITY:
        if k in conds:
            return conds[k]["text"]
    return conds["ai_down"]["text"] if "ai_down" in conds else "причина не определена"


def compose_message(kind: str, inc: dict, conds: dict, now: float, hm_fn=berlin_hm) -> str:
    start = hm_fn(inc["start"])
    main = {k: v for k, v in conds.items() if k != "ai_down"}
    if kind == "recover":
        return f"Потсдамбот снова отвечает. Простой {minutes(inc['closed'] - inc['start'])} мин (с {start})."
    if main:
        text = (f"Потсдамбот не отвечает с {start}: {headline(main)}." if kind == "start" else
                f"Потсдамбот всё ещё не отвечает с {start} ({dur(now - inc['start'])}): {headline(main)}.")
        if "ai_down" in conds:
            text += f"\nМодель недоступна: {conds['ai_down']['text'].split(': ', 1)[-1]}."
    else:
        text = (f"Потсдамбот не отвечает по существу с {start}: {conds['ai_down']['text']}." if kind == "start" else
                f"Потсдамбот всё ещё не отвечает по существу с {start} ({dur(now - inc['start'])}): {conds['ai_down']['text']}.")
    for a in inc.get("actions", []):
        text += f"\n{a}"
    return text


def step(snap: dict, st: dict, now: float, hour_fn=berlin_hour, hm_fn=berlin_hm) -> list:
    """Один проход. Меняет st, возвращает действия: compose_up / send(kind, text) / digest(title, detail)."""
    acts: list = []
    conds = evaluate_conditions(snap, st, now)
    quiet = is_quiet(now, hour_fn)
    st["conds"] = {k: {"onset": v["onset"]} for k, v in conds.items()}
    inc = st.get("incident")

    # самолечение: контейнер лежит >= 5 мин, не чаще раза в час
    cd = st["conds"].get("container_down")
    if cd and not snap["container"].get("error") and now - cd["onset"] >= CFG["down_heal_after"] \
            and now - st.get("last_compose_up", 0) >= CFG["heal_cooldown"]:
        acts.append({"type": "compose_up"})

    if conds:
        st["clear_since"] = None
        if not inc:
            inc = st["incident"] = {"start": min(v["onset"] for v in conds.values()), "ready": False,
                                    "alerted": False, "last_alert": 0.0, "actions": [], "reasons": []}
        inc.pop("closed", None)
        inc["start"] = min(inc["start"], min(v["onset"] for v in conds.values()))
        if any(v["ready"] for v in conds.values()):
            inc["ready"] = True
        for k, v in conds.items():
            if v["text"] not in inc["reasons"] and v["ready"]:
                inc["reasons"].append(v["text"])
        if inc["ready"] and not quiet:
            if not inc["alerted"]:
                acts.append({"type": "send", "kind": "start", "text": compose_message("start", inc, conds, now, hm_fn)})
            elif now - inc["last_alert"] >= CFG["repeat_every"]:
                acts.append({"type": "send", "kind": "repeat", "text": compose_message("repeat", inc, conds, now, hm_fn)})
        return acts

    # условий нет
    if not inc:
        return acts
    if not inc.get("closed"):
        st["clear_since"] = st.get("clear_since") or now
        if now - st["clear_since"] < CFG["clear_after"]:
            return acts
        inc["closed"] = st["clear_since"]
        if inc["ready"] or inc["actions"]:
            span = minutes(inc["closed"] - inc["start"])
            acts.append({"type": "digest", "title": f"Потсдамбот не отвечал {span} мин (с {hm_fn(inc['start'])})",
                         "detail": "Причина: " + "; ".join(inc["reasons"] + inc["actions"])})
    if not inc["ready"] and not inc["actions"]:
        st["incident"] = None          # мелькнуло и прошло, до порога не дошло
        return acts
    if inc["alerted"] and not inc.get("recovered"):
        if quiet:
            return acts                # «снова отвечает» придёт в 07:00
        acts.append({"type": "send", "kind": "recover", "text": compose_message("recover", inc, {}, now, hm_fn)})
        return acts
    st["incident"] = None
    return acts


def apply_sent(st: dict, kind: str, now: float) -> None:
    inc = st.get("incident")
    if not inc:
        return
    if kind == "recover":
        st["incident"] = None
        return
    inc["alerted"] = True
    inc["last_alert"] = now


# ---------- исполнение действий ----------

def read_env(path: str) -> dict:
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def redact(text: str) -> str:
    return re.sub(r"bot\d+:[\w-]+", "bot***", text or "")


def send_telegram(text: str) -> bool:
    try:
        env = read_env(CFG["env_path"])
        data = urllib.parse.urlencode({"chat_id": env["ADMIN_USER_ID"], "text": text,
                                       "disable_web_page_preview": "true"}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{env['BOT_TOKEN']}/sendMessage", data=data)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp).get("ok") is True
    except Exception as exc:  # noqa: BLE001
        print("send failed:", redact(f"{type(exc).__name__}: {exc}"))
        return False


def compose_up() -> tuple[bool, str]:
    try:
        r = subprocess.run(["docker", "compose", "up", "-d", "--no-build", CFG["container"]],
                           cwd=CFG["compose_dir"], capture_output=True, text=True, timeout=240)
        return r.returncode == 0, redact((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip() else "")
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}"


def queue_digest(title: str, detail: str, now: float) -> None:
    try:
        event = {"ts": now, "source": "guard:down", "kind": "error", "title": title, "detail": detail[:200]}
        with open(CFG["alerts_path"], "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        print("digest append failed:", type(exc).__name__)


def load_state() -> dict:
    try:
        with open(CFG["state_path"], encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) and "conds" in st else new_state()
    except Exception:  # noqa: BLE001
        return new_state()


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(CFG["state_path"]), exist_ok=True)
    tmp = CFG["state_path"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False)
    os.replace(tmp, CFG["state_path"])


def describe(snap: dict, now: float) -> list:
    c, beat = snap["container"], snap.get("beat")
    lines = []
    if c.get("error"):
        lines.append(f"контейнер: {c['error']}")
    else:
        up = f", работает {dur(now - c['started_at'])}" if c["running"] else ""
        lines.append(f"контейнер {CFG['container']}: {c['status']}{up}, рестартов Docker {c['restart_count']}")
    if not beat:
        lines.append("отметка жизни: файла нет")
        return lines

    def age(v):
        return f"{minutes(now - float(v))} мин назад" if v else "ещё не было"
    lines.append(f"отметка жизни обновлена: {int(now - float(beat.get('now', 0)))} с назад")
    lines.append(f"последний опрос Telegram: {int(now - float(beat['last_poll_ok']))} с назад" if beat.get("last_poll_ok") else "последний опрос Telegram: ещё не было")
    lines.append(f"последнее входящее: {age(beat.get('last_in'))}")
    lines.append(f"последнее исходящее: {age(beat.get('last_out'))}")
    pend = beat.get("pending") or {}
    lines.append(f"вопросов в обработке: {len(pend)}" + (f", самому давнему {minutes(now - min(float(v) for v in pend.values()))} мин" if pend else ""))
    ai = beat.get("ai") or {}
    lines.append("модель: заглушек подряд " + (f"{ai.get('busy_n')} с {berlin_hm(ai['busy_since'])}" if ai.get("busy_since") else "нет"))
    return lines


def main(argv: list) -> int:
    dry = "--dry" in argv
    now = time.time()
    if os.path.exists(CFG["state_path"] + ".off"):
        print("сторож выключен файлом .off")
        return 0
    snap = gather(now)
    st = load_state()
    work = copy.deepcopy(st) if dry else st
    acts = step(snap, work, now)
    if dry:
        for line in describe(snap, now):
            print(line)
        active = work["conds"]
        if not active and not acts:
            print("всё в порядке")
        else:
            print("видит сбой:", ", ".join(active) or "-")
            for a in acts:
                print("сделал бы:", a["type"], a.get("kind", ""), (a.get("text") or a.get("title") or "").replace("\n", " | "))
        return 0

    for a in acts:
        if a["type"] == "compose_up":
            ok, info = compose_up()
            st["last_compose_up"] = now
            if st.get("incident") is not None:
                st["incident"]["actions"].append("Сторож запустил docker compose up -d: " + ("контейнер запущен." if ok else f"не удалось ({info})."))
            print("compose up:", ok, info)
    for a in acts:
        if a["type"] == "send":
            # текст собран до самолечения в этом же проходе: дописываем строки о нём, если их там ещё нет
            tail = "\n".join(st["incident"]["actions"]) if st.get("incident") and a["kind"] != "recover" else ""
            text = a["text"] if (not tail or tail in a["text"]) else a["text"] + "\n" + tail
            if send_telegram(text):
                apply_sent(st, a["kind"], now)
                print("sent:", a["kind"])
        elif a["type"] == "digest":
            queue_digest(a["title"], a["detail"], now)
            print("digest:", a["title"])
    save_state(st)
    print("ok", ",".join(st["conds"]) or "-")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
