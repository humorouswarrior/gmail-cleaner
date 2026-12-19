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
