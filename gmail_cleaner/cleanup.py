"""Cleaning up the archive (mail outside the inbox) and the Trash.

The archive is read from the local cache: everything that isn't in the inbox and isn't your own sent mail.
The part that's easiest to lose track of is mail in no folder at all ("only archived").

The Trash isn't in the cache (sync leaves it out), so it's read live from Gmail: counts through the label's
own counters (cheap), and messages a page at a time, with each page's metadata cached for a day so reopening it
is instant. Nothing here deletes anything permanently: Gmail empties its Trash by itself after 30 days, and the
tool's Google permission doesn't allow permanent deletion.
"""

from __future__ import annotations

import time
from urllib.parse import quote

from .gmail import TRASH, Gmail
from .store import Store, split_address

DAY = 86400
TRASH_CACHE_TTL = DAY
AGE_BUCKETS = [("<1 month", 0, 30), ("1–6 months", 30, 182), ("6–12 months", 182, 365), ("1–2 years", 365, 730), ("2+ years", 730, None)]

TRASH_SCHEMA = """
CREATE TABLE IF NOT EXISTS trash_cache (
    id TEXT PRIMARY KEY, thread_id TEXT, from_addr TEXT, from_name TEXT, subject TEXT,
    date INTEGER, size INTEGER, fetched REAL
)"""


def _gmail_link(me: str, fragment: str) -> str:
    return f"https://mail.google.com/mail/?authuser={quote(me)}#{fragment}"


# ---------- the archive ----------

_ARCHIVED = "labels NOT LIKE '% INBOX %' AND labels NOT LIKE '% SENT %' AND from_addr != ?"


def archive_summary(store: Store, me: str) -> dict:
    """What's archived (out of the inbox): totals, how much is in no folder, by age, by sender and by folder."""
    now = int(time.time())
    with store.db() as c:
        tot = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE {_ARCHIVED}", (me,)).fetchone()
        only = c.execute(
            f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE {_ARCHIVED} AND labels NOT LIKE '% Label\\_%' ESCAPE '\\'",
            (me,),
        ).fetchone()
        by_age = []
        for name, lo, hi in AGE_BUCKETS:
            where, args = f"{_ARCHIVED} AND date <= ?", [me, now - lo * DAY]
            if hi is not None:
                where += " AND date > ?"
                args.append(now - hi * DAY)
            r = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE {where}", args).fetchone()
            by_age.append({"bucket": name, "count": r["n"], "bytes": r["b"]})
        by_sender = [
            {"from_addr": r["from_addr"], "name": r["name"] or "", "count": r["n"], "bytes": r["b"], "newest": r["newest"]}
            for r in c.execute(
                f"SELECT from_addr, MAX(from_name) name, COUNT(*) n, COALESCE(SUM(size),0) b, MAX(date) newest "
                f"FROM messages WHERE {_ARCHIVED} GROUP BY from_addr ORDER BY n DESC, b DESC LIMIT 50",
                (me,),
            )
        ]
        folders: dict[str, dict] = {}
        for r in c.execute(f"SELECT labels, size FROM messages WHERE {_ARCHIVED}", (me,)):
            for lab in r["labels"].split():
                if lab.startswith("Label_"):
                    f = folders.setdefault(lab, {"label_id": lab, "count": 0, "bytes": 0})
                    f["count"] += 1
                    f["bytes"] += r["size"] or 0
    return {
        "total": tot["n"],
        "bytes": tot["b"],
        "only_archived": {"count": only["n"], "bytes": only["b"]},
        "by_age": by_age,
        "by_sender": by_sender,
        "by_folder": sorted(folders.values(), key=lambda f: -f["count"]),
    }


# ---------- the Trash ----------


def trash_summary(g: Gmail, me: str | None = None) -> dict:
    """How much is in the Trash, read from Gmail's own counters (no message reads)."""
    me = me or g.profile().get("emailAddress", "")
    info = g.label_info(TRASH)
    return {"count": info["messagesTotal"], "unread": info["messagesUnread"], "auto_delete_days": 30, "gmail_url": _gmail_link(me, "trash")}


def _ensure_cache(store: Store) -> None:
    with store.db() as c:
        c.execute(TRASH_SCHEMA)
        c.execute("DELETE FROM trash_cache WHERE fetched < ?", (time.time() - TRASH_CACHE_TTL,))


