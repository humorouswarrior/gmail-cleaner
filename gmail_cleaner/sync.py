"""Keep the local metadata cache in step with Gmail.

The first sync lists every message (spam and trash excluded) and fetches its metadata. Later syncs ask
Gmail's history API for the changes since the last one; when that history has expired (Gmail keeps about
a week), they fall back to a full sync, which only fetches messages the cache doesn't have yet.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from .gmail import TRASH, Gmail, HistoryExpired
from .store import Store

Progress = Callable[[str], None]


def _say(progress: Progress | None, msg: str) -> None:
    if progress:
        progress(msg)


def full_sync(g: Gmail, store: Store, query: str = "", limit: int | None = None, progress: Progress | None = None) -> dict:
    start_history = g.profile().get("historyId")
    _say(progress, "listing messages…")
    ids = list(g.list_ids(query=query, limit=limit))
    known = store.known_ids()
    new = [i for i in ids if i not in known]
    gone = known - set(ids) if not query and not limit else set()  # only a complete listing proves a message is gone
    store.delete(gone)
    total = len(new)
    _say(progress, f"{len(ids)} messages; fetching {total} new")
    g.get_many(new, store.upsert, lambda n: _say(progress, f"fetched {n}/{total}"))
    if start_history:
        store.set_meta("history_id", start_history)
    store.set_meta("last_sync", int(time.time()))
    store.set_meta("query", query)
    return {"listed": len(ids), "fetched": total, "removed": len(gone)}


def incremental_sync(g: Gmail, store: Store, progress: Progress | None = None) -> dict:
    start = store.get_meta("history_id")
    if not start:
        return full_sync(g, store, progress=progress)
    try:
        records, newest = g.history(start)
    except HistoryExpired:
        _say(progress, "history expired; doing a full sync")
        return full_sync(g, store, query=store.get_meta("query", "") or "", progress=progress)
    added, deleted, relabel = set(), set(), {}
    for rec in records:
        for x in rec.get("messagesAdded", []):
            added.add(x["message"]["id"])
        for x in rec.get("messagesDeleted", []):
            deleted.add(x["message"]["id"])
        for kind in ("labelsAdded", "labelsRemoved"):
            for x in rec.get(kind, []):
                m = x["message"]
                if kind == "labelsAdded" and TRASH in x.get("labelIds", []):
                    deleted.add(m["id"])
                elif kind == "labelsRemoved" and TRASH in x.get("labelIds", []):
                    added.add(m["id"])  # back from the trash
                else:
                    relabel[m["id"]] = m.get("labelIds")
    added -= deleted
    store.delete(deleted)
    for mid, labels in relabel.items():
        if mid not in added and mid not in deleted and labels is not None:
            store.set_labels([mid], remove=_all_labels(store, mid))
            store.set_labels([mid], add=labels)
    if added:
        _say(progress, f"fetching {len(added)} new or restored messages")
        g.get_many(sorted(added), store.upsert)
    store.set_meta("history_id", newest)
    store.set_meta("last_sync", int(time.time()))
    return {"added": len(added), "removed": len(deleted), "relabelled": len(relabel)}


def _all_labels(store: Store, mid: str) -> list[str]:
    with store.db() as c:
        r = c.execute("SELECT labels FROM messages WHERE id=?", (mid,)).fetchone()
    return r["labels"].split() if r else []


def sync(g: Gmail, store: Store, full: bool = False, query: str = "", limit: int | None = None, progress=None) -> dict:
    if full or not store.get_meta("history_id"):
        return full_sync(g, store, query=query, limit=limit, progress=progress)
    return incremental_sync(g, store, progress=progress)
