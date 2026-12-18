"""Organising: folders (Gmail labels), a suggested folder structure, rules that file mail automatically,
and retention (tidy a folder's old mail on a schedule).

In Gmail a "folder" is a label; "Shopping/Amazon" is a sub-folder of "Shopping". Moving mail to a folder
means labelling it and taking it out of the inbox, which is what Gmail's own "Move to" does.
"""

from __future__ import annotations

import re
import time

from . import actions
from .analyze import senders as sender_rows
from .gmail import INBOX, UNREAD, Gmail
from .store import Store

DAY = 86400
SYSTEM_PREFIXES = ("CATEGORY_", "CHAT", "DRAFT", "INBOX", "SENT", "SPAM", "TRASH", "UNREAD", "STARRED", "IMPORTANT")

# folder suggestions from the sender's address, name and subjects (first match wins)
TOPICS = [
    ("Finance", re.compile(r"\b(bank|statement|card|credit|loan|tax|insurance|invest|broker|wallet|payroll)\b", re.I)),
    (
        "Travel",
        re.compile(r"\b(travel\w*|flights?|airlines?|airways|hotels?|trips?|itinerar\w+|boarding|getaways?|fares?)\b", re.I),
    ),
    ("Receipts", re.compile(r"\b(receipt|invoice|order|payment|billing|bill)\b", re.I)),
]
AI_FOLDERS = {
    "newsletter": "Newsletters",
    "marketing": "Shopping",
    "notifications": "Notifications",
    "receipts": "Receipts",
    "social": "Social",
    "work": "Work",
}


class OrganizeError(Exception):
    pass


def resolve_folder(g: Gmail, name_or_id: str) -> str:
    """A folder's label id from its name or id; "inbox" and "all" (all mail) are accepted as move sources."""
    v = (name_or_id or "").strip()
    if v.lower() in ("inbox", ""):
        return INBOX
    if v.lower() in ("all", "all mail", "anywhere"):
        return "ALL"
    for lab in g.labels():
        if lab["id"] == v or lab["name"].lower() == v.lower():
            return lab["id"]
    raise OrganizeError(f"no folder called {v!r}")


def valid_folder(name: str) -> str:
    name = "/".join(p.strip() for p in (name or "").split("/") if p.strip())
    if not name:
        raise OrganizeError("give a folder name")
    if name.upper().startswith(SYSTEM_PREFIXES) or len(name) > 225:
        raise OrganizeError(f"{name!r} can't be used as a folder name")
    return name


# ---------- folders ----------


def folders(g: Gmail, store: Store) -> list[dict]:
    """User labels as a folder tree (sorted by path), with message counts from the local cache."""
    counts = store.label_counts()
    out = []
    for lab in g.labels():
        if lab.get("type") != "user":
            continue
        c = counts.get(lab["id"], {"total": 0, "unread": 0})
        out.append(
            {
                "id": lab["id"],
                "name": lab["name"],
                "depth": lab["name"].count("/"),
                "parent": lab["name"].rsplit("/", 1)[0] if "/" in lab["name"] else None,
                **c,
            }
        )
    return sorted(out, key=lambda f: f["name"].lower())


def create_folder(g: Gmail, name: str) -> str:
    """Create a folder and any missing parents ("A/B/C" makes A and A/B too, so Gmail shows the tree)."""
    parts = valid_folder(name).split("/")
    lid = ""
    for i in range(1, len(parts) + 1):
        lid = g.ensure_label("/".join(parts[:i]))
    return lid


def rename_folder(g: Gmail, store: Store, lid: str, new_name: str) -> dict:
    """Rename a folder and its sub-folders (Gmail stores each full path separately)."""
    new_name = valid_folder(new_name)
    labs = {lab["id"]: lab for lab in g.labels()}
    if lid not in labs or labs[lid].get("type") != "user":
        raise OrganizeError("no such folder")
    old = labs[lid]["name"]
    if any(lab["name"].lower() == new_name.lower() for lab in labs.values()):
        raise OrganizeError(f"a folder called {new_name!r} already exists (merge them instead)")
    renamed = []
    for other in labs.values():  # children first would clash with nothing; parent first keeps the tree readable
        if other["id"] == lid or other["name"].startswith(old + "/"):
            target = new_name + other["name"][len(old) :]
            g.rename_label(other["id"], target)
            renamed.append((other["name"], target))
    with store.db() as c:
        c.execute(
            "UPDATE rules SET folder = ? || substr(folder, ?) WHERE folder = ? OR folder LIKE ?",
            (new_name, len(old) + 1, old, old + "/%"),
        )
    sub = f" ({len(renamed) - 1} sub-folders)" if len(renamed) > 1 else ""
    store.log_action("rename-folder", old, f"renamed {old} to {new_name}{sub}", [], None)
    return {"renamed": renamed}


