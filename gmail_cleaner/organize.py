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


def _merge_one(g: Gmail, store: Store, src: str, dst: str, labs: dict) -> list[str]:
    """Move src's messages into dst, delete src, point rules at dst. Returns the moved ids (no history entry)."""
    ids = list(g.list_ids(label=src))
    if ids:
        g.batch_modify(ids, add=[dst], remove=[src])
        store.set_labels(ids, add=[dst], remove=[src])
    g.delete_label(src)
    with store.db() as c:
        c.execute("UPDATE rules SET folder=? WHERE folder=?", (labs[dst]["name"], labs[src]["name"]))
    return ids


def merge_folders(g: Gmail, store: Store, src: str, dst: str) -> dict:
    """Move every message from folder `src` into `dst`, then delete `src`."""
    if src == dst:
        raise OrganizeError("pick two different folders")
    labs = {lab["id"]: lab for lab in g.labels()}
    for lid in (src, dst):
        if lid not in labs or labs[lid].get("type") != "user":
            raise OrganizeError("no such folder")
    ids = _merge_one(g, store, src, dst, labs)
    detail = f"merged {labs[src]['name']} into {labs[dst]['name']} ({len(ids)} messages)"
    store.log_action("merge-folders", labs[src]["name"], detail, ids, None)
    return {"moved": len(ids), "description": detail}


def merge_many(g: Gmail, store: Store, into_id: str, from_ids: list[str]) -> dict:
    """Merge several folders into one, with a single history entry."""
    from_ids = list(dict.fromkeys(from_ids))
    if not from_ids:
        raise OrganizeError("pick at least one folder to merge")
    if into_id in from_ids:
        raise OrganizeError("a folder can't be merged into itself")
    labs = {lab["id"]: lab for lab in g.labels()}
    for lid in [into_id, *from_ids]:
        if lid not in labs or labs[lid].get("type") != "user":
            raise OrganizeError(f"no such folder: {lid}")
    moved: list[str] = []
    deleted = []
    for src in from_ids:
        moved += _merge_one(g, store, src, into_id, labs)
        deleted.append(labs[src]["name"])
    target = labs[into_id]["name"]
    detail = f"merged {', '.join(deleted)} into {target} ({len(moved)} messages)"
    store.log_action("merge-folders", ", ".join(deleted), detail, moved, None)
    return {"moved": len(moved), "deleted": deleted, "description": detail}


# ---------- too many folders: what could be merged ----------

_NOISE_WORDS = {"old", "archive", "archived", "misc", "miscellaneous", "other", "others", "stuff", "folder", "the"}


def _norm_name(name: str) -> str:
    """'Old receipts 2023' -> 'receipt'; compares the last path part, ignoring case, punctuation, plurals and noise."""
    leaf = name.rsplit("/", 1)[-1].lower()
    words = [w for w in re.findall(r"[a-z0-9]+", leaf) if w not in _NOISE_WORDS and not re.fullmatch(r"\d+", w)]
    out = []
    for w in words:
        if len(w) > 3 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return " ".join(out)


