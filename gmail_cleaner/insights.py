"""Insights for a first session: the biggest clean-ups available ("quick wins"), where the space goes, senders
grouped by domain, Gmail links, and a CSV export. All computed from the local cache, so they're instant.

A quick win is only a proposal: it carries the plan to run (an action and its targets), and applying it goes
through the same preview, guardrails and undo as any other action.
"""

from __future__ import annotations

import csv
import io
import time
from urllib.parse import quote

from .analyze import senders as sender_rows
from .store import Store

DAY = 86400


def _n(count: int, one: str, many: str | None = None) -> str:
    """'1 email', '2 emails', '1,200 emails'."""
    return f"{count:,} {one if count == 1 else (many or one + 's')}"


def human_size(n: float) -> str:
    """Decimal units, like Gmail's storage meter (and the web app): 1 MB = 1,000,000 bytes."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} GB"


def _sum(store: Store, where: str, args: tuple) -> tuple[int, int]:
    with store.db() as c:
        r = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM messages WHERE {where}", args).fetchone()
    return r["n"], r["s"]


def _inbox_without(store: Store, senders: list[str], label_id: str | None) -> dict[str, int]:
    """Per sender: how many of their inbox emails don't carry `label_id` yet (all of them when there's no such label)."""
    if not senders:
        return {}
    marks = ",".join("?" * len(senders))
    extra, args = ("", ()) if not label_id else (" AND labels NOT LIKE ?", (f"% {label_id} %",))
    with store.db() as c:
        rows = c.execute(
            f"SELECT from_addr, COUNT(*) n FROM messages WHERE from_addr IN ({marks}) AND labels LIKE '% INBOX %'{extra} GROUP BY from_addr",
            (*senders, *args),
        ).fetchall()
    return {r["from_addr"]: r["n"] for r in rows}


def quick_wins(store: Store, me: str, labels: dict[str, str] | None = None, merges: list[dict] | None = None) -> list[dict]:
    """The biggest clean-ups available, largest first. Each: id, title, detail, messages, bytes, and the
    action to preview: {"kind", "senders"} or {"kind", "query"}.

    `labels` ({id: name}) lets a win skip mail already filed where it would go; `merges` (organize.suggest_merges)
    adds a "tidy folders" win. Recomputed on every call, so wins shrink or vanish as mail gets cleaned up."""
    labels = labels or {}
    now = int(time.time())
    rows = sender_rows(store, me, min_count=1, limit=5000)
    safe = [r for r in rows if not (r["protected"] or r["you_wrote_to"])]
    # never offer to unsubscribe from or trash statements, regulatory alerts, receipts or security mail
    disposable = [r for r in safe if r["category"] not in ("finance", "security", "receipts", "important")]
    wins: list[dict] = []

    # 1. mailing lists you don't read
    ignored = [
        r for r in disposable if r["has_unsubscribe"] and r["n"] >= 5 and r["read_rate"] < 0.25 and r["newest"] and r["newest"] >= now - 365 * DAY
    ]
    if ignored:
        wins.append(
            {
                "id": "ignored-lists",
                "title": f"Unsubscribe from {_n(len(ignored), 'mailing list')} you don't open",
                "detail": "You've opened less than a quarter of their emails. Unsubscribe, then trash what they sent.",
                "messages": sum(r["n"] for r in ignored),
                "bytes": sum(r["size"] for r in ignored),
                "senders": [r["from_addr"] for r in ignored],
                "action": {"kind": "trash", "senders": [r["from_addr"] for r in ignored]},
                "unsubscribe": True,
            }
        )

    # 2. mailing lists that went quiet more than a year ago
    dead = [r for r in disposable if r["has_unsubscribe"] and r["newest"] and r["newest"] < now - 365 * DAY]
    if dead:
        wins.append(
            {
                "id": "dead-lists",
                "title": f"Clear {_n(len(dead), 'mailing list')} silent for over a year",
                "detail": "Nothing new from them in a year: their old issues are rarely worth keeping.",
                "messages": sum(r["n"] for r in dead),
                "bytes": sum(r["size"] for r in dead),
                "senders": [r["from_addr"] for r in dead],
                "action": {"kind": "trash", "senders": [r["from_addr"] for r in dead]},
            }
        )

    # 3. old promotions
    n, size = _sum(store, "labels LIKE '% CATEGORY_PROMOTIONS %' AND labels NOT LIKE '% STARRED %' AND date < ?", (now - 365 * DAY,))
    if n:
        wins.append(
            {
                "id": "old-promotions",
                "title": f"Trash {_n(n, 'promotion')} older than a year",
                "detail": "Offers and sales that have long expired (starred ones are kept).",
                "messages": n,
                "bytes": size,
                "action": {"kind": "trash", "query": "category:promotions older_than:1y"},
            }
        )

    # 4. automated notifications in the inbox
    noisy = [r for r in safe if r["category"] == "notifications" and r["inbox"]]
    if noisy:
        wins.append(
            {
                "id": "inbox-notifications",
                "title": f"Archive {_n(sum(r['inbox'] for r in noisy), 'notification')} in the inbox",
                "detail": "Automated alerts from "
                + ", ".join(r.get("name") or r["from_addr"] for r in noisy[:4])
                + (" and others" if len(noisy) > 4 else "")
                + ". They stay searchable in All Mail.",
                "messages": sum(r["inbox"] for r in noisy),
                "bytes": 0,
                "senders": [r["from_addr"] for r in noisy],
                "action": {"kind": "archive", "senders": [r["from_addr"] for r in noisy]},
            }
        )

    # 4b. financial and regulatory mail in the inbox: kept, but filed into a Finance folder
    money = [r for r in safe if r["category"] == "finance" and r["inbox"]]
    # only inbox mail not already filed under Finance (e.g. labelled by Organize but left in the inbox)
    finance_id = next((i for i, n in labels.items() if n.lower() == "finance"), None)
    left = _inbox_without(store, [r["from_addr"] for r in money], finance_id)
    for r in money:
        r["inbox"] = left.get(r["from_addr"], 0)
    money = [r for r in money if r["inbox"]]
    if money:
        wins.append(
            {
                "id": "finance-to-folder",
                "title": f"File {_n(sum(r['inbox'] for r in money), 'finance email')} from the inbox into a Finance folder",
                "detail": "Statements, contract notes and bank or trading alerts from "
                + ", ".join(r.get("name") or r["from_addr"] for r in money[:4])
                + (" and others" if len(money) > 4 else "")
                + ". Nothing is deleted: they move out of the inbox into Finance.",
                "messages": sum(r["inbox"] for r in money),
                "bytes": 0,
                "senders": [r["from_addr"] for r in money],
                "action": {"kind": "move", "senders": [r["from_addr"] for r in money], "label": "Finance"},
            }
        )

    # 5. old mail you've already read, still in the inbox
    n, _ = _sum(
        store,
        "labels LIKE '% INBOX %' AND labels NOT LIKE '% UNREAD %' AND labels NOT LIKE '% STARRED %' AND from_addr != ? AND date < ?",
        (me, now - 180 * DAY),
    )
    if n:
        wins.append(
            {
                "id": "old-read-inbox",
                "title": f"Archive {_n(n, 'read email')} older than 6 months from the inbox",
                "detail": "You've read them and they're half a year old: archiving keeps them in All Mail and clears the inbox.",
                "messages": n,
                "bytes": 0,
                "action": {"kind": "archive", "query": "in:inbox -is:unread -is:starred older_than:6m"},
            }
        )

    # 6. big old attachments (reviewed, not bulk-trashed: they may be photos you want)
    n, size = _sum(store, "size > ? AND date < ? AND labels NOT LIKE '% STARRED %' AND from_addr != ?", (5_000_000, now - 365 * DAY, me))
    if n:
        wins.append(
            {
                "id": "big-old",
                "title": f"Review {_n(n, 'large email')} older than a year ({human_size(size)})",
                "detail": "Big attachments take the most space. Look through them in the Largest tab before removing any.",
                "messages": n,
                "bytes": size,
                "action": None,
            }
        )

    # 7. too many folders: merge the ones organize.suggest_merges proposes (opens the Tidy folders panel)
    if merges:
        moved = {f["id"] for m in merges for f in m["merge"]}
        into = {m["into"]["id"] for m in merges}
        wins.append(
            {
                "id": "tidy-folders",
                "title": f"Tidy {_n(len(moved | into), 'folder')} into {len(into)}",
                "detail": "Similar, tiny or overlapping folders: merging them makes your folder list shorter. Rules follow the merge.",
                "messages": sum(f.get("count", 0) for m in merges for f in m["merge"]),
                "bytes": 0,
                "action": None,
                "tidy": True,
            }
        )

    return sorted(wins, key=lambda w: (-(w["bytes"] or 0), -w["messages"]))


def storage(store: Store, me: str) -> dict:
    """Where the space goes: by year, by Gmail category, by sending domain."""
    with store.db() as c:
        years = [
            dict(r)
            for r in c.execute(
                "SELECT strftime('%Y', date, 'unixepoch') year, COUNT(*) messages, SUM(size) bytes FROM messages "
                "WHERE from_addr != ? GROUP BY year ORDER BY year DESC",
                (me,),
            )
        ]
        cats = []
        for name, label in (
            ("Promotions", "CATEGORY_PROMOTIONS"),
            ("Social", "CATEGORY_SOCIAL"),
            ("Updates", "CATEGORY_UPDATES"),
            ("Forums", "CATEGORY_FORUMS"),
        ):
            r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM messages WHERE labels LIKE ?", (f"% {label} %",)).fetchone()
            if r["n"]:
                cats.append({"category": name, "messages": r["n"], "bytes": r["s"]})
        r = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM messages WHERE labels NOT LIKE '% CATEGORY_%' AND from_addr != ?", (me,)
        ).fetchone()
        if r["n"]:
            cats.append({"category": "Primary", "messages": r["n"], "bytes": r["s"]})
        total = c.execute("SELECT COALESCE(SUM(size),0) FROM messages WHERE from_addr != ?", (me,)).fetchone()[0]
    return {
        "total_bytes": total,
        "by_year": years,
        "by_category": sorted(cats, key=lambda x: -x["bytes"]),
        "by_domain": domains(store, me, sort="size", limit=10),
    }


def domains(store: Store, me: str, sort: str = "count", limit: int = 200) -> list[dict]:
    """Senders grouped by domain (subdomains folded in: mail.shop.com counts as shop.com)."""
    groups: dict[str, dict] = {}
    for r in sender_rows(store, me, min_count=1, limit=10000):
        d = base_domain(r["domain"] or r["from_addr"])
        g = groups.setdefault(d, {"domain": d, "senders": 0, "n": 0, "size": 0, "unread": 0, "inbox": 0, "newest": 0, "addresses": []})
        g["senders"] += 1
        g["n"] += r["n"]
        g["size"] += r["size"] or 0
        g["unread"] += r["unread"]
        g["inbox"] += r["inbox"]
        g["newest"] = max(g["newest"], r["newest"] or 0)
        g["addresses"].append(r["from_addr"])
        if r["has_unsubscribe"]:
            g.setdefault("unsubscribe", []).append({"sender": r["from_addr"], "url": r["unsub_url"], "mailto": r["unsub_mailto"]})
    key = {"count": lambda g: -g["n"], "size": lambda g: -g["size"], "unread": lambda g: -g["unread"], "name": lambda g: g["domain"]}.get(
        sort, lambda g: -g["n"]
    )
    return sorted(groups.values(), key=key)[:limit]


TWO_PART_TLDS = {"co.uk", "co.in", "com.au", "co.jp", "com.br", "co.nz", "org.uk", "ac.uk", "gov.uk", "co.za"}


def base_domain(domain: str) -> str:
    """mail.news.shop.com -> shop.com; mail.shop.co.uk -> shop.co.uk."""
    parts = domain.lower().strip(".").split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_PART_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else domain


def gmail_link(me: str, query: str) -> str:
    """A link that opens Gmail on this account with a search, e.g. everything from a sender."""
    return f"https://mail.google.com/mail/?authuser={quote(me)}#search/{quote(query, safe='')}"


def export_csv(store: Store, me: str) -> str:
    """Every sender, with its numbers and suggestion, as CSV."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(
        [
            "sender",
            "name",
            "domain",
            "emails",
            "unread",
            "in_inbox",
            "size_bytes",
            "opened_percent",
            "oldest",
            "latest",
            "unsubscribe_link",
            "category",
            "suggestion",
            "reason",
            "ai_category",
            "ai_suggestion",
            "ai_summary",
        ]
    )
    for r in sender_rows(store, me, min_count=1, limit=100000):
        ai = r.get("ai") or {}
        w.writerow(
            [
                r["from_addr"],
                r.get("name") or "",
                r["domain"],
                r["n"],
                r["unread"],
                r["inbox"],
                r["size"],
                round(r["read_rate"] * 100),
                time.strftime("%Y-%m-%d", time.gmtime(r["oldest"] or 0)),
                time.strftime("%Y-%m-%d", time.gmtime(r["newest"] or 0)),
                "yes" if r["has_unsubscribe"] else "",
                r["category"],
                r["suggestion"],
                r["why"],
                ai.get("category", ""),
                ai.get("suggestion", ""),
                ai.get("summary", ""),
            ]
        )
    return out.getvalue()