def merge_folders(g: Gmail, store: Store, src: str, dst: str) -> dict:
    """Move every message from folder `src` into `dst`, then delete `src`."""
    if src == dst:
        raise OrganizeError("pick two different folders")
    labs = {lab["id"]: lab for lab in g.labels()}
    for lid in (src, dst):
        if lid not in labs or labs[lid].get("type") != "user":
            raise OrganizeError("no such folder")
    ids = list(g.list_ids(label=src))
    if ids:
        g.batch_modify(ids, add=[dst], remove=[src])
        store.set_labels(ids, add=[dst], remove=[src])
    g.delete_label(src)
    with store.db() as c:
        c.execute("UPDATE rules SET folder=? WHERE folder=?", (labs[dst]["name"], labs[src]["name"]))
    detail = f"merged {labs[src]['name']} into {labs[dst]['name']} ({len(ids)} messages)"
    store.log_action("merge-folders", labs[src]["name"], detail, ids, None)
    return {"moved": len(ids), "description": detail}


def delete_folder(g: Gmail, store: Store, lid: str, force: bool = False) -> dict:
    """Delete a folder. Its messages are kept (they lose only this label); refuses a non-empty folder unless forced."""
    labs = {lab["id"]: lab for lab in g.labels()}
    if lid not in labs or labs[lid].get("type") != "user":
        raise OrganizeError("no such folder")
    n = store.label_counts().get(lid, {}).get("total", 0)
    if n and not force:
        raise OrganizeError(f"{labs[lid]['name']} holds {n} messages; they'd be kept but lose this folder. Use force to delete it anyway.")
    g.delete_label(lid)
    with store.db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM messages WHERE labels LIKE ?", (f"% {lid} %",))]
    store.set_labels(ids, remove=[lid])
    store.log_action("delete-folder", labs[lid]["name"], f"deleted folder {labs[lid]['name']} ({n} messages kept)", [], None)
    return {"deleted": labs[lid]["name"], "messages_kept": n}


# ---------- a suggested structure ----------


def _brand(domain: str) -> str:
    parts = [p for p in domain.split(".") if p not in ("com", "net", "org", "io", "co", "app", "mail", "email", "e", "info")]
    main = parts[-1] if parts else domain
    return {"github": "GitHub", "linkedin": "LinkedIn", "paypal": "PayPal"}.get(main, main.capitalize())


def suggest_folder(r: dict) -> tuple[str | None, str]:
    """(folder, reason) for one sender row; None = leave it where it is (people, important senders)."""
    if r["protected"] or r["you_wrote_to"]:
        return None, "a person you write to, or a protected sender: stays in the inbox"
    text = " ".join([r["from_addr"], r.get("name") or ""] + r["subjects"])
    ai = r.get("ai")
    if ai and ai["category"] in AI_FOLDERS:
        folder = AI_FOLDERS[ai["category"]]
        return (f"{folder}/{_brand(r['domain'])}" if folder == "Notifications" else folder), f"AI: {ai['summary']}"
    for folder, pattern in TOPICS:
        if pattern.search(text):
            return folder, f"looks like {folder.lower()}"
    if r["social"] and r["social"] >= r["n"] / 2:
        return "Social", "Gmail files it under Social"
    if r["category"] == "newsletter":
        return ("Shopping" if r["promotions"] >= r["n"] / 2 else "Newsletters"), "a mailing list"
    if r["promotions"] and r["promotions"] >= r["n"] / 2:
        return "Shopping", "Gmail files it under Promotions"
    if r["category"] == "notifications":
        return f"Notifications/{_brand(r['domain'])}", "automated notifications"
    return None, ""


def suggest_structure(store: Store, me: str, min_count: int = 3) -> list[dict]:
    """A proposed folder structure: [{folder, senders: [{address, count, reason}], count}], biggest first."""
    by_folder: dict[str, dict] = {}
    for r in sender_rows(store, me, min_count=min_count, limit=2000):
        folder, why = suggest_folder(r)
        if not folder:
            continue
        f = by_folder.setdefault(folder, {"folder": folder, "senders": [], "count": 0})
        f["senders"].append({"address": r["from_addr"], "name": r.get("name") or "", "count": r["n"], "inbox": r["inbox"], "reason": why})
        f["count"] += r["n"]
    return sorted(by_folder.values(), key=lambda f: -f["count"])


# ---------- rules: file existing and future mail ----------


