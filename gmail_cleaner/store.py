"""Local SQLite cache of message *metadata* (never bodies or attachments), the action log, and AI labels.

One database per account, in DATA_DIR (default ~/.local/share/gmail-cleaner), created with mode 600.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from email.utils import getaddresses, parseaddr

DATA_DIR = os.path.expanduser(os.environ.get("GMAIL_CLEANER_DATA", "~/.local/share/gmail-cleaner"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT,
    from_addr TEXT NOT NULL,       -- lower-cased address
    from_name TEXT,
    domain TEXT,
    subject TEXT,
    snippet TEXT,
    date INTEGER,                  -- epoch seconds (Gmail's internalDate)
    size INTEGER,
    labels TEXT,                   -- space-separated label ids, padded: ' INBOX UNREAD '
    unsub_url TEXT,                -- https link from List-Unsubscribe
    unsub_mailto TEXT,
    one_click INTEGER DEFAULT 0    -- List-Unsubscribe-Post: List-Unsubscribe=One-Click (RFC 8058)
);
CREATE INDEX IF NOT EXISTS messages_from ON messages(from_addr);
CREATE TABLE IF NOT EXISTS sent_to (addr TEXT PRIMARY KEY, n INTEGER);   -- people you have written to
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL, kind TEXT, target TEXT, detail TEXT,
    message_ids TEXT,              -- JSON list
    undo TEXT,                     -- JSON: how to reverse it, or null
    undone_at REAL
);
CREATE TABLE IF NOT EXISTS ai_labels (
    sender TEXT PRIMARY KEY, category TEXT, suggestion TEXT, summary TEXT, model TEXT, at REAL
);
CREATE TABLE IF NOT EXISTS protected (sender TEXT PRIMARY KEY, at REAL);
-- what each action touched, copied when it ran: trashed mail leaves the cache, but its history must not
CREATE TABLE IF NOT EXISTS action_messages (
    action_id INTEGER, id TEXT, from_addr TEXT, from_name TEXT, subject TEXT, date INTEGER, size INTEGER, thread_id TEXT
);
CREATE INDEX IF NOT EXISTS action_messages_action ON action_messages(action_id);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match TEXT NOT NULL,           -- sender | domain | query
    pattern TEXT NOT NULL,
    folder TEXT,                   -- label name, nested with "/" (e.g. Shopping/Amazon); null = no label
    skip_inbox INTEGER DEFAULT 1,
    mark_read INTEGER DEFAULT 0,
    retention_days INTEGER,        -- clean the folder's mail older than this
    retention_action TEXT,         -- archive | trash
    filter_id TEXT,                -- the Gmail filter that files new mail
    created REAL
);
"""


def split_address(header: str) -> tuple[str, str, str]:
    """'Shop <News@Shop.com>' -> ('Shop', 'news@shop.com', 'shop.com')."""
    name, addr = parseaddr(header or "")
    addr = addr.strip().lower()
    return name.strip().strip('"'), addr, addr.rsplit("@", 1)[-1] if "@" in addr else ""


def parse_list_unsubscribe(value: str) -> tuple[str | None, str | None]:
    """List-Unsubscribe: <https://...>, <mailto:...>  ->  (web url, mailto). Plain-http links are kept for
    display; the unsubscribe action only ever posts to https (actions.unsubscribe)."""
    url = mailto = None
    for part in (value or "").split(","):
        p = part.strip().strip("<>").strip()
        if p.lower().startswith(("https://", "http://")) and not url:
            url = p
        elif p.lower().startswith("mailto:") and not mailto:
            mailto = p
    return url, mailto


