"""A fake Gmail: an in-memory mailbox behind the parts of the Gmail REST API the cleaner uses.

Used by the tests and by `gmail-cleaner demo`, so everything can be tried and checked without a Google
account. Endpoints follow https://developers.google.com/gmail/api/reference/rest (messages list/get/
batchModify/trash/untrash, history, labels, settings/filters, profile), plus a one-click unsubscribe
endpoint that the synthetic newsletters point at.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ME = "you@example.com"
DAY = 86400


class Mailbox:
    def __init__(self):
        self.lock = threading.RLock()
        self.messages: dict[str, dict] = {}
        self.labels = {
            lid: {"id": lid, "name": lid, "type": "system"}
            for lid in (
                "INBOX",
                "UNREAD",
                "STARRED",
                "IMPORTANT",
                "SENT",
                "TRASH",
                "SPAM",
                "CATEGORY_PROMOTIONS",
                "CATEGORY_SOCIAL",
                "CATEGORY_UPDATES",
            )
        }
        self.filters: dict[str, dict] = {}
        self.history: list[tuple[int, dict]] = []
        self.history_id = 1000
        self.min_history = 1000  # ids older than this are "expired"
        self.unsubscribed: list[str] = []
        self.seq = 0

    def clone(self) -> Mailbox:
        """An independent copy (the lock isn't copied)."""
        import copy

        with self.lock:
            twin = Mailbox()
            for k, v in self.__dict__.items():
                if k != "lock":
                    setattr(twin, k, copy.deepcopy(v))
        return twin

    def _record(self, **change) -> None:
        self.history_id += 1
        self.history.append((self.history_id, {"id": str(self.history_id), **change}))

    def add(
        self,
        sender: str,
        subject: str,
        *,
        name: str = "",
        date: float | None = None,
        size: int = 8000,
        labels=("INBOX",),
        snippet: str = "",
        unsub: str | None = None,
        one_click: bool = True,
        to: str = ME,
        record: bool = True,
    ) -> str:
        with self.lock:
            self.seq += 1
            mid = f"m{self.seq:06x}"
            headers = [
                {"name": "From", "value": f'"{name}" <{sender}>' if name else sender},
                {"name": "To", "value": to},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime(date or time.time()))},
            ]
            if unsub:
                headers.append({"name": "List-Unsubscribe", "value": f"<{unsub}>, <mailto:unsubscribe@{sender.split('@')[1]}>"})
                if one_click:
                    headers.append({"name": "List-Unsubscribe-Post", "value": "List-Unsubscribe=One-Click"})
            self.messages[mid] = {
                "id": mid,
                "threadId": "t" + mid,
                "labelIds": list(labels),
                "snippet": snippet or subject,
                "sizeEstimate": size,
                "internalDate": str(int((date or time.time()) * 1000)),
                "payload": {"headers": headers},
            }
            if record:
                self._record(messagesAdded=[{"message": {"id": mid, "threadId": "t" + mid, "labelIds": list(labels)}}])
            return mid

    def modify(self, ids, add=(), remove=()) -> None:
        with self.lock:
            for mid in ids:
                m = self.messages.get(mid)
                if not m:
                    continue
                before = set(m["labelIds"])
                m["labelIds"] = [x for x in m["labelIds"] if x not in remove] + [x for x in add if x not in m["labelIds"]]
                added, removed = set(m["labelIds"]) - before, before - set(m["labelIds"])
                msg = {"id": mid, "threadId": m["threadId"], "labelIds": list(m["labelIds"])}
                if added:
                    self._record(labelsAdded=[{"message": msg, "labelIds": sorted(added)}])
                if removed:
                    self._record(labelsRemoved=[{"message": msg, "labelIds": sorted(removed)}])