# ---------- what a quick win (or a sender) is about, in detail ----------


class InsightError(ValueError):
    pass


SAMPLES = 20
SENDERS_SHOWN = 200


def _folder_names_of(labels_field: str, labels: dict[str, str]) -> list[str]:
    from .organize import _user_labels

    return [labels.get(lid, lid) for lid in _user_labels(labels_field)]


def _sender_entry(r: dict, store: Store, labels: dict[str, str], affected: int | None = None) -> dict:
    """One sender's numbers for a detail panel: counts, opened %, unsubscribe info, recent subjects, folders."""
    addr = r["from_addr"]
    with store.db() as c:
        rows = c.execute("SELECT subject, labels FROM messages WHERE from_addr=? ORDER BY date DESC LIMIT 300", (addr,)).fetchall()
    subjects: list[str] = []
    folders: dict[str, int] = {}
    for m in rows:
        s = (m["subject"] or "").strip()
        if s and s not in subjects and len(subjects) < 5:
            subjects.append(s[:150])
        for name in _folder_names_of(m["labels"] or "", labels):
            folders[name] = folders.get(name, 0) + 1
    url, mailto = r.get("unsub_url"), r.get("unsub_mailto")
    ai = r.get("ai")
    out = {
        "from_addr": addr,
        "name": r.get("name") or "",
        "domain": r.get("domain") or "",
        "count": r["n"],
        "affected": r["n"] if affected is None else affected,
        "unread": r["unread"] or 0,
        "inbox": r["inbox"] or 0,
        "starred": r["starred"] or 0,
        "opened_pct": round(100 * (r["n"] - (r["unread"] or 0)) / r["n"]) if r["n"] else 0,
        "bytes": r["size"] or 0,
        "first": r["oldest"],
        "last": r["newest"],
        "category": r["category"],
        "suggestion": r["suggestion"],
        "why": r["why"],
        "protected": r["protected"],
        "you_wrote_to": r["you_wrote_to"],
        "ai": {"category": ai["category"], "summary": ai["summary"]} if ai else None,
        "unsubscribe": {"url": url, "mailto": mailto, "one_click": bool(r.get("one_click"))} if (url or mailto) else None,
        "sample_subjects": subjects,
        "in_folders": [n for n, _ in sorted(folders.items(), key=lambda kv: -kv[1])],
    }
    return out


