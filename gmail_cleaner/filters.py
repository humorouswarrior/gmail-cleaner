"""Filters: find emails in the local cache by any combination of criteria, and act on them.

A filter is a small JSON-friendly spec; every criterion is optional and they are combined with AND:

    from              sender address or display name contains (case-insensitive)
    domain            the sender's domain, or any of its subdomains
    subject           subject contains
    older_than_days   received more than N days ago
    newer_than_days   received within the last N days
    after             received on or after YYYY-MM-DD (UTC, inclusive)
    before            received before YYYY-MM-DD (UTC, exclusive)
    larger_mb         larger than N MB (decimal: 1 MB = 1,000,000 bytes, as everywhere in the app)
    smaller_mb        smaller than N MB
    unread / starred / important / in_inbox / has_unsubscribe / wrote_to
                      true or false (null or absent: either); wrote_to = a sender you've written to
    category          primary, promotions, social, updates or forums (primary = no Gmail category label)
    label_ids         every one of these labels (ids; the caller resolves folder names)
    suggestion        the sender's suggestion: keep, archive, unsubscribe or trash
    ai_category       the sender's AI category (newsletter, marketing, notifications, receipts, social,
                      personal, work, other)

Everything runs as parameterised SQL against the cache: user text is never put into a query string.
Your own sent mail is left out unless the filter asks for it (from = your address).
"""

from __future__ import annotations

import calendar
import json
import re
import time
import uuid
from datetime import datetime

from .store import Store

CATEGORIES = ("primary", "promotions", "social", "updates", "forums")
SUGGESTIONS = ("keep", "archive", "unsubscribe", "trash")
AI_CATEGORIES = ("newsletter", "marketing", "notifications", "receipts", "social", "personal", "work", "other")
TEXT_KEYS = ("from", "domain", "subject")
INT_KEYS = ("older_than_days", "newer_than_days")
FLOAT_KEYS = ("larger_mb", "smaller_mb")
BOOL_KEYS = ("unread", "starred", "important", "in_inbox", "has_unsubscribe", "wrote_to")
DATE_KEYS = ("after", "before")
KEYS = set(TEXT_KEYS + INT_KEYS + FLOAT_KEYS + BOOL_KEYS + DATE_KEYS + ("category", "label_ids", "suggestion", "ai_category"))
SORTS = {
    "date_desc": "date DESC, id",
    "date_asc": "date ASC, id",
    "size_desc": "size DESC, id",
    "size_asc": "size ASC, id",
    "sender": "from_addr ASC, date DESC, id",
}
MAX_LIMIT = 500
LABEL_ID = re.compile(r"^[A-Za-z0-9_\-]{1,100}$")
DAY = 86400


class FilterError(ValueError):
    pass


# ---------- validation ----------


def _bool(key: str, v):
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false", "yes", "no", "1", "0"):
        return v.lower() in ("true", "yes", "1")
    raise FilterError(f"{key} must be true or false")


def _date(key: str, v) -> str:
    if not isinstance(v, str):
        raise FilterError(f"{key} must be a date like 2026-01-31")
    try:
        datetime.strptime(v.strip(), "%Y-%m-%d")
    except ValueError as e:
        raise FilterError(f"{key} must be a date like 2026-01-31") from e
    return v.strip()