def synthetic_mailbox(mb: Mailbox | None = None, seed: int = 7, now: float | None = None, unsub_base: str = "https://unsubscribe.example") -> Mailbox:
    """A realistic-looking mailbox: newsletters, shops, notifications, receipts, people, a bank.
    Fills `mb` (or a new mailbox) and returns it."""
    rnd = random.Random(seed)
    now = now or time.time()
    mb = mb if mb is not None else Mailbox()

    def spread(n, days, **kw):
        for _ in range(n):
            yield now - rnd.uniform(0, days) * DAY

    newsletters = [
        ("news@techweekly.io", "Tech Weekly", ["This week in AI", "The state of Rust", "Kubernetes tips"], 0.10, 160),
        ("digest@medium-like.com", "Daily Digest", ["Stories picked for you", "Top reads today"], 0.05, 220),
        ("hello@designletter.co", "Design Letter", ["Colour systems", "Type pairing", "Grids"], 0.70, 40),
        ("updates@oldforum.net", "Old Forum", ["New replies in threads you follow"], 0.0, 30),
    ]
    for addr, name, subjects, read_rate, n in newsletters:
        days = 1500 if "oldforum" in addr else 700
        offset = 500 if "oldforum" in addr else 0
        for d in spread(n, days):
            labels = ["CATEGORY_UPDATES"] + (["UNREAD"] if rnd.random() > read_rate else []) + (["INBOX"] if rnd.random() < 0.6 else [])
            mb.add(
                addr,
                rnd.choice(subjects),
                name=name,
                date=d - offset * DAY,
                size=rnd.randint(30_000, 120_000),
                labels=labels,
                unsub=f"{unsub_base}/u/{addr}",
                snippet=f"{rnd.choice(subjects)}: read the full issue online…",
                one_click=addr != "hello@designletter.co",
                record=False,
            )
    shops = [
        ("deals@megastore.com", "MegaStore", ["48-hour flash sale", "Your cart misses you", "New arrivals"], 260),
        ("promo@fashionhub.com", "FashionHub", ["Up to 70% off", "Just for you"], 180),
        ("offers@travelnow.com", "TravelNow", ["Fares from $49", "Weekend getaways"], 90),
    ]
    for addr, name, subjects, n in shops:
        for d in spread(n, 900):
            labels = ["CATEGORY_PROMOTIONS"] + (["UNREAD"] if rnd.random() < 0.92 else []) + (["INBOX"] if rnd.random() < 0.35 else [])
            mb.add(
                addr,
                rnd.choice(subjects),
                name=name,
                date=d,
                size=rnd.randint(40_000, 200_000),
                labels=labels,
                unsub=f"{unsub_base}/u/{addr}",
                snippet="Don't miss out: offers end soon.",
                record=False,
            )
    for addr, name, subjects, n in [
        ("notifications@github.com", "GitHub", ["[repo] New issue opened", "[repo] CI failed"], 300),
        ("no-reply@accounts.cloud.com", "Cloud Accounts", ["Security alert", "New sign-in"], 40),
        ("noreply@social.app", "Social", ["You have 3 new notifications"], 150),
    ]:
        for d in spread(n, 400):
            labels = ["CATEGORY_UPDATES" if "social" not in addr else "CATEGORY_SOCIAL", "INBOX"] + (["UNREAD"] if rnd.random() < 0.5 else [])
            mb.add(addr, rnd.choice(subjects), name=name, date=d, size=rnd.randint(6_000, 20_000), labels=labels, record=False)
    for addr, name, n in [("orders@shopfast.com", "ShopFast", 45), ("billing@utilityco.com", "UtilityCo", 30)]:
        for d in spread(n, 1000):
            mb.add(
                addr,
                rnd.choice(["Your order receipt", "Invoice for your payment", "Order confirmation"]),
                name=name,
                date=d,
                size=rnd.randint(15_000, 60_000),
                labels=["CATEGORY_UPDATES", "INBOX"],
                record=False,
            )
    for d in spread(30, 400):  # an unread, list-like regulatory sender: must never be offered for unsubscribe or trash
        mb.add(
            "ecas@cdslstatement.com",
            "Your Consolidated Account Statement (eCAS)",
            name="CDSL",
            date=d,
            size=40_000,
            labels=["CATEGORY_UPDATES", "UNREAD", "INBOX"],
            unsub=f"{unsub_base}/u/ecas@cdslstatement.com",
            record=False,
        )
    for d in spread(12, 400):
        mb.add(
            "no-reply@accounts.google.com",
            "Security alert",
            name="Google",
            date=d,
            size=12_000,
            labels=["CATEGORY_UPDATES", "UNREAD", "INBOX"],
            unsub=f"{unsub_base}/u/no-reply@accounts.google.com",
            record=False,
        )
    for d in spread(60, 900):
        mb.add(
            "statements@securebank.com",
            "Your monthly statement is ready",
            name="SecureBank",
            date=d,
            size=90_000,
            labels=["INBOX", "IMPORTANT"],
            record=False,
        )
    friends = [("alex.morgan@gmail.com", "Alex Morgan"), ("priya.sharma@example.org", "Priya Sharma")]
    for addr, name in friends:
        for d in spread(25, 800):
            mb.add(
                addr,
                rnd.choice(["Dinner on Friday?", "Photos from the trip", "Re: weekend plans"]),
                name=name,
                date=d,
                size=rnd.randint(5_000, 4_000_000),
                labels=["INBOX"] + (["STARRED"] if rnd.random() < 0.2 else []),
                record=False,
            )
        for d in spread(10, 800):
            mb.add(ME, "Re: plans", name="You", date=d, labels=["SENT"], to=f"{name} <{addr}>", record=False)
    mb.add(
        "alex.morgan@gmail.com",
        "Wedding photos (large)",
        name="Alex Morgan",
        date=now - 300 * DAY,
        size=24_000_000,
        labels=["INBOX", "STARRED"],
        record=False,
    )
    mb.add(
        "files@bigshare.net",
        "Your file transfer is ready",
        name="BigShare",
        date=now - 600 * DAY,
        size=18_000_000,
        labels=[],
        record=False,
    )
    return mb