def add_rule(
    g: Gmail,
    store: Store,
    match: str,
    pattern: str,
    folder: str | None,
    *,
    skip_inbox: bool = True,
    mark_read: bool = False,
    retention_days: int | None = None,
    retention_action: str | None = None,
    apply_now: bool = True,
    include_important: bool = False,
) -> dict:
    """Mail matching `pattern` (a sender, a domain or a Gmail search) goes to `folder`: the mail already there
    now (apply_now), and new mail through a Gmail filter."""
    if match not in ("sender", "domain", "query"):
        raise OrganizeError("match is sender, domain or query")
    pattern = pattern.strip()
    if not pattern:
        raise OrganizeError("give a sender, a domain or a search")
    if retention_action not in (None, "archive", "trash"):
        raise OrganizeError("retention is archive or trash")
    if retention_days is not None and retention_days < 1:
        raise OrganizeError("retention needs at least 1 day")
    folder = valid_folder(folder) if folder else None
    if not folder and not skip_inbox and not mark_read and not retention_days:
        raise OrganizeError("the rule does nothing: give a folder, skip the inbox, mark read or a retention period")
    lid = create_folder(g, folder) if folder else None
    remove = ([INBOX] if skip_inbox else []) + ([UNREAD] if mark_read else [])
    crit = {"sender": pattern} if match == "sender" else {"sender": "@" + pattern.lstrip("@")} if match == "domain" else {"query": pattern}
    f = g.create_filter(crit.get("sender"), add=[lid] if lid else [], remove=remove, query=crit.get("query"))
    rid = store.add_rule(match, pattern, folder, skip_inbox, mark_read, retention_days, retention_action, f.get("id"))
    applied = None
    if apply_now and (folder or skip_inbox):
        kind = "move" if folder and skip_inbox else "label" if folder else "archive"
        if match == "query":
            p = actions.plan_query(g, store, kind, pattern, label=folder, include_important=include_important)
        else:
            who = [pattern] if match == "sender" else actions.senders_in_domain(store, pattern)
            p = actions.plan(store, kind, who, label=folder, include_important=include_important)
        applied = actions.apply(g, store, p) if p.ids else {"changed": 0, "description": p.describe()}
    detail = f"rule: {match} {pattern} -> " + (folder or "(no folder)") + (" (skips inbox)" if skip_inbox else "")
    store.log_action("rule", pattern, detail, [], None)  # stopped with delete_rule, which removes the filter
    return {"rule_id": rid, "filter_id": f.get("id"), "applied": applied, "description": detail}


def delete_rule(g: Gmail, store: Store, rid: int) -> dict:
    """Stop the rule: removes its Gmail filter. Mail already filed stays where it is."""
    r = store.rule(rid)
    if not r:
        raise OrganizeError(f"no rule {rid}")
    if r["filter_id"]:
        try:
            g.delete_filter(r["filter_id"])
        except Exception:  # already removed in Gmail's settings
            pass
    store.delete_rule(rid)
    store.log_action("delete-rule", r["pattern"], f"stopped rule {rid} ({r['match']} {r['pattern']})", [], None)
    return {"deleted": rid}


def apply_structure(g: Gmail, store: Store, mapping: dict[str, list[str]], *, skip_inbox: bool = True, create_filters: bool = True) -> dict:
    """Apply a (possibly edited) suggested structure: {folder: [sender, ...]}."""
    done = {"folders": 0, "senders": 0, "messages": 0, "rules": 0}
    for folder, senders in mapping.items():
        if not senders:
            continue
        create_folder(g, folder)
        done["folders"] += 1
        for s in senders:
            if create_filters:
                r = add_rule(g, store, "sender", s, folder, skip_inbox=skip_inbox)
                done["rules"] += 1
                done["messages"] += (r["applied"] or {}).get("changed", 0)
            else:
                p = actions.plan(store, "move" if skip_inbox else "label", [s], label=folder)
                done["messages"] += actions.apply(g, store, p)["changed"]
            done["senders"] += 1
    return done


# ---------- retention ----------


def run_retention(g: Gmail, store: Store, dry_run: bool = False) -> list[dict]:
    """For each rule with a retention period: archive or trash the folder's mail older than that."""
    labs = {lab["name"].lower(): lab["id"] for lab in g.labels()}
    results = []
    for r in store.rules():
        if not r["retention_days"] or not r["retention_action"] or not r["folder"]:
            continue
        lid = labs.get(r["folder"].lower())
        if not lid:
            continue
        cutoff = int(time.time()) - r["retention_days"] * DAY
        where = " AND labels LIKE '% INBOX %'" if r["retention_action"] == "archive" else ""
        with store.db() as c:
            rows = c.execute(f"SELECT id, labels FROM messages WHERE labels LIKE ? AND date < ?{where}", (f"% {lid} %", cutoff)).fetchall()
        p = actions.Plan(r["retention_action"], [f"folder {r['folder']}"], [], {"starred": 0, "important": 0}, {})
        actions._keep_safe(p, rows, r["retention_action"], include_important=False)
        res = {
            "rule_id": r["id"],
            "folder": r["folder"],
            "action": r["retention_action"],
            "older_than_days": r["retention_days"],
            "count": len(p.ids),
            "skipped": p.skipped,
        }
        if p.ids and not dry_run:
            res["action_id"] = actions.apply(g, store, p)["action_id"]
        results.append(res)
    return results
