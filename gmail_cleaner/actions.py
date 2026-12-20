"""Cleaning actions: plan (what would happen), apply, log, undo.

Guardrails, enforced here so the CLI and the web app behave the same:
  * starred messages, messages Gmail marked important, protected senders, your own sent mail (and people you write
    to, if that preference is on) are left alone unless included (`include={...}`); every category can be included.
    `force` is the older spelling for protected + sent + people; it never includes starred mail;
  * nothing is deleted permanently: "trash" moves to Gmail's Trash (recoverable for 30 days);
  * every change is logged with what's needed to undo it.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from .gmail import IMPORTANT, INBOX, STARRED, UNREAD, Gmail
from .store import Store

KINDS = {
    "archive": "remove from the inbox (kept in All Mail)",
    "read": "mark as read",
    "trash": "move to Trash (recoverable for 30 days)",
    "label": "add a label",
    "move": "move to a folder (from the inbox, another folder, or all mail)",
    "unread": "mark as unread",
    "star": "add a star",
    "unstar": "remove the star",
    "important": "mark as important",
    "unimportant": "mark as not important",
    "unlabel": "remove a label (the label itself is kept)",
}
# harmless changes (nothing leaves a folder or the inbox): they apply to starred and important mail too
GENTLE = ("label", "unread", "star", "unstar", "important", "unimportant", "unlabel")
# the conditions on a message's labels that make a kind worth doing (the rest would change nothing)
NEEDS = {
    "read": (UNREAD, True),
    "unread": (UNREAD, False),
    "star": (STARRED, False),
    "unstar": (STARRED, True),
    "important": (IMPORTANT, False),
    "unimportant": (IMPORTANT, True),
}
DAY = 86400


def guarded_people(store: Store) -> set[str]:
    """The addresses you've written to, if the "protect people I write to" preference is on (off by default:
    the user found holding back everyone they had ever emailed more in the way than helpful)."""
    on = os.environ.get("GMAIL_CLEANER_PROTECT_PEOPLE") or store.get_meta("protect_people", "0")
    return store.sent_to() if on == "1" else set()


class ActionError(Exception):
    pass


# The categories a plan leaves alone, in display order, and the include value that brings each one in.
INCLUDE_KEYS = {
    "starred": "starred",
    "important": "important",
    "protected": "protected",
    "people you write to": "people",
    "your own sent mail": "sent",
}
VALID_INCLUDES = set(INCLUDE_KEYS.values())


def includes(include=None, include_important: bool = False, force: bool = False) -> set[str]:
    """The categories to include anyway. include_important and force are the older spellings: force means
    protected senders, your own sent mail and people you write to; it never means starred (that needs
    include={"starred"} explicitly)."""
    inc = {str(x) for x in (include or ())}
    unknown = inc - VALID_INCLUDES
    if unknown:
        raise ActionError(f"can't include {', '.join(sorted(unknown))} (choose from {', '.join(sorted(VALID_INCLUDES))})")
    if include_important:
        inc.add("important")
    if force:
        inc |= {"protected", "sent", "people"}
    return inc


@dataclass
class Plan:
    kind: str
    senders: list[str]
    ids: list[str]
    skipped: dict = field(default_factory=dict)
    refused: dict = field(default_factory=dict)  # sender -> reason
    label: str | None = None
    source: str = "INBOX"  # for a move: INBOX, a folder's label id, or ALL (all mail)
    skipped_ids: dict = field(default_factory=dict)  # reason -> ids left alone (for the "left alone" panel)
    target: str = ""  # how the plan was made, in words, for search / filter / selection plans
    label_id: str | None = None  # for unlabel: the label's id (resolved by the caller from its name)

    def skip(self, reason: str, mid: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        self.skipped_ids.setdefault(reason, []).append(mid)

    def describe(self) -> str:
        what = KINDS[self.kind] + (f' "{self.label}"' if self.label else "")
        if self.kind == "move":
            what = f'move to "{self.label}" from ' + {"INBOX": "the inbox", ALL_MAIL: "all mail (out of every other folder)"}.get(
                self.source, f"folder {self.source}"
            )
        n, k = len(self.ids), len(self.senders) - len(self.refused)
        msgs = f"{n:,} message{'' if n == 1 else 's'}"
        if self.target:  # a search, a filter or a selection: the sender count would be misleading
            s = f"{msgs} {self.target}: {what}"
        else:
            s = f"{msgs} from {k} sender{'' if k == 1 else 's'}: {what}"
        notes = [f"{n} {why} skipped" for why, n in self.skipped.items() if n]
        notes += [f"{a}: {why}" for a, why in self.refused.items()]
        return s + ("; " + "; ".join(notes) if notes else "")

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "senders": self.senders,
            "count": len(self.ids),
            "skipped": self.skipped,
            "refused": self.refused,
            "label": self.label,
            "source": self.source,
            "target": self.target,
            "description": self.describe(),
            "label_id": self.label_id,
            "includable": [k for k in INCLUDE_KEYS if self.skipped.get(k)],
            "include_keys": dict(INCLUDE_KEYS),
        }


ALL_MAIL = "ALL"  # a move's source meaning "wherever the mail is now"


def _source_where(kind: str, source: str) -> str:
    """SQL condition picking the messages a move takes from its source (the inbox, a folder, or all mail)."""
    if kind != "move" or source == ALL_MAIL:
        return ""
    return f" AND labels LIKE '% {source} %'"


def plan(
    store: Store,
    kind: str,
    senders: list[str],
    *,
    older_than_days: int = 0,
    inbox_only: bool = False,
    include_important: bool = False,
    force: bool = False,
    label: str | None = None,
    source: str = INBOX,
    include=None,
    label_id: str | None = None,
) -> Plan:
    inc = includes(include, include_important, force)
    _check(kind, label, label_id)
    wrote_to, protected = guarded_people(store), store.protected()
    p = Plan(kind, [s.lower() for s in senders], [], {"starred": 0, "important": 0}, {}, label, source, label_id=label_id)
    for sender in p.senders:
        held = (sender in protected and "protected" not in inc) or (sender in wrote_to and "people" not in inc and sender not in protected)
        if held:
            p.refused[sender] = (
                "protected sender (use force to override)" if sender in protected else "you have written to this address (use force to override)"
            )
            reason = "protected" if sender in protected else "people you write to"
            ids = store.message_ids(sender)
            p.skipped_ids.setdefault(reason, []).extend(ids)
            p.skipped[reason] = p.skipped.get(reason, 0) + len(ids)
            continue
        where, args = "", ()
        if older_than_days:
            where += " AND date < ?"
            args += (int(time.time()) - older_than_days * DAY,)
        if inbox_only or kind == "archive":
            where += " AND labels LIKE '% INBOX %'"
        where += _source_where(kind, source)
        if kind in NEEDS:
            lab, present = NEEDS[kind]
            where += f" AND labels {'' if present else 'NOT '}LIKE '% {lab} %'"
        elif kind == "unlabel":
            where += " AND labels LIKE ?"
            args += (f"% {label_id} %",)
        with store.db() as c:
            rows = c.execute(f"SELECT id, labels FROM messages WHERE from_addr=? {where}", (sender, *args)).fetchall()
        _keep_safe(p, rows, kind, include=inc)
    return p


def _keep_safe(p: Plan, rows, kind: str, include_important: bool = False, include=None) -> None:
    """Add rows' ids to the plan, except starred and important mail unless they're included. Filing into a
    folder without leaving the inbox (label) is harmless, so it applies to everything."""
    inc = includes(include, include_important)
    for r in rows:
        labels = r["labels"]
        if kind not in GENTLE and f" {STARRED} " in labels and "starred" not in inc:
            p.skip("starred", r["id"])
        elif kind not in GENTLE and f" {IMPORTANT} " in labels and "important" not in inc:
            p.skip("important", r["id"])
        else:
            p.ids.append(r["id"])


def _screen(p: Plan, rows, kind: str, source: str, inc: set[str], store: Store) -> None:
    """The guardrails for message-level targets (a search, a filter, a selection): skip what the action wouldn't
    change anyway, then your own sent mail, protected senders and people you write to (unless forced), then
    starred and important mail."""
    wrote_to, protected = guarded_people(store), store.protected()
    safe = []
    for r in rows:
        if kind in NEEDS and (f" {NEEDS[kind][0]} " in r["labels"]) != NEEDS[kind][1]:
            continue
        if kind == "archive" and " INBOX " not in r["labels"]:
            continue
        if kind == "unlabel" and f" {p.label_id} " not in r["labels"]:
            continue
        if kind == "move" and source != ALL_MAIL and f" {source} " not in r["labels"]:
            continue
        if " SENT " in r["labels"] and "sent" not in inc:
            p.skip("your own sent mail", r["id"])
        elif r["from_addr"] in protected and "protected" not in inc:
            p.skip("protected", r["id"])
        elif r["from_addr"] in wrote_to and "people" not in inc:
            p.skip("people you write to", r["id"])
        else:
            safe.append(r)
    _keep_safe(p, safe, kind, include=inc)


def _rows_for(store: Store, ids: list[str]) -> list:
    rows = []
    with store.db() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            rows += c.execute(f"SELECT id, labels, from_addr FROM messages WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    return rows


def _is_user_label(label_id: str) -> bool:
    return label_id.startswith("Label_") or not label_id.isupper()


def _check(kind: str, label: str | None, label_id: str | None = None) -> None:
    if kind not in KINDS:
        raise ActionError(f"unknown action {kind!r} (choose from {', '.join(KINDS)})")
    if kind in ("label", "move", "unlabel") and not (label or "").strip():
        raise ActionError("give a folder (label) name")
    if kind == "unlabel":
        if not label_id:
            raise ActionError(f"no label called {label!r}")
        if not _is_user_label(label_id):  # INBOX, STARRED, IMPORTANT… have their own actions (archive, unstar, unimportant)
            raise ActionError(f"{label!r} isn't one of your labels")


def plan_ids(
    store: Store,
    kind: str,
    ids: list[str],
    *,
    include_important: bool = False,
    force: bool = False,
    label: str | None = None,
    source: str = INBOX,
    target: str | None = None,
    include=None,
    label_id: str | None = None,
) -> Plan:
    """A plan for chosen messages (a selection, or what a filter matched), through the same guardrails."""
    inc = includes(include, include_important, force)
    _check(kind, label, label_id)
    ids = list(dict.fromkeys(str(i) for i in ids))
    if not ids:
        raise ActionError("choose at least one email")
    n = len(ids)
    p = Plan(kind, [], [], {}, {}, label, source, target=target or f"selected ({n:,} chosen)", label_id=label_id)
    p.senders = sorted({r["from_addr"] for r in _rows_for(store, ids)})
    _screen(p, _rows_for(store, ids), kind, source, inc, store)
    return p


def plan_filter(store: Store, me: str, kind: str, spec: dict, **kw) -> Plan:
    """A plan for every email a filter (filters.py) matches."""
    from . import filters

    ids = filters.ids(store, me, filters.validate(spec))
    if not ids:
        raise ActionError("the filter matches no emails")
    return plan_ids(store, kind, ids, target="matching the filter", **kw)


def senders_in_domain(store: Store, domain: str) -> list[str]:
    domain = domain.lower().lstrip("@")
    with store.db() as c:
        return [r["from_addr"] for r in c.execute("SELECT DISTINCT from_addr FROM messages WHERE domain=? OR domain LIKE ?", (domain, "%." + domain))]


def plan_query(
    g: Gmail,
    store: Store,
    kind: str,
    query: str,
    *,
    include_important: bool = False,
    force: bool = False,
    label: str | None = None,
    limit: int = 20000,
    source: str = INBOX,
    include=None,
    label_id: str | None = None,
) -> Plan:
    """A plan for every message a Gmail search finds (e.g. "older_than:2y category:promotions")."""
    inc = includes(include, include_important, force)
    _check(kind, label, label_id)
    if not query.strip():
        raise ActionError("give a Gmail search")
    ids = list(g.list_ids(query=query, limit=limit))
    missing = [i for i in ids if i not in store.known_ids()]
    if missing:
        g.get_many(missing, store.upsert)
    p = Plan(
        kind,
        [f"search: {query}"],
        [],
        {"starred": 0, "important": 0, "people you write to": 0, "protected": 0, "your own sent mail": 0},
        {},
        label,
        source,
        target=f"matching the search '{query}'",
        label_id=label_id,
    )
    _screen(p, _rows_for(store, ids), kind, source, inc, store)
    return p


def apply(g: Gmail, store: Store, p: Plan) -> dict:
    if not p.ids:
        return {"action_id": None, "changed": 0, "description": p.describe()}
    snapshot = store.snapshot(p.ids)  # before the change: trash takes the mail out of the cache
    if p.kind == "archive":
        g.batch_modify(p.ids, remove=[INBOX])
        store.set_labels(p.ids, remove=[INBOX])
        undo = {"add": [INBOX]}
    elif p.kind == "read":
        g.batch_modify(p.ids, remove=[UNREAD])
        store.set_labels(p.ids, remove=[UNREAD])
        undo = {"add": [UNREAD]}
    elif p.kind == "unread":
        g.batch_modify(p.ids, add=[UNREAD])
        store.set_labels(p.ids, add=[UNREAD])
        undo = {"remove": [UNREAD]}
    elif p.kind == "star":
        g.batch_modify(p.ids, add=[STARRED])
        store.set_labels(p.ids, add=[STARRED])
        undo = {"remove": [STARRED]}
    elif p.kind == "unstar":
        g.batch_modify(p.ids, remove=[STARRED])
        store.set_labels(p.ids, remove=[STARRED])
        undo = {"add": [STARRED]}
    elif p.kind == "important":
        g.batch_modify(p.ids, add=[IMPORTANT])
        store.set_labels(p.ids, add=[IMPORTANT])
        undo = {"remove": [IMPORTANT]}
    elif p.kind == "unimportant":
        g.batch_modify(p.ids, remove=[IMPORTANT])
        store.set_labels(p.ids, remove=[IMPORTANT])
        undo = {"add": [IMPORTANT]}
    elif p.kind == "unlabel":  # the label stays; only these emails lose it
        g.batch_modify(p.ids, remove=[p.label_id])
        store.set_labels(p.ids, remove=[p.label_id])
        undo = {"add": [p.label_id]}
    elif p.kind == "label":
        lid = g.ensure_label(p.label)
        g.batch_modify(p.ids, add=[lid])
        store.set_labels(p.ids, add=[lid])
        undo = {"remove": [lid]}
    elif p.kind == "move":
        undo = _move(g, store, p)
    elif p.kind == "trash":
        g.trash(p.ids)
        store.delete(p.ids)  # the cache mirrors mail outside Trash
        undo = {"untrash": True}
    meta = {
        "label": p.label,
        "source": p.source if p.kind == "move" else None,
        "target": p.target or None,
        "senders": [s for s in p.senders if not s.startswith("search: ")][:50],
        "skipped": {k: v for k, v in p.skipped.items() if v},
        "refused": p.refused,
    }
    aid = store.log_action(p.kind, ", ".join(p.senders), p.describe(), p.ids, undo, meta=meta, snapshot=snapshot)
    return {"action_id": aid, "changed": len(p.ids), "description": p.describe()}


def _is_folder(label_id: str) -> bool:
    return label_id == INBOX or label_id.startswith("Label_") or not label_id.isupper()


def _move(g: Gmail, store: Store, p: Plan) -> dict:
    """Move p.ids into folder p.label from p.source (INBOX, a folder id, or ALL: out of every other folder).
    Returns the undo record: per group of messages, the labels to restore and to take off again."""
    target = g.ensure_label(p.label)
    with store.db() as c:
        current = {
            r["id"]: r["labels"].split()
            for i in range(0, len(p.ids), 500)
            for r in c.execute(f"SELECT id, labels FROM messages WHERE id IN ({','.join('?' * len(p.ids[i : i + 500]))})", p.ids[i : i + 500])
        }
    groups: dict[tuple, list[str]] = {}
    for mid in p.ids:
        labels = current.get(mid, [])
        if p.source == ALL_MAIL:  # leaves every folder (and the inbox) except the target
            removed = sorted(lab for lab in labels if _is_folder(lab) and lab != target)
        else:
            removed = [p.source] if p.source in labels and p.source != target else []
        had_target = target in labels
        groups.setdefault((tuple(removed), had_target), []).append(mid)
    undo_groups = []
    for (removed, had_target), ids in groups.items():
        g.batch_modify(ids, add=[target], remove=list(removed))
        store.set_labels(ids, add=[target], remove=list(removed))
        undo_groups.append({"ids": ids, "add": list(removed), "remove": [] if had_target else [target]})
    return {"groups": undo_groups}


def undo(g: Gmail, store: Store, aid: int) -> dict:
    a = store.action(aid)
    if not a:
        raise ActionError(f"no action {aid}")
    if a["undone_at"]:
        raise ActionError("already undone")
    u, ids = a["undo"], a["message_ids"]
    if not u:
        raise ActionError(f"a {a['kind']} can't be undone")
    if u.get("untrash"):
        g.trash(ids, untrash=True)
        g.get_many(ids, store.upsert)
    elif u.get("retrash"):  # undoing a restore from the Trash: back they go
        g.trash(ids)
        store.delete(ids)
    elif u.get("filter_id"):
        g.delete_filter(u["filter_id"])
    elif u.get("groups"):  # a move: each message gets back exactly the folders it had
        for grp in u["groups"]:
            g.batch_modify(grp["ids"], add=grp["add"], remove=grp["remove"])
            store.set_labels(grp["ids"], add=grp["add"], remove=grp["remove"])
    else:
        g.batch_modify(ids, add=u.get("add", []), remove=u.get("remove", []))
        store.set_labels(ids, add=u.get("add", []), remove=u.get("remove", []))
    store.mark_undone(aid)
    return {"undone": aid, "messages": len(ids)}


def make_filter(g: Gmail, store: Store, sender: str, *, label: str | None = None, mark_read: bool = False) -> dict:
    """From now on, mail from `sender` skips the inbox (optionally labelled and marked read)."""
    remove = [INBOX] + ([UNREAD] if mark_read else [])
    add = [g.ensure_label(label)] if label else []
    f = g.create_filter(sender, add=add, remove=remove)
    detail = f"future mail from {sender} skips the inbox" + (f', labelled "{label}"' if label else "")
    aid = store.log_action("filter", sender, detail, [], {"filter_id": f.get("id")})
    return {"action_id": aid, "filter_id": f.get("id"), "description": detail}


def public_url(url: str) -> bool:
    """True if every address the URL's host resolves to is on the public internet. The URL comes from an email
    header, which anyone can write: without this, an email could make "unsubscribe" send a request to your
    router or another machine on your network."""
    host = urlsplit(url).hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


def unsubscribe(store: Store, sender: str, allow_http=None) -> dict:
    """RFC 8058 one-click unsubscribe when the sender supports it; otherwise the link or address to use.
    allow_http (url -> bool), when given, decides which non-public or plain-http links may be used (the hosted
    demo allows only its own fake server); without it the GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE test/demo switch does."""
    with store.db() as c:
        r = c.execute(
            "SELECT unsub_url, unsub_mailto, one_click FROM messages WHERE from_addr=? AND (unsub_url IS NOT NULL OR "
            "unsub_mailto IS NOT NULL) ORDER BY one_click DESC, date DESC LIMIT 1",
            (sender.lower(),),
        ).fetchone()
    if not r:
        raise ActionError(f"{sender} doesn't offer an unsubscribe link")
    url, mailto, one_click = r["unsub_url"], r["unsub_mailto"], r["one_click"]
    if allow_http is not None:
        allowed = bool(url) and bool(allow_http(url))
    else:
        allowed = os.environ.get("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE") == "1"  # tests and demo only
    if url and one_click and ((url.startswith("https://") and public_url(url)) or allowed):
        try:
            resp = requests.post(url, data={"List-Unsubscribe": "One-Click"}, timeout=15, allow_redirects=False)
            ok = resp.status_code < 400
        except requests.RequestException as e:
            ok, resp = False, e
        detail = f"one-click unsubscribe from {sender}: " + ("done" if ok else f"failed ({resp})")
        store.log_action("unsubscribe", sender, detail, [], None)
        return {"method": "one-click", "ok": ok, "description": detail, "url": None if ok else url}
    if url and not url.startswith("https://") and not allowed:
        url = None  # never send someone to an unencrypted unsubscribe page
    # no one-click: the user opens the page, or sends the email, themselves
    store.log_action("unsubscribe", sender, f"unsubscribe link shown for {sender}", [], None)
    return {
        "method": "link" if url else "mailto",
        "ok": None,
        "url": url,
        "mailto": mailto,
        "description": "open the link to unsubscribe" if url else "send the unsubscribe email",
    }