def _user_label_data(store: Store, me: str, labels: dict[str, str]) -> tuple[dict, dict]:
    """(counts by user label id, senders by user label id), from the cache."""
    counts = {lid: c["total"] for lid, c in store.label_counts().items() if lid.startswith("Label_")}
    senders: dict[str, set] = {}
    with store.db() as c:
        for r in c.execute("SELECT from_addr, labels FROM messages WHERE labels LIKE '% Label_%' AND from_addr != ?", (me,)):
            for lid in r["labels"].split():
                if lid.startswith("Label_"):
                    senders.setdefault(lid, set()).add(r["from_addr"])
    for lid in labels:
        if lid.startswith("Label_"):
            counts.setdefault(lid, 0)
    return counts, senders


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def suggest_merges(store: Store, me: str, labels: dict[str, str]) -> list[dict]:
    """Folders that could be merged, best first. Each label appears in at most one suggestion."""
    user = {lid: name for lid, name in labels.items() if lid.startswith("Label_")}
    counts, senders = _user_label_data(store, me, user)
    used: set[str] = set()
    out: list[dict] = []

    def entry(lid):
        return {"id": lid, "name": user[lid], "count": counts.get(lid, 0)}

    def add(into, merge, reason, kind, score):
        merge = [m for m in merge if m not in used and m != into]
        if not merge or into in used:
            return
        used.update(merge + [into])
        out.append(
            {"into": {"id": into, "name": user[into]}, "merge": [entry(m) for m in merge], "reason": reason, "kind": kind, "score": round(score, 3)}
        )

    # 1. similar names
    groups: dict[str, list[str]] = {}
    for lid, name in user.items():
        key = _norm_name(name)
        if key:
            groups.setdefault(key, []).append(lid)
    for lids in groups.values():
        if len(lids) < 2:
            continue
        lids.sort(key=lambda x: (-counts.get(x, 0), user[x].count("/"), user[x].lower()))
        into, rest = lids[0], lids[1:]
        names = ", ".join(f"'{user[x]}'" for x in rest)
        add(into, rest, f"{names} {'looks' if len(rest) == 1 else 'look'} like '{user[into]}'", "similar-names", 3 + len(rest))

    # 2. the same senders
    pairs = []
    lids = [x for x in user if senders.get(x)]
    for i, a in enumerate(lids):
        for b in lids[i + 1 :]:
            sa, sb = senders[a], senders[b]
            j = len(sa & sb) / len(sa | sb)
            if j >= 0.6:
                pairs.append((j, a, b))
    for j, a, b in sorted(pairs, reverse=True):
        into, other = (a, b) if counts.get(a, 0) >= counts.get(b, 0) else (b, a)
        common = sorted({s.split("@")[-1] for s in senders[a] & senders[b]})
        shown = ", ".join(common[:3]) + ("…" if len(common) > 3 else "")
        add(into, [other], f"'{user[other]}' and '{user[into]}' hold mail from the same senders: {shown}", "same-senders", 2 + j)

    # 3. nested singletons: a parent with one child and no mail of its own
    by_name = {name: lid for lid, name in user.items()}
    children: dict[str, list[str]] = {}
    for lid, name in user.items():
        if "/" in name:
            parent = by_name.get(name.rsplit("/", 1)[0])
            if parent:
                children.setdefault(parent, []).append(lid)
    for parent, kids in children.items():
        if len(kids) == 1 and counts.get(parent, 0) == 0:
            add(parent, kids, f"'{user[parent]}' holds only '{user[kids[0]]}'", "nested-singletons", 1.5)

    # 4. small folders, once there are many: grouped by where they'd go
    if len(user) > 12:
        small_into: dict[str, list[str]] = {}
        for lid, name in sorted(user.items(), key=lambda kv: (counts.get(kv[0], 0), kv[1].lower())):
            if counts.get(lid, 0) > 3 or lid in used:
                continue
            target = by_name.get(name.rsplit("/", 1)[0]) if "/" in name else None
            if not target and senders.get(lid):
                best = 0.0
                for other in user:
                    if other == lid or other in used or not senders.get(other):
                        continue
                    sim = len(senders[lid] & senders[other]) / len(senders[lid] | senders[other])
                    if sim > best:
                        best, target = sim, other
            if target and target not in used and target != lid:
                small_into.setdefault(target, []).append(lid)
        for target, lids in small_into.items():
            lids = [x for x in lids if x not in small_into]  # a folder that receives others isn't itself folded away
            if not lids:
                continue
            if len(lids) == 1:
                n = counts.get(lids[0], 0)
                why = f"'{user[lids[0]]}' has " + ("no emails" if n == 0 else f"only {_plural(n, 'email')}")
            else:
                why = " and ".join(", ".join(f"'{user[x]}'" for x in lids).rsplit(", ", 1)) + " each have 3 emails or fewer"
            add(target, lids, why, "small", 1 - sum(counts.get(x, 0) for x in lids) / (10 * len(lids)))

    return sorted(out, key=lambda x: -x["score"])


def folder_overview(store: Store, labels: dict[str, str]) -> dict:
    """How many folders, which are empty or small, and the largest, for the Organize panel header."""
    user = {lid: name for lid, name in labels.items() if lid.startswith("Label_")}
    counts = store.label_counts()
    rows = [{"id": lid, "name": name, "count": counts.get(lid, {}).get("total", 0)} for lid, name in user.items()]
    return {
        "count": len(rows),
        "empty": sorted((r for r in rows if r["count"] == 0), key=lambda r: r["name"].lower()),
        "small": sorted((r for r in rows if 0 < r["count"] <= 3), key=lambda r: (r["count"], r["name"].lower())),
        "largest": sorted(rows, key=lambda r: -r["count"])[:5],
    }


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


def _user_labels(labels: str) -> list[str]:
    """Folder labels on a message ("Label_123"); never system labels or Gmail's CATEGORY_ tabs."""
    return [lab for lab in labels.split() if lab.startswith("Label_")]