class UnsupportedQuery(ValueError):
    pass


def _match(m: dict, q: str, now: float) -> bool:
    """The subset of Gmail search the tool and its tests use. An unknown term is refused (as an error), so a
    search the fake doesn't understand can never silently match every message."""
    labels = set(m["labelIds"])
    for raw in q.split():
        neg = raw.startswith("-")
        term = raw[1:] if neg else raw
        key, _, val = term.partition(":")
        val = val.lower()
        if key == "from":
            ok = val in json.dumps(m["payload"]["headers"]).lower()
        elif key in ("older_than", "newer_than"):
            mo = re.fullmatch(r"(\d+)([dmy])", val)
            if not mo:
                raise UnsupportedQuery(raw)
            age = int(mo.group(1)) * {"d": 1, "m": 30, "y": 365}[mo.group(2)] * DAY
            old = int(m["internalDate"]) / 1000 < now - age
            ok = old if key == "older_than" else not old
        elif key == "category":
            ok = f"CATEGORY_{val.upper()}" in labels
        elif key == "in":
            ok = val.upper() in labels
        elif key == "is":
            ok = {"unread": "UNREAD", "starred": "STARRED", "important": "IMPORTANT"}.get(val, "?") in labels
        elif key == "larger":
            mo = re.fullmatch(r"(\d+)([km]?)", val)
            if not mo:
                raise UnsupportedQuery(raw)
            ok = m["sizeEstimate"] > int(mo.group(1)) * {"": 1, "k": 1000, "m": 1_000_000}[mo.group(2)]
        else:
            raise UnsupportedQuery(raw)
        if ok == neg:
            return False
    return True


