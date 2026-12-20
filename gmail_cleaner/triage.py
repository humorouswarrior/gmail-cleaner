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

DECISIONS = ("keep", "archive", "unsubscribe", "move", "trash", "skip", "combo")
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


def _held_counts(store: Store, sender: str) -> dict:
    """How many of the sender's emails are starred / important, in the inbox and in all their mail (for the
    "Include starred (N)" and "Include important (N)" toggles)."""
    with store.db() as c:
        r = c.execute(
            "SELECT SUM(labels LIKE '% STARRED %') s, SUM(labels LIKE '% IMPORTANT %') i,"
            " SUM(labels LIKE '% STARRED %' AND labels LIKE '% INBOX %') si, SUM(labels LIKE '% IMPORTANT %' AND labels LIKE '% INBOX %') ii"
            " FROM messages WHERE from_addr=?",
            (sender,),
        ).fetchone()
    return {
        "starred": int(r["s"] or 0),
        "important": int(r["i"] or 0),
        "starred_in_inbox": int(r["si"] or 0),
        "important_in_inbox": int(r["ii"] or 0),
    }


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
                "held": _held_counts(store, r["from_addr"]),
                "combo_actions": list(COMBO_ACTIONS),
            }
        )
    return out


def remaining(store: Store, me: str) -> int:
    """How many senders are still waiting to be triaged."""
    me = (me or "").lower()
    done = decisions(store)
    return sum(1 for r in analyze.senders(store, me, min_count=1, limit=100_000) if r["inbox"] and not r["protected"] and r["from_addr"] not in done)


def move_to_new_folder(g, store: Store, sender: str, name: str, also_rule: bool = False, include=None) -> dict:
    """Create folder `name` (nested names make their parents), move the sender's inbox mail into it through the
    usual plan (starred and important mail stay put unless included), optionally file their future mail there too, and record
    the decision "move". Returns {plan_summary, action_id, folder, rule}."""
    sender = (sender or "").strip().lower()
    if not sender:
        raise TriageError("which sender?")
    try:
        folder = organize.valid_folder(name)
    except organize.OrganizeError as e:
        raise TriageError(str(e)) from e
    organize.create_folder(g, folder)
    p = actions.plan(store, "move", [sender], label=folder, source=actions.INBOX, include=actions.includes(include))
    applied = actions.apply(g, store, p) if p.ids else {"action_id": None, "changed": 0}
    rule = None
    if also_rule:
        rule = organize.add_rule(g, store, "sender", sender, folder, apply_now=False)
    decide(store, sender, "move")
    return {"plan_summary": p.as_dict(), "action_id": applied["action_id"], "changed": applied["changed"], "folder": folder, "rule": rule}


# ---------- several actions at once for one sender (e.g. unsubscribe + trash) ----------

# The actions a combination can hold, in the order they run: unsubscribe first (while the list mail is still
# there to read the link from), then the changes that keep the mail where it is (or file it), then archive / trash.
COMBO_ACTIONS = ("unsubscribe", "read", "unread", "star", "unstar", "important", "unimportant", "label", "unlabel", "move", "archive", "trash")
ORDER = {k: i for i, k in enumerate(COMBO_ACTIONS)}
OPPOSITES = (("read", "unread"), ("star", "unstar"), ("important", "unimportant"))
# trash goes with these only: anything else would be undone by the trash anyway, or contradict it
WITH_TRASH = {"unsubscribe", "read", "trash"}
MAX_STEPS = 8