def _filing_history(store: Store, me: str) -> tuple[dict, dict]:
    """How the user has filed mail before: per sender, and per domain.

    per_sender[address] = {"labels": {label_id: [count, latest_date]}, "filed": messages in any folder, "n": all}
    per_domain[base domain] = {label_id: number of filed senders whose top folder it is}
    """
    from .insights import base_domain  # (insights imports analyze; importing here keeps the module graph simple)

    per_sender: dict[str, dict] = {}
    with store.db() as c:
        rows = c.execute("SELECT from_addr, domain, labels, date FROM messages WHERE from_addr != ?", (me,)).fetchall()
    domains: dict[str, str] = {}
    for r in rows:
        d = per_sender.setdefault(r["from_addr"], {"labels": {}, "filed": 0, "n": 0})
        d["n"] += 1
        domains[r["from_addr"]] = base_domain(r["domain"] or r["from_addr"].split("@")[-1])
        folders = _user_labels(r["labels"])
        if folders:
            d["filed"] += 1
        for lab in folders:
            cnt = d["labels"].setdefault(lab, [0, 0])
            cnt[0] += 1
            cnt[1] = max(cnt[1], r["date"] or 0)
    per_domain: dict[str, dict[str, int]] = {}
    for addr, d in per_sender.items():
        top = _top_label(d)
        if top:
            dom = per_domain.setdefault(domains[addr], {})
            dom[top] = dom.get(top, 0) + 1
    for addr, d in per_sender.items():
        d["domain"] = domains[addr]
    return per_sender, per_domain


def _top_label(d: dict) -> str | None:
    """The folder used most for a sender (ties: the most recently used)."""
    if not d["labels"]:
        return None
    return max(d["labels"].items(), key=lambda kv: (kv[1][0], kv[1][1]))[0]


def _rule_folder(rules: list[dict], address: str) -> str | None:
    for rule in rules:
        if not rule.get("folder"):
            continue
        pat = (rule["pattern"] or "").lower().lstrip("@")
        if rule["match"] == "sender" and address == pat:
            return rule["folder"]
        if rule["match"] == "domain" and (address.endswith("@" + pat) or address.endswith("." + pat)):
            return rule["folder"]
    return None


def _recommend(r: dict, history: dict, per_domain: dict, rules: list[dict], labels: dict[str, str] | None) -> dict | None:
    """{folder, reason, source, confidence, count, inbox} for one sender row, or None (stays where it is)."""

    def name(lid: str) -> str:
        return (labels or {}).get(lid, lid)

    addr = r["from_addr"]
    h = history.get(addr, {"labels": {}, "filed": 0, "n": r["n"], "domain": ""})
    if r["protected"]:
        return None
    if r["you_wrote_to"]:
        return None  # you write to them: stays in your inbox

    def unfiled(lid: str) -> int:
        return max(0, r["n"] - h["labels"].get(lid, [0])[0])

    # 1. past filing of this sender: the strongest signal
    top = _top_label(h)
    if top:
        left = unfiled(top)
        if left == 0:
            return None  # already filed: nothing to suggest
        n_top = h["labels"][top][0]
        conf = "high" if n_top >= 5 or n_top >= r["n"] / 2 else "medium"
        return {
            "folder": name(top),
            "folder_id": top,
            "source": "history",
            "confidence": conf,
            "count": left,
            "inbox": min(r["inbox"], left),
            "reason": f"you filed {n_top} of their {r['n']} emails under {name(top)}",
        }
    # 2. a saved rule
    rf = _rule_folder(rules, addr)
    if rf:
        return {
            "folder": rf,
            "source": "rule",
            "confidence": "high",
            "count": r["n"],
            "inbox": r["inbox"],
            "reason": f"your rule files this under {rf}",
        }
    # 1b. how the rest of the domain is filed
    dom = per_domain.get(h.get("domain") or "", {})
    if dom:
        lid, k = max(dom.items(), key=lambda kv: kv[1])
        if k >= 1 and k >= sum(dom.values()) * 0.6:
            return {
                "folder": name(lid),
                "folder_id": lid,
                "source": "history",
                "confidence": "medium" if k >= 2 else "low",
                "count": r["n"],
                "inbox": r["inbox"],
                "reason": f"you file {h['domain']} mail under {name(lid)}",
            }
    # 3. reading behaviour: what you read or star stays with you
    # (only for mail meant to be read: statements, receipts and alerts are better filed even when opened)
    if r["n"] >= 5 and r["read_rate"] >= 0.8 and r["category"] in ("newsletter", "other", "personal", "work"):
        return None  # you read nearly all their mail
    if r["starred"] and r["starred"] >= max(2, r["n"] * 0.2):
        return None  # you star their mail often
    # 4. rules of thumb and AI categories, as before
    folder, why = suggest_folder(r)
    if not folder:
        return None
    source = "ai" if why.startswith("AI:") else "rules-of-thumb"
    return {
        "folder": folder,
        "source": source,
        "confidence": "medium" if source == "ai" else "low",
        "count": r["n"],
        "inbox": r["inbox"],
        "reason": why,
    }