def validate(spec: dict | None) -> dict:
    """A clean copy of the spec: unset criteria dropped, values checked and normalised."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise FilterError("a filter must be an object")
    unknown = set(spec) - KEYS
    if unknown:
        raise FilterError(f"unknown filter criteria: {', '.join(sorted(unknown))}")
    out: dict = {}
    for key, v in spec.items():
        if v is None or v == "" or v == []:
            continue
        if key in TEXT_KEYS:
            if not isinstance(v, str):
                raise FilterError(f"{key} must be text")
            v = v.strip()
            if len(v) > 200:
                raise FilterError(f"{key} is too long (200 characters at most)")
            if key == "domain":
                v = v.lower().lstrip("@").strip(".")
            if v:
                out[key] = v
        elif key in INT_KEYS:
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                raise FilterError(f"{key} must be a whole number of days")
            try:
                n = int(v)
            except (TypeError, ValueError) as e:
                raise FilterError(f"{key} must be a whole number of days") from e
            if n < 0 or float(v) != n:
                raise FilterError(f"{key} must be a whole number of days, 0 or more")
            out[key] = n
        elif key in FLOAT_KEYS:
            if isinstance(v, bool):
                raise FilterError(f"{key} must be a number of MB")
            try:
                f = float(v)
            except (TypeError, ValueError) as e:
                raise FilterError(f"{key} must be a number of MB") from e
            if f < 0 or f != f or f == float("inf"):
                raise FilterError(f"{key} must be 0 MB or more")
            out[key] = f
        elif key in BOOL_KEYS:
            b = _bool(key, v)
            if b is not None:
                out[key] = b
        elif key in DATE_KEYS:
            out[key] = _date(key, v)
        elif key == "category":
            if not isinstance(v, str) or v.lower() not in CATEGORIES:
                raise FilterError(f"category must be one of: {', '.join(CATEGORIES)}")
            out[key] = v.lower()
        elif key == "suggestion":
            if not isinstance(v, str) or v.lower() not in SUGGESTIONS:
                raise FilterError(f"suggestion must be one of: {', '.join(SUGGESTIONS)}")
            out[key] = v.lower()
        elif key == "ai_category":
            if not isinstance(v, str) or v.lower() not in AI_CATEGORIES:
                raise FilterError(f"ai_category must be one of: {', '.join(AI_CATEGORIES)}")
            out[key] = v.lower()
        elif key == "label_ids":
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list) or not all(isinstance(x, str) and LABEL_ID.match(x) for x in v):
                raise FilterError("label_ids must be a list of label ids")
            out[key] = sorted(set(v))
    if "after" in out and "before" in out and out["after"] >= out["before"]:
        raise FilterError("after must be earlier than before")
    return out


# ---------- running ----------


def _like(text: str) -> str:
    """A LIKE pattern matching `text` literally anywhere (with ESCAPE '\\')."""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _epoch(day: str) -> int:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d"))


def _sender_set(store: Store, me: str, spec: dict) -> set[str] | None:
    """Senders allowed by the sender-level criteria (suggestion, ai_category), or None if there are none."""
    allowed: set[str] | None = None
    if "suggestion" in spec:
        from .analyze import senders

        s = {r["from_addr"] for r in senders(store, me, min_count=1, limit=10**9) if r["suggestion"] == spec["suggestion"]}
        allowed = s if allowed is None else allowed & s
    if "ai_category" in spec:
        s = {addr for addr, a in store.ai_labels().items() if (a.get("category") or "").lower() == spec["ai_category"]}
        allowed = s if allowed is None else allowed & s
    return allowed


class _Query:
    """Builds the WHERE clause; sender sets go through temporary tables (no parameter limits, no string building)."""

    def __init__(self, conn):
        self.c = conn
        self.where: list[str] = []
        self.args: list = []
        self.temps: list[str] = []

    def add(self, clause: str, *args) -> None:
        self.where.append(clause)
        self.args += args

    def in_set(self, values: set[str], negate: bool = False) -> None:
        name = "f_" + uuid.uuid4().hex[:12]  # generated, never user text
        self.c.execute(f"CREATE TEMP TABLE {name} (addr TEXT PRIMARY KEY)")
        self.c.executemany(f"INSERT OR IGNORE INTO {name} VALUES (?)", [(v,) for v in values])
        self.temps.append(name)
        self.where.append(f"from_addr {'NOT IN' if negate else 'IN'} (SELECT addr FROM temp.{name})")

    def drop(self) -> None:
        for name in self.temps:
            self.c.execute(f"DROP TABLE IF EXISTS temp.{name}")

    def sql(self) -> str:
        return " AND ".join(self.where) if self.where else "1"


def _build(q: _Query, store: Store, me: str, spec: dict) -> None:
    me = (me or "").lower()
    if (spec.get("from") or "").lower() != me:
        q.add("from_addr != ?", me)
    if "from" in spec:
        p = _like(spec["from"].lower())
        q.add("(lower(from_addr) LIKE ? ESCAPE '\\' OR lower(COALESCE(from_name, '')) LIKE ? ESCAPE '\\')", p, p)
    if "domain" in spec:
        d = spec["domain"]  # the domain itself, or any subdomain: "<anything>.<domain>"
        q.add("(domain = ? OR domain LIKE ? ESCAPE '\\')", d, "%." + _like(d)[1:-1])
    if "subject" in spec:
        q.add("lower(COALESCE(subject, '')) LIKE ? ESCAPE '\\'", _like(spec["subject"].lower()))
    now = int(time.time())
    if "older_than_days" in spec:
        q.add("date < ?", now - spec["older_than_days"] * DAY)
    if "newer_than_days" in spec:
        q.add("date >= ?", now - spec["newer_than_days"] * DAY)
    if "after" in spec:
        q.add("date >= ?", _epoch(spec["after"]))
    if "before" in spec:
        q.add("date < ?", _epoch(spec["before"]))
    if "larger_mb" in spec:
        q.add("size > ?", int(spec["larger_mb"] * 1_000_000))
    if "smaller_mb" in spec:
        q.add("size < ?", int(spec["smaller_mb"] * 1_000_000))
    for key, label in (("unread", "UNREAD"), ("starred", "STARRED"), ("important", "IMPORTANT"), ("in_inbox", "INBOX")):
        if key in spec:
            q.add(f"labels {'LIKE' if spec[key] else 'NOT LIKE'} ? ESCAPE '\\'", _like(f" {label} "))
    if "has_unsubscribe" in spec:
        q.add("(unsub_url IS NOT NULL OR unsub_mailto IS NOT NULL)" if spec["has_unsubscribe"] else "(unsub_url IS NULL AND unsub_mailto IS NULL)")
    if "category" in spec:
        if spec["category"] == "primary":
            q.add("labels NOT LIKE ? ESCAPE '\\'", _like(" CATEGORY_"))
        else:
            q.add("labels LIKE ? ESCAPE '\\'", _like(f" CATEGORY_{spec['category'].upper()} "))
    for lid in spec.get("label_ids", []):
        q.add("labels LIKE ? ESCAPE '\\'", _like(f" {lid} "))
    if "wrote_to" in spec:
        q.in_set(store.sent_to(), negate=not spec["wrote_to"])
    allowed = _sender_set(store, me, spec)
    if allowed is not None:
        q.in_set(allowed)


def _category(labels: list[str]) -> str:
    for lab in labels:
        if lab.startswith("CATEGORY_"):
            return lab[len("CATEGORY_") :].lower()
    return "primary"


def gmail_message_url(me: str, thread_id: str | None) -> str:
    from urllib.parse import quote

    return f"https://mail.google.com/mail/?authuser={quote(me or '')}#all/{quote(thread_id or '', safe='')}"


def run(store: Store, me: str, spec: dict | None, sort: str = "date_desc", limit: int = 100, offset: int = 0) -> dict:
    """The emails matching `spec`: {"total", "total_bytes", "rows"} (rows: one page, newest first by default)."""
    spec = validate(spec)
    if sort not in SORTS:
        raise FilterError(f"sort must be one of: {', '.join(SORTS)}")
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    with store.db() as c:
        q = _Query(c)
        try:
            _build(q, store, me, spec)
            where = q.sql()
            total, total_bytes = c.execute(f"SELECT COUNT(*), COALESCE(SUM(size), 0) FROM messages WHERE {where}", q.args).fetchone()
            rows = c.execute(
                f"SELECT id, thread_id, from_addr, from_name, subject, snippet, date, size, labels FROM messages "
                f"WHERE {where} ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?",
                (*q.args, limit, offset),
            ).fetchall()
        finally:
            q.drop()
    out = []
    for r in rows:
        labels = (r["labels"] or "").split()
        out.append(
            {
                "id": r["id"],
                "thread_id": r["thread_id"],
                "from_addr": r["from_addr"],
                "from_name": r["from_name"] or "",
                "subject": r["subject"] or "",
                "snippet": r["snippet"] or "",
                "date": r["date"],
                "size": r["size"],
                "labels": labels,
                "unread": "UNREAD" in labels,
                "starred": "STARRED" in labels,
                "important": "IMPORTANT" in labels,
                "category": _category(labels),
                "gmail_url": gmail_message_url(me, r["thread_id"]),
            }
        )
    return {"total": total, "total_bytes": total_bytes, "rows": out}


def ids(store: Store, me: str, spec: dict | None) -> list[str]:
    """Every matching message id (no page limit): for acting on "all N matching"."""
    spec = validate(spec)
    with store.db() as c:
        q = _Query(c)
        try:
            _build(q, store, me, spec)
            return [r["id"] for r in c.execute(f"SELECT id FROM messages WHERE {q.sql()} ORDER BY date DESC, id", q.args)]
        finally:
            q.drop()


# ---------- the same filter as a Gmail search (for rules) ----------


def _quote(v: str) -> str:
    v = v.replace('"', "").strip()
    return f'"{v}"' if re.search(r"[\s()]", v) else v


def _label_term(name: str) -> str:
    """Gmail's label: search writes spaces and slashes as hyphens."""
    return re.sub(r"[\s/]+", "-", name.strip()).lower()


