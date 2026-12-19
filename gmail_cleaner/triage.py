"""Inbox triage: go through the inbox one sender at a time, biggest first, and decide with one key:
Keep (k), Archive (a), Unsubscribe (u), Move to a folder (m) or Trash (t).

Each decision is remembered (the triage_decisions table), so a sender isn't asked about again until the
decisions are reset. Protected senders and your own address are never in the queue. Nothing here changes the
mailbox: the options carry the action, and the caller previews and applies it through the usual plan (where
starred and important mail stay protected).
"""

from __future__ import annotations

import time

from . import actions, analyze, organize
from .store import Store

DECISIONS = ("keep", "archive", "unsubscribe", "move", "trash", "skip")
SCHEMA = "CREATE TABLE IF NOT EXISTS triage_decisions (sender TEXT PRIMARY KEY, decision TEXT NOT NULL, at REAL)"


class TriageError(ValueError):
    pass


def _ensure(store: Store) -> None:
    with store.db() as c:
        c.execute(SCHEMA)


def decisions(store: Store) -> dict[str, dict]:
    """sender -> {decision, at}"""
    _ensure(store)
    with store.db() as c:
        return {r["sender"]: {"decision": r["decision"], "at": r["at"]} for r in c.execute("SELECT * FROM triage_decisions")}


def decide(store: Store, sender: str, decision: str) -> dict:
    """Remember what was decided for a sender (it leaves the queue). The action itself is applied by the caller."""
    sender = (sender or "").strip().lower()
    if not sender:
        raise TriageError("which sender?")
    if decision not in DECISIONS:
        raise TriageError(f"the decision is one of: {', '.join(DECISIONS)}")
    _ensure(store)
    with store.db() as c:
        c.execute("INSERT OR REPLACE INTO triage_decisions VALUES (?,?,?)", (sender, decision, time.time()))
    return {"sender": sender, "decision": decision}


def reset(store: Store) -> int:
    """Forget every decision: all inbox senders come back to the queue. Returns how many were forgotten."""
    _ensure(store)
    with store.db() as c:
        return c.execute("DELETE FROM triage_decisions").rowcount


def _inbox_details(store: Store, sender: str) -> tuple[int, int, list[str]]:
    """(unread in the inbox, newest inbox date, up to 3 recent distinct inbox subjects)"""
    with store.db() as c:
        rows = c.execute(
            "SELECT subject, date, labels FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %' ORDER BY date DESC LIMIT 200",
            (sender,),
        ).fetchall()
    subjects: list[str] = []
    for r in rows:
        s = (r["subject"] or "").strip()
        if s and s not in subjects:
            subjects.append(s[:150])
        if len(subjects) == 3:
            break
    unread = sum(" UNREAD " in r["labels"] for r in rows)
    return unread, (rows[0]["date"] if rows else 0), subjects


def _local_suggestion(r: dict, rec: dict | None) -> dict:
    """{title, why, action or rule} from the sender's numbers and the folder recommendation (no suggest.py)."""
    s, name = r["from_addr"], r.get("name") or r["from_addr"]
    target = {"senders": [s]}
    if r["suggestion"] == "unsubscribe" and r["has_unsubscribe"]:
        return {"title": f"Unsubscribe from {name}", "why": r["why"], "action": {"kind": "unsubscribe", "target": target}}
    if r["suggestion"] == "trash":
        return {"title": f"Trash mail from {name}", "why": r["why"] + " (recoverable for 30 days)", "action": {"kind": "trash", "target": target}}
    if rec:
        rule = {"match": "sender", "pattern": s, "folder": rec["folder"], "skip_inbox": True, "mark_read": False}
        return {"title": f"Move to {rec['folder']}", "why": rec["reason"], "rule": rule}
    if r["suggestion"] == "archive":
        return {"title": f"Archive mail from {name}", "why": r["why"], "action": {"kind": "archive", "target": target}}
    return {"title": "Keep in the inbox", "why": r["why"] or "nothing suggests otherwise", "action": None}


def _suggestion(store: Store, me: str, r: dict, rec: dict | None, labels: dict[str, str]) -> dict:
    try:
        from . import suggest
    except ImportError:  # pragma: no cover - suggest.py ships with the app
        suggest = None
    if suggest is not None and hasattr(suggest, "sender_suggestion"):
        s = suggest.sender_suggestion(store, me, r["from_addr"], labels)
        if s:
            return s
    return _local_suggestion(r, rec)


GROUP_FOR = {
    "notifications": "Notifications",
    "marketing": "Shopping",
    "promotions": "Shopping",
    "newsletter": "Newsletters",
    "newsletters": "Newsletters",
    "receipts": "Receipts",
    "finance": "Finance",
    "social": "Social",
    "work": "Work",
}