def normalize_combo(steps) -> list[dict]:
    """Validate a combination: [{"kind", "label"?}, …] (or plain kind strings) -> the steps in running order.
    Raises TriageError for unknown kinds, duplicates, opposites and contradictions (trash + move, …)."""
    if not isinstance(steps, list) or not steps:
        raise TriageError("choose at least one action")
    if len(steps) > MAX_STEPS:
        raise TriageError(f"at most {MAX_STEPS} actions at once")
    out, seen = [], set()
    for st in steps:
        st = {"kind": st} if isinstance(st, str) else dict(st or {})
        kind = str(st.get("kind") or "")
        if kind not in COMBO_ACTIONS:
            raise TriageError(f"unknown action {kind!r} (choose from {', '.join(COMBO_ACTIONS)})")
        label = str(st.get("label") or "").strip() or None
        if kind in ("label", "unlabel", "move") and not label:
            raise TriageError(f"{kind} needs a folder or label name")
        key = (kind, (label or "").lower())
        if key in seen:
            continue
        if kind == "move" and any(s["kind"] == "move" for s in out):
            raise TriageError("move to one folder at a time")
        seen.add(key)
        out.append({"kind": kind, "label": label})
    kinds = {s["kind"] for s in out}
    for a, b in OPPOSITES:
        if a in kinds and b in kinds:
            raise TriageError(f"{a} and {b} cancel each other out: choose one")
    if "trash" in kinds:
        if "move" in kinds:
            raise TriageError("trash or move to a folder: not both")
        extra = kinds - WITH_TRASH
        if extra:
            raise TriageError(f"trash goes with unsubscribe and mark read only (not {', '.join(sorted(extra))})")
    if "archive" in kinds and "move" in kinds:  # a move from the inbox already takes the mail out of it
        out = [s for s in out if s["kind"] != "archive"]
    out.sort(key=lambda s: ORDER[s["kind"]])
    return out


def _step_plan(g, store: Store, sender: str, st: dict, include: set[str], scope: str):
    """The actions.Plan for one step (unsubscribe has none). scope "inbox": the sender's inbox mail; "all": all of it."""
    kind, label = st["kind"], st["label"]
    inbox = scope != "all"
    kw = {"include": set(include or ())}
    if kind == "move":
        kw.update(label=label, source=actions.INBOX if inbox else actions.ALL_MAIL)
        return actions.plan(store, "move", [sender], **kw)
    if kind == "label":
        kw["label"] = label
    if kind == "unlabel":
        if g is None:
            raise TriageError("removing a label needs the mailbox")
        try:
            kw["label_id"] = organize.resolve_folder(g, label)
        except organize.OrganizeError as e:
            raise TriageError(str(e)) from e
        kw["label"] = label
    return actions.plan(store, kind, [sender], inbox_only=inbox, **kw)


def _scope(scope: str) -> str:
    if scope not in ("inbox", "all"):
        raise TriageError("scope is inbox or all")
    return scope


def preview_combo(g, store: Store, sender: str, steps, include=None, scope: str = "inbox") -> dict:
    """What a combination would do, step by step, without changing anything:
    {sender, steps: [{kind, label, count, skipped, description}], unsubscribe: {...} or None, total, left_alone}."""
    sender = (sender or "").strip().lower()
    if not sender:
        raise TriageError("which sender?")
    steps, scope = normalize_combo(steps), _scope(scope)
    inc = actions.includes(include)
    out, left = [], {}
    unsub = None
    for st in steps:
        if st["kind"] == "unsubscribe":
            unsub = _unsub_info(store, sender)
            out.append({"kind": "unsubscribe", "label": None, "count": 0, "skipped": {}, "description": "unsubscribe from their list"})
            continue
        p = _step_plan(g, store, sender, st, inc, scope)
        skipped = {k: v for k, v in p.skipped.items() if v}
        for k, v in skipped.items():
            left[k] = max(left.get(k, 0), v)
        out.append({"kind": st["kind"], "label": st["label"], "count": len(p.ids), "skipped": skipped, "description": p.describe()})
    return {
        "sender": sender,
        "scope": scope,
        "steps": out,
        "unsubscribe": unsub,
        "total": max((s["count"] for s in out), default=0),
        "left_alone": left,
        "held": _held_counts(store, sender),
        "included": sorted(inc),
    }