def _samples(store: Store, ids: list[str], limit: int = SAMPLES) -> list[dict]:
    out: list[dict] = []
    with store.db() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            out += [
                dict(r)
                for r in c.execute(
                    f"SELECT id, from_addr, from_name, subject, snippet, date, size FROM messages WHERE id IN ({','.join('?' * len(chunk))})",
                    chunk,
                )
            ]
    out.sort(key=lambda m: -(m["date"] or 0))
    return out[:limit]


def _totals(store: Store, ids: list[str]) -> dict:
    t = {"emails": 0, "senders": 0, "bytes": 0, "unread": 0, "oldest": None, "newest": None}
    who: set[str] = set()
    with store.db() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            for r in c.execute(f"SELECT from_addr, size, date, labels FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                t["emails"] += 1
                t["bytes"] += r["size"] or 0
                t["unread"] += " UNREAD " in (r["labels"] or "")
                who.add(r["from_addr"])
                if r["date"]:
                    t["oldest"] = r["date"] if t["oldest"] is None else min(t["oldest"], r["date"])
                    t["newest"] = r["date"] if t["newest"] is None else max(t["newest"], r["date"])
    t["senders"] = len(who)
    return t


def _win_candidates(store: Store, me: str, win: dict, labels: dict[str, str]) -> list[str]:
    """The ids a win's action would look at (before the guardrails), mirroring how quick_wins counted them."""
    now = int(time.time())
    wid = win["id"]
    if wid == "old-promotions":
        where, args = "labels LIKE '% CATEGORY_PROMOTIONS %' AND date < ?", (now - 365 * DAY,)
    elif wid == "old-read-inbox":
        where, args = "labels LIKE '% INBOX %' AND labels NOT LIKE '% UNREAD %' AND from_addr != ? AND date < ?", (me, now - 180 * DAY)
    elif wid == "big-old":
        where, args = "size > ? AND date < ? AND from_addr != ?", (5_000_000, now - 365 * DAY, me)
    elif win.get("senders"):
        who = win["senders"]
        where = f"from_addr IN ({','.join('?' * len(who))})"
        args = tuple(who)
        kind = (win.get("action") or {}).get("kind")
        if kind in ("archive", "move"):
            where += " AND labels LIKE '% INBOX %'"
        if wid == "finance-to-folder":
            fid = next((i for i, n in labels.items() if n.lower() == "finance"), None)
            if fid:
                where += " AND labels NOT LIKE ?"
                args += (f"% {fid} %",)
    else:
        return []
    with store.db() as c:
        return [r["id"] for r in c.execute(f"SELECT id FROM messages WHERE {where}", args)]


def win_detail(store: Store, me: str, win_id: str, labels: dict[str, str] | None = None) -> dict:
    """Everything behind one quick win, for its preview panel: the senders (with opened %, unsubscribe links,
    recent subjects and folders), totals, the newest emails it would touch, and what the guardrails leave alone.
    Raises InsightError when there's no such win (any more)."""
    from . import actions, organize

    labels = labels or {}
    merges = organize.suggest_merges(store, me, labels) if win_id == "tidy-folders" else None
    win = next((w for w in quick_wins(store, me, labels, merges) if w["id"] == win_id), None)
    if not win:
        raise InsightError(f"there's no quick win {win_id!r} any more (it may have been done already)")
    cand = _win_candidates(store, me, win, labels)
    act = win.get("action") or {}
    left: dict[str, int] = {}
    if act.get("kind") and cand:
        p = actions.plan_ids(store, act["kind"], cand, label=act.get("label"), source=actions.INBOX)
        ids = p.ids
        left = {k: v for k, v in p.skipped.items() if v}
    else:  # a review-only win: everything is shown, starred ones counted
        ids = cand
        with store.db() as c:
            for i in range(0, len(cand), 500):
                chunk = cand[i : i + 500]
                for r in c.execute(f"SELECT labels FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk):
                    for key, lab in (("starred", " STARRED "), ("important", " IMPORTANT ")):
                        if lab in r["labels"]:
                            left[key] = left.get(key, 0) + 1
    per: dict[str, int] = {}
    with store.db() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            for r in c.execute(
                f"SELECT from_addr, COUNT(*) n FROM messages WHERE id IN ({','.join('?' * len(chunk))}) GROUP BY from_addr",
                chunk,
            ):
                per[r["from_addr"]] = per.get(r["from_addr"], 0) + r["n"]
    rows = {r["from_addr"]: r for r in sender_rows(store, me, min_count=1, limit=100_000) if r["from_addr"] in per}
    top = sorted(per, key=lambda a: -per[a])
    out = {
        "win": win,
        "senders": [_sender_entry(rows[a], store, labels, per[a]) for a in top[:SENDERS_SHOWN] if a in rows],
        "more_senders": max(0, len(top) - SENDERS_SHOWN),
        "totals": _totals(store, ids),
        "samples": _samples(store, ids),
        "left_alone": left,
    }
    if merges is not None:
        out["merges"] = merges
    return out


def sender_detail(store: Store, me: str, sender: str, labels: dict[str, str] | None = None) -> dict:
    """One sender in detail (row expanders on Senders, Triage, Organize): the win_detail sender shape plus the
    20 newest emails. Raises InsightError for a sender with no mail in the cache."""
    sender = (sender or "").strip().lower()
    rows = [r for r in sender_rows(store, me, search=sender, min_count=1, limit=1000) if r["from_addr"] == sender]
    if not rows:
        raise InsightError(f"no mail from {sender} in the cache")
    out = _sender_entry(rows[0], store, labels or {})
    with store.db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM messages WHERE from_addr=? ORDER BY date DESC LIMIT ?", (sender, SAMPLES))]
    out["samples"] = _samples(store, ids)
    out["important"] = rows[0]["important"] or 0
    return out