class Store:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        new = not os.path.exists(path)
        self._local = threading.local()
        with self.db() as c:
            c.executescript(SCHEMA)
            if "meta" not in {r[1] for r in c.execute("PRAGMA table_info(actions)")}:  # databases from before history details
                c.execute("ALTER TABLE actions ADD COLUMN meta TEXT")
        if new:
            os.chmod(path, 0o600)

    @classmethod
    def for_account(cls, email: str) -> Store:
        safe = "".join(ch if ch.isalnum() or ch in "._-@" else "_" for ch in email.lower())
        return cls(os.path.join(DATA_DIR, f"{safe}.sqlite3"))

    @contextmanager
    def db(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise

    def checkpoint(self) -> None:
        """Fold the write-ahead log into the main file (before copying or backing it up)."""
        with self.db() as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # ---- meta ----
    def get_meta(self, k: str, default: str | None = None) -> str | None:
        with self.db() as c:
            r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def set_meta(self, k: str, v) -> None:
        with self.db() as c:
            c.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))

    # ---- messages ----
    def upsert(self, msg: dict) -> None:
        """Store one message from Gmail's messages.get(format=metadata)."""
        h = {x["name"].lower(): x["value"] for x in msg.get("payload", {}).get("headers", [])}
        name, addr, domain = split_address(h.get("from", ""))
        url, mailto = parse_list_unsubscribe(h.get("list-unsubscribe", ""))
        one_click = "one-click" in h.get("list-unsubscribe-post", "").lower()
        labels = msg.get("labelIds", [])
        with self.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    msg["id"],
                    msg.get("threadId"),
                    addr or "(unknown)",
                    name,
                    domain,
                    h.get("subject", ""),
                    msg.get("snippet", ""),
                    int(msg.get("internalDate", 0)) // 1000,
                    int(msg.get("sizeEstimate", 0)),
                    " " + " ".join(labels) + " ",
                    url,
                    mailto,
                    int(one_click),
                ),
            )
            if "SENT" in labels:  # remember who you write to: their mail is protected by default
                for _, to in getaddresses([h.get("to", ""), h.get("cc", "")]):
                    if to:
                        c.execute("INSERT INTO sent_to VALUES (?,1) ON CONFLICT(addr) DO UPDATE SET n=n+1", (to.lower(),))

    def delete(self, ids) -> None:
        with self.db() as c:
            c.executemany("DELETE FROM messages WHERE id=?", [(i,) for i in ids])

    def set_labels(self, ids, add=(), remove=()) -> None:
        with self.db() as c:
            for i in ids:
                r = c.execute("SELECT labels FROM messages WHERE id=?", (i,)).fetchone()
                if not r:
                    continue
                cur = [x for x in r["labels"].split() if x not in remove]
                cur += [x for x in add if x not in cur]
                c.execute("UPDATE messages SET labels=? WHERE id=?", (" " + " ".join(cur) + " ", i))

    def known_ids(self) -> set[str]:
        with self.db() as c:
            return {r["id"] for r in c.execute("SELECT id FROM messages")}

    def count(self) -> int:
        with self.db() as c:
            return c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def message_ids(self, sender: str, where: str = "", args: tuple = ()) -> list[str]:
        with self.db() as c:
            return [r["id"] for r in c.execute(f"SELECT id FROM messages WHERE from_addr=? {where}", (sender, *args))]

    def messages_of(self, sender: str, limit: int = 20) -> list[dict]:
        with self.db() as c:
            rows = c.execute(
                "SELECT id, thread_id, subject, snippet, date, size, labels FROM messages WHERE from_addr=? ORDER BY date DESC LIMIT ?",
                (sender, limit),
            )
            return [dict(r) | {"labels": r["labels"].split()} for r in rows]

    # ---- people you write to, protected senders ----
    def sent_to(self) -> set[str]:
        with self.db() as c:
            return {r["addr"] for r in c.execute("SELECT addr FROM sent_to")}

    def protected(self) -> set[str]:
        with self.db() as c:
            return {r["sender"] for r in c.execute("SELECT sender FROM protected")}

    def protect(self, sender: str, on: bool = True) -> None:
        with self.db() as c:
            if on:
                c.execute("INSERT OR REPLACE INTO protected VALUES (?,?)", (sender.lower(), time.time()))
            else:
                c.execute("DELETE FROM protected WHERE sender=?", (sender.lower(),))

    # ---- AI labels ----
    def set_ai(self, sender: str, category: str, suggestion: str, summary: str, model: str) -> None:
        with self.db() as c:
            c.execute(
                "INSERT OR REPLACE INTO ai_labels VALUES (?,?,?,?,?,?)",
                (sender, category, suggestion, summary, model, time.time()),
            )

    def ai_labels(self) -> dict[str, dict]:
        with self.db() as c:
            return {r["sender"]: dict(r) for r in c.execute("SELECT * FROM ai_labels")}

    # ---- rules ----
    def add_rule(
        self,
        match: str,
        pattern: str,
        folder: str | None,
        skip_inbox: bool,
        mark_read: bool,
        retention_days: int | None,
        retention_action: str | None,
        filter_id: str | None,
    ) -> int:
        with self.db() as c:
            return c.execute(
                "INSERT INTO rules (match, pattern, folder, skip_inbox, mark_read, retention_days, retention_action, "
                "filter_id, created) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    match,
                    pattern.lower() if match != "query" else pattern,
                    folder,
                    int(skip_inbox),
                    int(mark_read),
                    retention_days,
                    retention_action,
                    filter_id,
                    time.time(),
                ),
            ).lastrowid

    def rules(self) -> list[dict]:
        with self.db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM rules ORDER BY id")]

    def rule(self, rid: int) -> dict | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM rules WHERE id=?", (rid,)).fetchone()
        return dict(r) if r else None

    def delete_rule(self, rid: int) -> None:
        with self.db() as c:
            c.execute("DELETE FROM rules WHERE id=?", (rid,))

    def label_counts(self) -> dict[str, dict]:
        """label id -> {total, unread} from the cache."""
        out: dict[str, dict] = {}
        with self.db() as c:
            for r in c.execute("SELECT labels FROM messages"):
                labels = r["labels"].split()
                unread = "UNREAD" in labels
                for lab in labels:
                    d = out.setdefault(lab, {"total": 0, "unread": 0})
                    d["total"] += 1
                    d["unread"] += unread
        return out

    # ---- action log ----
    SNAPSHOT_MAX = 500

    def snapshot(self, ids: list[str]) -> list[dict]:
        """The affected emails' headers, copied before an action (up to 500), for the history."""
        ids = list(ids)[: self.SNAPSHOT_MAX]
        out = []
        with self.db() as c:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                out += [
                    dict(r)
                    for r in c.execute(
                        f"SELECT id, from_addr, from_name, subject, date, size, thread_id FROM messages WHERE id IN ({','.join('?' * len(chunk))})",
                        chunk,
                    )
                ]
        return out

    def log_action(self, kind: str, target: str, detail: str, ids: list[str], undo: dict | None, meta: dict | None = None, snapshot=None) -> int:
        with self.db() as c:
            cur = c.execute(
                "INSERT INTO actions (at, kind, target, detail, message_ids, undo, meta) VALUES (?,?,?,?,?,?,?)",
                (time.time(), kind, target, detail, json.dumps(ids), json.dumps(undo) if undo else None, json.dumps(meta) if meta else None),
            )
            aid = cur.lastrowid
            snap = snapshot if snapshot is not None else (self.snapshot(ids) if ids else [])
            c.executemany(
                "INSERT INTO action_messages VALUES (?,?,?,?,?,?,?,?)",
                [(aid, m["id"], m["from_addr"], m["from_name"], m["subject"], m["date"], m["size"], m["thread_id"]) for m in snap],
            )
            return aid

    def action_detail(self, aid: int) -> dict | None:
        """One action with everything about it: what, where, how many, skipped and why, status, and its emails."""
        a = self.action(aid)
        if not a:
            return None
        with self.db() as c:
            msgs = [
                dict(r)
                for r in c.execute(
                    "SELECT id, from_addr, from_name, subject, date, size, thread_id FROM action_messages WHERE action_id=? ORDER BY date DESC",
                    (aid,),
                )
            ]
        count = len(a["message_ids"])
        return {
            "id": a["id"],
            "at": a["at"],
            "kind": a["kind"],
            "target": a["target"],
            "detail": a["detail"],
            "count": count,
            "meta": a.get("meta") or {},
            "undoable": bool(a["undo"]) and not a["undone_at"],
            "undone_at": a["undone_at"],
            "messages": msgs,
            "messages_shown": len(msgs),
            "messages_total": count,
        }

    def actions(self, limit: int = 50) -> list[dict]:
        with self.db() as c:
            rows = c.execute("SELECT * FROM actions ORDER BY id DESC LIMIT ?", (limit,))
            out = []
            for r in rows:
                d = dict(r)
                d["count"] = len(json.loads(d.pop("message_ids") or "[]"))
                d["undoable"] = bool(d.pop("undo")) and not d["undone_at"]
                d["meta"] = json.loads(d["meta"]) if d.get("meta") else {}
                out.append(d)
            return out

    def action(self, aid: int) -> dict | None:
        with self.db() as c:
            r = c.execute("SELECT * FROM actions WHERE id=?", (aid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["message_ids"] = json.loads(d["message_ids"] or "[]")
        d["undo"] = json.loads(d["undo"]) if d["undo"] else None
        d["meta"] = json.loads(d["meta"]) if d.get("meta") else {}
        return d

    def mark_undone(self, aid: int) -> None:
        with self.db() as c:
            c.execute("UPDATE actions SET undone_at=? WHERE id=?", (time.time(), aid))