def to_gmail_query(spec: dict | None, labels: dict[str, str] | None = None) -> tuple[str, list[str]]:
    """(Gmail search, criteria it can't express). Sizes are given in bytes (exact decimal MB)."""
    spec = validate(spec)
    labels = labels or {}
    terms: list[str] = []
    unexpressible: list[str] = []
    if "from" in spec:
        terms.append("from:" + _quote(spec["from"]))
    if "domain" in spec:
        terms.append("from:@" + spec["domain"])
    if "subject" in spec:
        terms.append("subject:" + _quote(spec["subject"]))
    if "older_than_days" in spec:
        terms.append(f"older_than:{spec['older_than_days']}d")
    if "newer_than_days" in spec:
        terms.append(f"newer_than:{spec['newer_than_days']}d")
    if "after" in spec:
        terms.append("after:" + spec["after"].replace("-", "/"))
    if "before" in spec:
        terms.append("before:" + spec["before"].replace("-", "/"))
    if "larger_mb" in spec:
        terms.append(f"larger:{int(spec['larger_mb'] * 1_000_000)}")
    if "smaller_mb" in spec:
        terms.append(f"smaller:{int(spec['smaller_mb'] * 1_000_000)}")
    for key, op in (("unread", "is:unread"), ("starred", "is:starred"), ("important", "is:important"), ("in_inbox", "in:inbox")):
        if key in spec:
            terms.append(op if spec[key] else "-" + op)
    if "category" in spec:
        terms.append("category:" + spec["category"])
    for lid in spec.get("label_ids", []):
        if lid in labels:
            terms.append("label:" + _label_term(labels[lid]))
        elif lid in ("INBOX", "UNREAD", "STARRED", "IMPORTANT", "SENT"):
            terms.append("label:" + lid.lower())
        else:
            unexpressible.append(f"label_ids ({lid})")
    for key in ("has_unsubscribe", "wrote_to", "suggestion", "ai_category"):
        if key in spec:
            unexpressible.append(key)
    return " ".join(terms), unexpressible


