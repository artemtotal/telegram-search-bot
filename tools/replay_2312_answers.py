"""Replay of the auto-answer rules (user_handlers/kb_auto.py) over the owner's past drafts (23.12.2026).

Input: a small read-only extract (proactive rows, question dates, replies and the askers' later messages),
made from copies of kb.db/bot.db. The model is NOT called: the stored draft text stands in for the answer
(in auto mode the prompt asks for a shorter answer; the post-model rules are the same).

For every draft: what would mode=auto do now — answer (after delay_min, night -> morning) or stay silent and why.
Run in a throwaway container: python tools/replay_2312_answers.py /data/pb_extract.db > replay_answers.txt
Prints only numbers and reason codes, no texts of people.
"""
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from user_handlers import kb_auto, kb_search  # noqa: E402

DELAY = kb_auto.DEFAULTS["delay_min"]


def ts(value):
    return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def main(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    drafts = [dict(r) for r in con.execute("SELECT * FROM proactive ORDER BY created_at, id")]
    qdate = {r["msg_id"]: ts(r["date"]) for r in con.execute("SELECT * FROM q")}
    msgs = [dict(r) for r in con.execute("SELECT * FROM m")]
    seen = set()
    accepted = []          # (created, user, question) of answers the replay would post: for the limits
    results = []
    for d in drafts:
        created = ts(d["created_at"])
        text = d["question"] or ""
        reason = None
        level = ""
        if d["msg_id"] in seen:
            reason = "duplicate"
        seen.add(d["msg_id"])
        asked = qdate.get(d["msg_id"])
        if reason is None and asked is not None and created - asked > timedelta(minutes=kb_auto.DEFAULTS["max_age_min"]):
            reason = "old"
        pre = kb_auto.pre_reason(text)
        if reason is None and pre != "rules" and not kb_search.looks_like_question(text):
            reason = "not_question"
        if reason is None and pre and pre != "rules":
            reason = pre
        if reason is None:
            level = "A" if pre == "rules" else kb_auto.topic_level(text)
            if level == "C":
                reason = "topic_unsure"
        if reason is None:
            # limits over what the replay itself would have posted before
            day = [a for a in accepted if created - a[0] < timedelta(days=1)]
            if any(a[1] == d["user_id"] and created - a[0] < timedelta(hours=kb_auto.DEFAULTS["user_hours"]) for a in day):
                reason = "limit_user"
            elif any(a[1] == d["user_id"] and created - a[0] < timedelta(days=kb_auto.DEFAULTS["same_days"])
                     and kb_auto.similar(a[2], text) for a in accepted):
                reason = "repeat_user"
            elif any(created - a[0] < timedelta(minutes=kb_auto.DEFAULTS["chat_gap_min"]) for a in day):
                reason = "limit_chat"
            elif sum(1 for a in day if created - a[0] < timedelta(hours=1)) >= kb_auto.DEFAULTS["per_hour"]:
                reason = "limit_hour"
            elif len(day) >= kb_auto.DEFAULTS["per_day"]:
                reason = "limit_day"
        if reason is None and pre != "rules":
            reason = kb_auto.post_reason(d["answer"] or "", d["msg_id"], kb_auto.DEFAULTS["min_points"],
                                         kb_auto.DEFAULTS["fresh_year"])
        short = False
        due = None
        if reason is None:
            due = kb_auto.due_time(created, DELAY, kb_auto.DEFAULTS["night_from"], kb_auto.DEFAULTS["night_to"],
                                   kb_auto.DEFAULTS["morning"])
            replies = [x for x in msgs if x["reply_to"] == d["msg_id"] and x["from_id"] != d["user_id"]
                       and ts(x["date"]) <= due]
            own = [x for x in msgs if x["from_id"] == d["user_id"] and x["id"] > d["msg_id"] and ts(x["date"]) <= due]
            if any(kb_auto._CONTACT_RE.search(x["text"] or "") for x in replies):
                reason = "people_answered"
            elif any(kb_auto._DONE_RE.search(x["text"] or "") for x in own):
                reason = "asker_done"
            else:
                short = bool(replies)
        if reason is None:
            accepted.append((created, d["user_id"], text))
        results.append({"id": d["id"], "status": d["status"], "reason": reason or "ANSWER", "level": level,
                        "short": short, "night": bool(due and due - created > timedelta(minutes=DELAY + 1))})

    # the owner's decisions; 3 approvals were edits of old messages (approved by mistake, see 1-answers.md)
    by_status = Counter(r["status"] for r in results)
    print("drafts:", len(results), dict(by_status))
    for status in ("rejected", "sent", "skipped", "preview"):
        group = [r for r in results if r["status"] == status]
        silent = [r for r in group if r["reason"] != "ANSWER"]
        print(f"\n[{status}] {len(group)}: silent {len(silent)}, would answer {len(group) - len(silent)}")
        print("  reasons:", dict(Counter(r["reason"] for r in group)))
        print("  ids:", " ".join(f"{r['id']}:{r['reason']}" for r in group))
    answered = [r for r in results if r["reason"] == "ANSWER"]
    print("\nwould answer:", len(answered), "short:", sum(1 for r in answered if r["short"]),
          "moved to morning:", sum(1 for r in answered if r["night"]),
          "levels:", dict(Counter(r["level"] for r in answered)))


if __name__ == "__main__":
    main(sys.argv[1])