def suggest_structure(store: Store, me: str, min_count: int = 3, labels: dict[str, str] | None = None) -> list[dict]:
    """A proposed folder structure, learnt first from how you already file and read mail:
    [{folder, senders: [{address, name, count, inbox, reason, source, confidence}], count, source_counts}].

    Signals, strongest first: where you filed a sender's (or its domain's) earlier mail; your saved rules;
    people you write to, and senders you read or star, stay in the inbox; then Gmail's categories, the AI's
    reading and rules of thumb. `labels` maps label ids to names (folder names); without it, ids are shown.
    Folders learnt from your history come first, then the biggest."""
    history, per_domain = _filing_history(store, me)
    rules = store.rules()
    by_folder: dict[str, dict] = {}
    for r in sender_rows(store, me, min_count=min_count, limit=2000):
        rec = _recommend(r, history, per_domain, rules, labels)
        if not rec:
            continue
        f = by_folder.setdefault(rec["folder"], {"folder": rec["folder"], "senders": [], "count": 0, "source_counts": {}})
        f["senders"].append(
            {
                "address": r["from_addr"],
                "name": r.get("name") or "",
                "count": rec["count"],
                "inbox": rec["inbox"],
                "reason": rec["reason"],
                "source": rec["source"],
                "confidence": rec["confidence"],
            }
        )
        f["count"] += rec["count"]
        f["source_counts"][rec["source"]] = f["source_counts"].get(rec["source"], 0) + 1
    return sorted(by_folder.values(), key=lambda f: (0 if f["source_counts"].get("history") else 1, -f["count"]))


def recommend_for_sender(store: Store, me: str, sender: str, labels: dict[str, str] | None = None) -> dict | None:
    """The folder suggestion for one sender: {folder, reason, source, confidence}, or None (leave it)."""
    sender = sender.lower()
    rows = [r for r in sender_rows(store, me, search=sender, min_count=1, limit=50) if r["from_addr"] == sender]
    if not rows:
        return None
    history, per_domain = _filing_history(store, me)
    rec = _recommend(rows[0], history, per_domain, store.rules(), labels)
    return {k: rec[k] for k in ("folder", "reason", "source", "confidence")} if rec else None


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


def add_retention_rule(store: Store, folder: str, retention_days: int, retention_action: str) -> dict:
    """A retention-only rule for a folder (match "folder"): run_retention tidies its old mail; no Gmail filter."""
    folder = valid_folder(folder)
    if retention_action not in ("archive", "trash"):
        raise OrganizeError("retention is archive or trash")
    if not isinstance(retention_days, int) or retention_days < 1:
        raise OrganizeError("retention needs at least 1 day")
    rid = store.add_rule("folder", folder, folder, False, False, retention_days, retention_action, None)
    detail = f"rule: {retention_action} {folder} mail older than {retention_days} days"
    store.log_action("rule", folder, detail, [], None)
    return {"rule_id": rid, "filter_id": None, "applied": None, "description": detail}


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


def apply_structure(
    g: Gmail, store: Store, mapping: dict[str, list[str]], *, skip_inbox: bool = True, create_filters: bool = True, progress=None
) -> dict:
    """Apply a (possibly edited) suggested structure: {folder: [sender, ...]}. progress(done, total) per sender."""
    done = {"folders": 0, "senders": 0, "messages": 0, "rules": 0}
    total = sum(len(v) for v in mapping.values())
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
            if progress:
                progress(done["senders"], total)
    return done


# ---------- retention ----------


def run_retention(g: Gmail, store: Store, dry_run: bool = False, progress=None) -> list[dict]:
    """For each rule with a retention period: archive or trash the folder's mail older than that.
    progress(done, total) per rule."""
    labs = {lab["name"].lower(): lab["id"] for lab in g.labels()}
    results = []
    rules = store.rules()
    for n, r in enumerate(rules, 1):
        if progress:
            progress(n - 1, len(rules))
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