# ---------- saved filters ("views") ----------

VIEWS_SCHEMA = "CREATE TABLE IF NOT EXISTS saved_filters (name TEXT PRIMARY KEY, spec TEXT NOT NULL, created REAL)"


def save_view(store: Store, name: str, spec: dict | None) -> dict:
    name = (name or "").strip()
    if not name or len(name) > 100:
        raise FilterError("give the view a name (100 characters at most)")
    clean = validate(spec)
    with store.db() as c:
        c.execute(VIEWS_SCHEMA)
        c.execute("INSERT OR REPLACE INTO saved_filters VALUES (?, ?, ?)", (name, json.dumps(clean, sort_keys=True), time.time()))
    return {"name": name, "spec": clean}


def views(store: Store) -> list[dict]:
    with store.db() as c:
        c.execute(VIEWS_SCHEMA)
        rows = c.execute("SELECT name, spec, created FROM saved_filters ORDER BY lower(name)").fetchall()
    return [{"name": r["name"], "spec": json.loads(r["spec"]), "created": r["created"]} for r in rows]


def delete_view(store: Store, name: str) -> bool:
    with store.db() as c:
        c.execute(VIEWS_SCHEMA)
        return c.execute("DELETE FROM saved_filters WHERE name = ?", ((name or "").strip(),)).rowcount > 0