def _unsub_info(store: Store, sender: str) -> dict | None:
    with store.db() as c:
        r = c.execute(
            "SELECT unsub_url, unsub_mailto, one_click FROM messages WHERE from_addr=? AND (unsub_url IS NOT NULL OR unsub_mailto IS NOT NULL)"
            " ORDER BY date DESC LIMIT 1",
            (sender,),
        ).fetchone()
    if not r:
        return None
    url, mailto = analyze.safe_unsubscribe(r["unsub_url"], r["unsub_mailto"])  # only safe links are shown
    one_click = bool(r["one_click"] and r["unsub_url"])  # the sender says it unsubscribes with one request
    if not (url or mailto or one_click):
        return None
    return {"url": url, "mailto": mailto, "one_click": one_click}


def run_combo(g, store: Store, sender: str, steps, include=None, scope: str = "inbox", unsubscribe=None, progress=None) -> dict:
    """Do a combination for one sender, in order: unsubscribe (one-click when the sender offers it; otherwise the
    link is returned for you to open: no email is ever sent), then the label / move / read / star changes, then
    archive or trash. Each mail change is its own logged, undoable action; undo_combo undoes them all.
    Records the decision "combo". Returns {sender, steps: [...], action_ids, unsubscribe}."""
    sender = (sender or "").strip().lower()
    if not sender:
        raise TriageError("which sender?")
    steps, scope = normalize_combo(steps), _scope(scope)
    inc = actions.includes(include)
    unsubscribe = unsubscribe or (lambda s: actions.unsubscribe(store, s))
    # every step's emails are chosen up front, from the mailbox as it is now (as the preview showed): marking mail
    # important or starring it in one step mustn't make a later move or archive hold that mail back
    plans: dict[int, actions.Plan | Exception] = {}
    for n, st in enumerate(steps):
        if st["kind"] != "unsubscribe":
            try:
                plans[n] = _step_plan(g, store, sender, st, inc, scope)
            except (actions.ActionError, TriageError) as e:
                plans[n] = e
    done, ids, unsub = [], [], None
    for n, st in enumerate(steps, 1):
        if progress:
            progress(n - 1, len(steps), st["kind"])
        if st["kind"] == "unsubscribe":
            try:
                unsub = unsubscribe(sender)
                done.append({"kind": "unsubscribe", "ok": True, "result": unsub})
            except Exception as e:  # a failed unsubscribe doesn't stop the rest: say so
                unsub = {"ok": False, "error": str(e)}
                done.append({"kind": "unsubscribe", "ok": False, "error": str(e)})
            continue
        try:
            p = plans[n - 1]
            if isinstance(p, Exception):
                raise p
            r = actions.apply(g, store, p)
        except (actions.ActionError, TriageError) as e:
            done.append({"kind": st["kind"], "label": st["label"], "ok": False, "error": str(e)})
            break  # later steps assumed this one happened (e.g. move, then archive)
        if r.get("action_id"):
            ids.append(r["action_id"])
        done.append({"kind": st["kind"], "label": st["label"], "ok": True, "changed": r["changed"], "action_id": r.get("action_id")})
    decide(store, sender, "combo")
    return {"sender": sender, "steps": done, "action_ids": ids, "unsubscribe": unsub, "ok": all(s["ok"] for s in done)}


def undo_combo(g, store: Store, action_ids, sender: str | None = None) -> dict:
    """Undo every mail change of a combination, newest first; with sender, the sender comes back to the queue."""
    undone, errors = [], []
    for aid in sorted({int(a) for a in action_ids or []}, reverse=True):
        a = store.action(aid)
        if not a or a["undone_at"]:
            continue
        try:
            actions.undo(g, store, aid)
            undone.append(aid)
        except actions.ActionError as e:
            errors.append({"action_id": aid, "error": str(e)})
    if sender:
        forget(store, sender)
    return {"undone": undone, "errors": errors}


def forget(store: Store, sender: str) -> int:
    """Forget one sender's decision, so they come back to the queue."""
    _ensure(store)
    with store.db() as c:
        return c.execute("DELETE FROM triage_decisions WHERE sender=?", ((sender or "").strip().lower(),)).rowcount