def new_folder_name(r: dict, labels: dict[str, str] | None) -> str:
    """A sensible new folder for a sender, from its AI or local category and its brand ("Notifications/GitHub",
    "Shopping/Myntra"), that doesn't exist yet (else a numbered variant)."""
    brand = organize._brand(r.get("domain") or r["from_addr"].rsplit("@", 1)[-1]) or "Mail"
    ai = r.get("ai") or {}
    group = GROUP_FOR.get(ai.get("category") or "") or GROUP_FOR.get(r.get("category") or "")
    if not group and r.get("promotions"):
        group = "Shopping"
    base = f"{group}/{brand}" if group else brand
    try:
        base = organize.valid_folder(base)
    except organize.OrganizeError:
        base = organize.valid_folder(f"Senders/{brand}")
    taken = {n.lower() for n in (labels or {}).values()}
    name, i = base, 2
    while name.lower() in taken:
        name, i = f"{base} {i}", i + 1
    return name


def _options(r: dict, folder: str | None, new_name: str | None = None) -> list[dict]:
    s = r["from_addr"]
    target = {"senders": [s]}
    opts = [
        {"key": "k", "label": "Keep", "decision": "keep", "action": None},
        {"key": "a", "label": "Archive", "decision": "archive", "action": {"kind": "archive", "target": target}},
    ]
    if r["has_unsubscribe"]:
        opts.append(
            {
                "key": "u",
                "label": "Unsubscribe",
                "decision": "unsubscribe",
                "action": {"kind": "unsubscribe", "target": target},
                "unsub_url": r.get("unsub_url"),
                "unsub_mailto": r.get("unsub_mailto"),
                "one_click": bool(r.get("one_click")),
            }
        )
    opts.append(
        {
            "key": "m",
            "label": f"Move to {folder}" if folder else "Move to a folder…",
            "decision": "move",
            "folder": folder,
            "action": {"kind": "move", "target": target, "label": folder, "source": "inbox"},
        }
    )
    if new_name:
        opts.append(
            {
                "key": "n",
                "label": "New folder…",
                "decision": "move",
                "new_folder": True,
                "suggested_name": new_name,
                "action": {"kind": "move", "target": target, "source": "inbox"},
            }
        )
    opts.append({"key": "t", "label": "Trash", "decision": "trash", "action": {"kind": "trash", "target": target}})
    return opts


def queue(store: Store, me: str, labels: dict[str, str] | None, limit: int = 20) -> list[dict]:
    """The next senders to triage: those with mail in the inbox, the most inbox mail first, skipping senders
    already decided, protected senders and your own address."""
    labels = labels or {}
    me = (me or "").lower()
    done = decisions(store)
    rows = [
        r
        for r in analyze.senders(store, me, min_count=1, limit=100_000)
        if r["inbox"] and not r["protected"] and r["from_addr"] != me and r["from_addr"] not in done
    ]
    rows.sort(key=lambda r: (-r["inbox"], -(r["newest"] or 0), r["from_addr"]))
    rows = rows[: max(0, int(limit))]
    if not rows:
        return []
    history, per_domain = organize._filing_history(store, me)
    rules = store.rules()
    out = []
    for r in rows:
        rec = organize._recommend(r, history, per_domain, rules, labels)
        folder = rec["folder"] if rec else organize.suggest_folder(r)[0]
        unread, newest, subjects = _inbox_details(store, r["from_addr"])
        ai = r.get("ai")
        out.append(
            {
                "sender": r["from_addr"],
                "name": r.get("name") or "",
                "domain": r.get("domain") or "",
                "count_in_inbox": r["inbox"],
                "count": r["n"],
                "unread": unread,
                "newest": newest or r["newest"],
                "subjects": subjects,
                "category": r["category"],
                "ai": {"category": ai["category"], "summary": ai["summary"]} if ai else None,
                "suggestion": _suggestion(store, me, r, rec, labels),
                "options": _options(r, folder, new_folder_name(r, labels)),
            }
        )
    return out


def remaining(store: Store, me: str) -> int:
    """How many senders are still waiting to be triaged."""
    me = (me or "").lower()
    done = decisions(store)
    return sum(1 for r in analyze.senders(store, me, min_count=1, limit=100_000) if r["inbox"] and not r["protected"] and r["from_addr"] not in done)


def move_to_new_folder(g, store: Store, sender: str, name: str, also_rule: bool = False) -> dict:
    """Create folder `name` (nested names make their parents), move the sender's inbox mail into it through the
    usual plan (starred and important mail stay put), optionally file their future mail there too, and record
    the decision "move". Returns {plan_summary, action_id, folder, rule}."""
    sender = (sender or "").strip().lower()
    if not sender:
        raise TriageError("which sender?")
    try:
        folder = organize.valid_folder(name)
    except organize.OrganizeError as e:
        raise TriageError(str(e)) from e
    organize.create_folder(g, folder)
    p = actions.plan(store, "move", [sender], label=folder, source=actions.INBOX)
    applied = actions.apply(g, store, p) if p.ids else {"action_id": None, "changed": 0}
    rule = None
    if also_rule:
        rule = organize.add_rule(g, store, "sender", sender, folder, apply_now=False)
    decide(store, sender, "move")
    return {"plan_summary": p.as_dict(), "action_id": applied["action_id"], "changed": applied["changed"], "folder": folder, "rule": rule}