def make_handler(mb: Mailbox):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                return json.loads(raw) if raw else {}
            except ValueError:
                return {"_raw": raw.decode(errors="replace")}

        def do_GET(self):
            u = urlsplit(self.path)
            q = {k: v for k, v in parse_qs(u.query).items()}
            p = u.path.removeprefix("/gmail/v1/users/me")
            with mb.lock:
                if p == "/profile":
                    return self._send(200, {"emailAddress": ME, "messagesTotal": len(mb.messages), "historyId": str(mb.history_id)})
                if p == "/messages":
                    query = q.get("q", [""])[0]
                    spam_trash = q.get("includeSpamTrash", ["false"])[0] == "true"
                    try:
                        ids = [
                            m
                            for m in sorted(mb.messages.values(), key=lambda m: -int(m["internalDate"]))
                            if (spam_trash or not {"TRASH", "SPAM"} & set(m["labelIds"])) and _match(m, query, time.time())
                        ]
                    except UnsupportedQuery as e:
                        return self._send(400, {"error": {"code": 400, "message": f"Invalid search term (fake Gmail): {e}"}})
                    if "labelIds" in q:
                        ids = [m for m in ids if q["labelIds"][0] in m["labelIds"]]
                    size = int(q.get("maxResults", ["100"])[0])
                    start = int(q.get("pageToken", ["0"])[0])
                    page = ids[start : start + size]
                    body = {
                        "messages": [{"id": m["id"], "threadId": m["threadId"]} for m in page],
                        "resultSizeEstimate": len(ids),
                    }
                    if start + size < len(ids):
                        body["nextPageToken"] = str(start + size)
                    return self._send(200, body)
                mo = re.fullmatch(r"/messages/([\w]+)", p)
                if mo:
                    m = mb.messages.get(mo.group(1))
                    return self._send(200, m) if m else self._send(404, {"error": {"code": 404, "message": "Not Found"}})
                if p == "/history":
                    start = int(q["startHistoryId"][0])
                    if start < mb.min_history:
                        return self._send(404, {"error": {"code": 404, "message": "Requested entity was not found."}})
                    return self._send(200, {"history": [h for hid, h in mb.history if hid > start], "historyId": str(mb.history_id)})
                if p == "/labels":
                    return self._send(200, {"labels": list(mb.labels.values())})
                mo = re.fullmatch(r"/labels/(\w+)", p)
                if mo and mo.group(1) in mb.labels:
                    lid = mo.group(1)
                    msgs = [m for m in mb.messages.values() if lid in m["labelIds"]]
                    if lid not in ("TRASH", "SPAM"):  # like Gmail, other labels don't count what's in the Trash
                        msgs = [m for m in msgs if "TRASH" not in m["labelIds"]]
                    unread = [m for m in msgs if "UNREAD" in m["labelIds"]]
                    return self._send(
                        200,
                        {
                            **mb.labels[lid],
                            "messagesTotal": len(msgs),
                            "messagesUnread": len(unread),
                            "threadsTotal": len({m["threadId"] for m in msgs}),
                        },
                    )
                if p == "/settings/filters":
                    return self._send(200, {"filter": list(mb.filters.values())})
            self._send(404, {"error": {"code": 404, "message": "Not Found"}})

        def do_POST(self):
            u = urlsplit(self.path)
            body = self._body()
            if u.path.startswith("/u/"):  # one-click unsubscribe (RFC 8058)
                mb.unsubscribed.append(u.path[3:])
                return self._send(200, {})
            p = u.path.removeprefix("/gmail/v1/users/me")
            with mb.lock:
                if p == "/messages/batchModify":
                    ids = body.get("ids", [])
                    if len(ids) > 1000:
                        return self._send(400, {"error": {"code": 400, "message": "Too many ids"}})
                    mb.modify(ids, body.get("addLabelIds", []), body.get("removeLabelIds", []))
                    return self._send(204)
                mo = re.fullmatch(r"/messages/([\w]+)/(trash|untrash)", p)
                if mo:
                    if mo.group(1) not in mb.messages:
                        return self._send(404, {"error": {"code": 404, "message": "Not Found"}})
                    if mo.group(2) == "trash":
                        mb.modify([mo.group(1)], add=["TRASH"], remove=["INBOX"])
                    else:
                        mb.modify([mo.group(1)], remove=["TRASH"])
                    return self._send(200, mb.messages[mo.group(1)])
                if p == "/labels":
                    if any(lab["name"].lower() == body["name"].lower() for lab in mb.labels.values()):
                        return self._send(409, {"error": {"code": 409, "message": "Label name exists or conflicts"}})
                    mb.label_seq = getattr(mb, "label_seq", 0) + 1
                    lid = f"Label_{mb.label_seq}"
                    mb.labels[lid] = {"id": lid, "name": body["name"], "type": "user"}
                    return self._send(200, mb.labels[lid])
                if p == "/settings/filters":
                    fid = f"f{len(mb.filters) + 1}"
                    mb.filters[fid] = {"id": fid, **body}
                    return self._send(200, mb.filters[fid])
            self._send(404, {"error": {"code": 404, "message": "Not Found"}})

        def do_PATCH(self):
            p = urlsplit(self.path).path.removeprefix("/gmail/v1/users/me")
            body = self._body()
            mo = re.fullmatch(r"/labels/(\w+)", p)
            with mb.lock:
                if mo and mo.group(1) in mb.labels and mb.labels[mo.group(1)]["type"] == "user":
                    if any(lab["name"].lower() == body["name"].lower() and lid != mo.group(1) for lid, lab in mb.labels.items()):
                        return self._send(409, {"error": {"code": 409, "message": "Label name exists or conflicts"}})
                    mb.labels[mo.group(1)]["name"] = body["name"]
                    return self._send(200, mb.labels[mo.group(1)])
            self._send(404, {"error": {"code": 404, "message": "Not Found"}})

        def do_DELETE(self):
            p = urlsplit(self.path).path.removeprefix("/gmail/v1/users/me")
            with mb.lock:
                mo = re.fullmatch(r"/settings/filters/(\w+)", p)
                if mo and mb.filters.pop(mo.group(1), None):
                    return self._send(204)
                mo = re.fullmatch(r"/labels/(\w+)", p)
                if mo and mo.group(1) in mb.labels and mb.labels[mo.group(1)]["type"] == "user":
                    mb.labels.pop(mo.group(1))
                    for m in mb.messages.values():
                        if mo.group(1) in m["labelIds"]:
                            m["labelIds"].remove(mo.group(1))
                    return self._send(204)
            self._send(404, {"error": {"code": 404, "message": "Not Found"}})

    return Handler


def serve(mb: Mailbox, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start the fake in a background thread; returns (server, API base URL)."""
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(mb))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/gmail/v1/users/me"