def _cache_row(store: Store, msg: dict) -> None:
    h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
    name, addr, _ = split_address(h.get("from", ""))
    with store.db() as c:
        c.execute(
            "INSERT OR REPLACE INTO trash_cache VALUES (?,?,?,?,?,?,?,?)",
            (
                msg["id"],
                msg.get("threadId"),
                addr or "(unknown)",
                name,
                h.get("subject", ""),
                int(msg.get("internalDate", 0)) // 1000,
                int(msg.get("sizeEstimate", 0)),
                time.time(),
            ),
        )


def _page_ids(g: Gmail, page_token: str | None, limit: int) -> tuple[list[str], str | None, int]:
    params = {"maxResults": limit, "labelIds": TRASH, "includeSpamTrash": "true", "q": ""}
    if page_token:
        params["pageToken"] = page_token
    page = g._call("GET", "/messages", params=params)
    return [m["id"] for m in page.get("messages", [])], page.get("nextPageToken"), int(page.get("resultSizeEstimate", 0) or 0)


def _parse(msg: dict) -> dict:
    h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
    name, addr, _ = split_address(h.get("from", ""))
    return {
        "id": msg["id"],
        "thread_id": msg.get("threadId"),
        "from_addr": addr or "(unknown)",
        "from_name": name,
        "subject": h.get("subject", ""),
        "date": int(msg.get("internalDate", 0)) // 1000,
        "size": int(msg.get("sizeEstimate", 0)),
    }


def _fetch(g: Gmail, ids: list[str], store: Store | None) -> dict[str, dict]:
    """Metadata for trashed ids: from the day-long cache when a store is given, otherwise straight from Gmail."""
    found: dict[str, dict] = {}
    if store is not None and ids:
        _ensure_cache(store)
        with store.db() as c:
            for r in c.execute(f"SELECT * FROM trash_cache WHERE id IN ({','.join('?' * len(ids))})", ids):
                d = dict(r)
                d.pop("fetched", None)
                found[d["id"]] = d
    missing = [i for i in ids if i not in found]
    if missing:

        def keep(m: dict) -> None:
            found[m["id"]] = _parse(m)
            if store is not None:
                _cache_row(store, m)

        g.get_many(missing, keep)
    return found


def trash_page(g: Gmail, me: str, page_token: str | None = None, limit: int = 50, *, store: Store | None = None) -> dict:
    """One page of the Trash, newest first, with each message's sender, subject, date and size. Pass `store` to
    cache the metadata for a day, so reopening a page reads nothing from Gmail but the page's ids."""
    limit = max(1, min(int(limit), 100))
    ids, next_token, estimate = _page_ids(g, page_token, limit)
    by_id = _fetch(g, ids, store)
    rows = []
    for i in ids:  # Gmail's order: newest first
        r = by_id.get(i)
        if not r:
            continue  # gone from the Trash meanwhile
        rows.append({**r, "gmail_url": _gmail_link(me, f"trash/{r['thread_id']}")})
    return {"rows": rows, "next_page_token": next_token, "total_estimate": estimate}


def restore(g: Gmail, store: Store, ids: list[str]) -> dict:
    """Bring messages back out of the Trash (one batch request); they return to wherever they were, with their
    folders. Logged, and undoable: undo puts them back in the Trash."""
    from .actions import ActionError

    ids = list(dict.fromkeys(str(i) for i in ids))
    if not ids:
        raise ActionError("choose at least one email to restore")
    g.trash(ids, untrash=True)
    g.get_many(ids, store.upsert)  # back in the cache, with their current labels
    _ensure_cache(store)
    with store.db() as c:
        c.executemany("DELETE FROM trash_cache WHERE id=?", [(i,) for i in ids])
    n = len(ids)
    detail = f"restored {n:,} email{'' if n == 1 else 's'} from the Trash"
    aid = store.log_action("restore", "Trash", detail, ids, {"retrash": True})
    return {"action_id": aid, "restored": n, "description": detail}


def trash_senders(g: Gmail, me: str, max_messages: int = 500, *, store: Store | None = None) -> list[dict]:
    """Who fills the Trash: counts per sender over the newest `max_messages` trashed emails. Reads the metadata
    of the ones not cached yet (pass `store` to use and fill the cache), within Gmail's quota."""
    token, seen, counts, names = None, 0, {}, {}
    while seen < max_messages:
        ids, token, _ = _page_ids(g, token, min(100, max_messages - seen))
        if not ids:
            break
        for r in _fetch(g, ids, store).values():
            counts[r["from_addr"]] = counts.get(r["from_addr"], 0) + 1
            names.setdefault(r["from_addr"], r.get("from_name") or "")
        seen += len(ids)
        if not token:
            break
    return [{"from_addr": a, "name": names[a], "count": n} for a, n in sorted(counts.items(), key=lambda x: -x[1])[:50]]
