"""The web app: API tests against the demo mailbox (the fake Gmail), and a headless-browser smoke test."""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

from gmail_cleaner import core, web

BROWSER = next((shutil.which(b) for b in ("chromium", "google-chrome", "brave", "brave-browser", "microsoft-edge") if shutil.which(b)), None)


class Client:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip("/"), token

    def call(self, path, body=None, token=True, host=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-GC-Token"] = self.token if token is True else token
        if host:
            headers["Host"] = host
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                ctype, raw = r.headers.get("Content-Type", ""), r.read()
                return r.status, (json.loads(raw) if "json" in ctype else raw), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}"), e.headers

    def ok(self, path, body=None):
        code, j, _ = self.call(path, body)
        assert code == 200, (path, code, j)
        return j

    def job(self, path, body):
        j = self.ok(path, body)
        for _ in range(600):
            if j["status"] != "running":
                break
            time.sleep(0.1)
            j = self.ok("/api/job?id=" + j["id"])
        assert j["status"] == "done", j
        return j["result"]


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    saved = os.environ.get("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE")
    acc, fake_srv = core.demo_account(str(tmp_path_factory.mktemp("web")))
    srv, url = web.make_server(acc)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Client(url, srv.app.token)
    c.job("/api/sync", {})
    yield c, acc, srv
    srv.shutdown()
    srv.server_close()
    fake_srv.shutdown()
    if saved is None:
        os.environ.pop("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", None)


def lid(acc, name):
    return next(lab["id"] for lab in acc.gmail.labels() if lab["name"] == name)


# ---------- security ----------


def test_page_token_and_security_headers(app):
    c, _, _ = app
    code, html, h = c.call("/", token=False)
    assert code == 200 and c.token.encode() in html and b"__GC_TOKEN__" not in html
    csp = h["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
    assert h["X-Frame-Options"] == "DENY" and h["X-Content-Type-Options"] == "nosniff"
    assert c.call("/static/app.js", token=False)[0] == 200
    assert c.call("/static/../web.py", token=False)[0] == 404


def test_api_needs_token_and_local_host(app):
    c, _, _ = app
    assert c.call("/api/status", token=False)[0] == 403
    assert c.call("/api/status", token="0" * 32)[0] == 403
    assert c.call("/api/status", host="evil.example.com")[0] == 403  # DNS rebinding
    assert c.call("/", token=False, host="evil.example.com")[0] == 403
    assert c.call("/api/status", host="localhost")[0] == 200


# ---------- reading ----------


def test_status_and_senders(app):
    c, acc, _ = app
    st = c.ok("/api/status")
    assert st["demo"] is True and st["synced"] and st["overview"]["n"] > 1500
    assert set(st["ai"]) == {"local", "cloud"}
    rows = c.ok("/api/senders?sort=count&min_count=2")["senders"]
    assert rows[0]["n"] >= rows[1]["n"] and {"suggestion", "why", "has_unsubscribe"} <= set(rows[0])
    subs = c.ok("/api/senders?subscriptions_only=1")["senders"]
    assert subs and all(r["has_unsubscribe"] for r in subs)
    d = c.ok("/api/sender?addr=news@techweekly.io")
    assert d["messages"] and "subject" in d["messages"][0]
    assert c.ok("/api/largest?limit=3")["messages"][0]["size"] == 24_000_000


# ---------- plan, apply, undo ----------


def test_plan_apply_undo(app):
    c, acc, _ = app
    p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["deals@megastore.com"]}})
    assert p["count"] > 0 and p["plan_id"] and "inbox" in p["description"]
    r = c.job("/api/apply", {"plan_id": p["plan_id"]})
    assert r["changed"] == p["count"]
    assert c.call("/api/apply", {"plan_id": p["plan_id"]})[0] == 410  # a preview is used once
    hist = c.ok("/api/history")["actions"]
    assert hist[0]["kind"] == "archive" and hist[0]["undoable"]
    c.job("/api/undo", {"action_id": r["action_id"]})
    assert c.ok("/api/history")["actions"][0]["undone_at"]


def test_guardrails_show_in_the_preview(app):
    c, _, _ = app
    p = c.ok("/api/plan", {"kind": "trash", "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert p["count"] == 0 and "written to" in p["refused"]["alex.morgan@gmail.com"]
    p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["statements@securebank.com"]}})
    assert p["count"] == 0 and p["skipped"]["important"] == 60
    assert c.call("/api/plan", {"kind": "explode", "target": {"senders": ["x@y.z"]}})[0] == 400
    assert c.call("/api/plan", {"kind": "archive", "target": {}})[0] == 400


def test_move_by_domain_search_and_from_a_folder(app):
    c, acc, _ = app
    p = c.ok("/api/plan", {"kind": "move", "target": {"domain": "github.com"}, "label": "Dev/GitHub", "source": "inbox"})
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    p = c.ok("/api/plan", {"kind": "move", "target": {"query": "from:github.com"}, "label": "Archive/Dev", "source": "Dev/GitHub"})
    assert p["count"] > 0 and p["source"] == lid(acc, "Dev/GitHub")
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    names = {f["name"]: f for f in c.ok("/api/folders")["folders"]}
    assert names["Archive/Dev"]["total"] == p["count"] and names["Dev/GitHub"]["total"] == 0
    p = c.ok("/api/plan", {"kind": "move", "target": {"senders": ["noreply@social.app"]}, "label": "Social", "source": "all"})
    assert p["source"] == "ALL" and "all mail" in p["description"]
    assert c.call("/api/plan", {"kind": "move", "target": {"senders": ["a@b.c"]}, "label": "X", "source": "Nope"})[0] == 400


# ---------- organise ----------


def test_folders(app):
    c, _, _ = app
    c.ok("/api/folders/create", {"name": "Web/Test/Deep"})
    f = {x["name"]: x for x in c.ok("/api/folders")["folders"]}
    assert {"Web", "Web/Test", "Web/Test/Deep"} <= set(f)
    c.ok("/api/folders/rename", {"id": f["Web"]["id"], "name": "Site"})
    f = {x["name"]: x for x in c.ok("/api/folders")["folders"]}
    assert "Site/Test/Deep" in f and "Web" not in f
    c.ok("/api/folders/create", {"name": "Site2"})
    f = {x["name"]: x for x in c.ok("/api/folders")["folders"]}
    c.job("/api/folders/merge", {"src": f["Site2"]["id"], "dst": f["Site"]["id"]})
    c.ok("/api/folders/delete", {"id": f["Site/Test/Deep"]["id"]})
    assert "Site/Test/Deep" not in {x["name"] for x in c.ok("/api/folders")["folders"]}
    assert c.call("/api/folders/create", {"name": "INBOX"})[0] == 400


def test_structure_and_rules(app):
    c, acc, _ = app
    st = c.ok("/api/structure?min_count=3")["folders"]
    names = {f["folder"] for f in st}
    assert {"Finance", "Receipts", "Newsletters"} <= names
    r = c.job("/api/structure/apply", {"mapping": {"Bills": ["billing@utilityco.com"]}, "skip_inbox": True, "create_filters": True})
    assert r == {"folders": 1, "senders": 1, "messages": 30, "rules": 1}
    rules = c.ok("/api/rules")["rules"]
    assert any(x["pattern"] == "billing@utilityco.com" and x["folder"] == "Bills" for x in rules)
    r = c.job(
        "/api/rules/add",
        {
            "match": "sender",
            "pattern": "offers@travelnow.com",
            "folder": "Travel",
            "retention_days": 30,
            "retention_action": "archive",
            "skip_inbox": False,
        },
    )
    assert r["rule_id"]
    dry = c.ok("/api/retention", {"dry_run": True})["results"]
    assert any(x["folder"] == "Travel" for x in dry)
    c.job("/api/retention", {"dry_run": False})
    c.ok("/api/rules/delete", {"id": r["rule_id"]})
    assert not any(x["id"] == r["rule_id"] for x in c.ok("/api/rules")["rules"])


def test_unsubscribe_filter_protect(app):
    c, acc, _ = app
    r = c.ok("/api/unsubscribe", {"sender": "news@techweekly.io"})
    assert r["method"] == "one-click" and r["ok"] is True
    r = c.ok("/api/filter", {"sender": "promo@fashionhub.com", "label": "Shopping"})
    assert r["filter_id"]
    c.ok("/api/protect", {"sender": "offers@travelnow.com", "on": True})
    p = c.ok("/api/plan", {"kind": "trash", "target": {"senders": ["offers@travelnow.com"]}})
    assert p["count"] == 0 and "protected" in p["refused"]["offers@travelnow.com"]
    c.ok("/api/protect", {"sender": "offers@travelnow.com", "on": False})


def test_ai_needs_an_explicit_cloud_choice(app, monkeypatch):
    c, _, _ = app
    monkeypatch.setenv("LLM_CLOUD_KEY", "test-key")
    code, j, _ = c.call("/api/ai/classify", {"backend": "cloud"})
    assert code == 400 and "confirm" in j["error"]
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # nothing listens: the job reports the error
    j = c.ok("/api/ai/classify", {"backend": "local", "limit": 3})
    for _ in range(100):
        if j["status"] != "running":
            break
        time.sleep(0.1)
        j = c.ok("/api/job?id=" + j["id"])
    assert j["status"] == "error" and "local model" in j["error"]


def test_one_change_at_a_time(app):
    c, _, srv = app
    srv.app.write.acquire()
    try:
        code, j, _ = c.call("/api/sync", {})
        assert code == 409 and "busy" in j["error"]
        assert c.call("/api/folders/create", {"name": "Blocked"})[0] == 409
    finally:
        srv.app.write.release()


# ---------- the page in a real browser ----------


class CDP:
    """A minimal Chrome DevTools Protocol client over a websocket (standard library only)."""

    def __init__(self, ws_url):
        host, rest = ws_url[len("ws://") :].split("/", 1)
        h, p = host.split(":")
        self.sock = socket.create_connection((h, int(p)), timeout=120)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                f"GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self.sock.recv(4096)
        self.buf, self.next_id, self.events = resp.split(b"\r\n\r\n", 1)[1], 0, []

    def _exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise ConnectionError("devtools closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _recv(self):
        data = b""
        while True:
            b1, b2 = self._exact(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            data += self._exact(n)
            if b1 & 0x80:
                return json.loads(data)

    def send(self, method, **params):
        self.next_id += 1
        payload = json.dumps({"id": self.next_id, "method": method, "params": params}).encode()
        n = len(payload)
        if n < 126:
            head = bytes([0x81, 0x80 | n])
        elif n < 65536:
            head = bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        else:
            head = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))
        while True:
            msg = self._recv()
            if msg.get("id") == self.next_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def js(self, expr):
        r = self.send("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description", r["exceptionDetails"]))
        return r["result"].get("value")

    def wait(self, expr, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expr):
                return
            time.sleep(0.25)
        raise AssertionError(f"timed out waiting for {expr}")

    def errors(self):
        return [e["params"] for e in self.events if e.get("method") == "Runtime.exceptionThrown"] + [
            e["params"] for e in self.events if e.get("method") == "Runtime.consoleAPICalled" and e["params"].get("type") == "error"
        ]


@pytest.mark.skipif(not BROWSER, reason="no Chromium-family browser found")
def test_page_in_a_browser(app):
    c, _, _ = app
    prof = tempfile.mkdtemp(prefix="gc-browser-")
    # CI runners (throwaway VMs) can't use Chrome's sandbox; local runs keep it
    extra = ["--no-sandbox"] if os.environ.get("CI") else []
    proc = subprocess.Popen(
        [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *extra, f"--user-data-dir={prof}", "--remote-debugging-port=0", "about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        pf = os.path.join(prof, "DevToolsActivePort")
        end = time.time() + (90 if os.environ.get("CI") else 30)  # a cold CI runner can take a while to start Chrome
        while not (os.path.exists(pf) and open(pf).read().strip()):
            if proc.poll() is not None:
                raise AssertionError("browser exited: " + proc.stderr.read().decode(errors="replace")[-500:])
            assert time.time() < end, "browser didn't start"
            time.sleep(0.1)
        port = open(pf).read().split()[0]
        time.sleep(0.5)
        targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
        b = CDP(next(t for t in targets if t["type"] == "page")["webSocketDebuggerUrl"])
        for d in ("Page", "Runtime"):
            b.send(f"{d}.enable")
        b.send("Emulation.setDeviceMetricsOverride", width=1300, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=c.url + "/")
        # the page opens on Quick wins, with the storage panel
        b.wait("document.querySelectorAll('#wins .win').length > 2")
        assert b.js("!document.querySelector('#tab-wins').classList.contains('hidden')")
        b.wait("document.querySelectorAll('#st-years .sbar').length > 0 && document.querySelectorAll('#st-domains .sbar').length > 0")
        b.js("[...document.querySelectorAll('#wins .win')].find(w => w.textContent.includes(\"don't open\")).querySelector('button').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg-unsub') !== null")
        assert b.js("document.querySelector('#dlg-unsub').checked") is True
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        b.js("document.querySelector('.tabs button[data-tab=senders]').click()")
        b.wait("document.querySelectorAll('#senders-table tbody tr').length > 5")
        assert b.js("document.querySelector('#senders-table a.gmail-link').getAttribute('rel')") == "noopener noreferrer"
        assert b.js("document.querySelector('#demo-banner').classList.contains('hidden')") is False
        assert int(b.js("document.querySelectorAll('#overview .card').length")) == 6
        # tick two senders: the bulk bar appears; open the move dialog
        b.js("document.querySelectorAll('#senders-table tbody input[type=checkbox]')[0].click()")
        b.js("document.querySelectorAll('#senders-table tbody input[type=checkbox]')[1].click()")
        assert "2 senders" in b.js("document.querySelector('#bulk-count').textContent")
        b.js("document.querySelector('[data-bulk=move]').click()")
        b.wait("document.querySelector('#dlg').open")
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)  # Cancel closes it even with the required field empty
        # group by domain, then back
        b.js("document.querySelector('#group-by button[data-g=domain]').click()")
        b.wait("document.querySelectorAll('#domains-table tbody tr').length > 5")
        assert b.js("document.querySelector('#senders-table').closest('.table-wrap').classList.contains('hidden')")
        b.js("document.querySelector('#group-by button[data-g=sender]').click()")
        b.wait("!document.querySelector('#senders-table').closest('.table-wrap').classList.contains('hidden')")
        for tab in ("organize", "rules", "largest", "history", "wins", "senders"):
            b.js(f"document.querySelector('.tabs button[data-tab={tab}]').click()")
            assert b.js(f"!document.querySelector('#tab-{tab}').classList.contains('hidden')")
        b.js("document.querySelector('.tabs button[data-tab=organize]').click()")
        b.js("document.querySelector('#st-load').click()")
        b.wait("document.querySelectorAll('#structure .st-folder').length > 2")
        b.js("document.querySelector('#theme-btn').click()")
        if os.environ.get("SHOTS"):
            os.makedirs(os.environ["SHOTS"], exist_ok=True)
            with open(os.path.join(os.environ["SHOTS"], "organize.png"), "wb") as f:
                f.write(base64.b64decode(b.send("Page.captureScreenshot", format="png")["data"]))
        assert b.errors() == []
    finally:
        proc.terminate()
        shutil.rmtree(prof, ignore_errors=True)


def test_quick_wins_storage_domains(app):
    c, acc, _ = app
    wins = {w["id"]: w for w in c.ok("/api/wins")["wins"]}
    assert {"ignored-lists", "old-promotions", "inbox-notifications"} <= set(wins)
    s = c.ok("/api/storage")
    assert s["total_bytes"] > 0 and s["by_year"] and s["by_category"] and len(s["by_domain"]) <= 10
    doms = {d["domain"]: d for d in c.ok("/api/domains?sort=size")["domains"]}
    assert doms["github.com"]["gmail_url"].startswith("https://mail.google.com/mail/?authuser=")
    assert doms["megastore.com"]["mailing_lists"] == ["deals@megastore.com"] and doms["github.com"]["mailing_lists"] == []
    senders = c.ok("/api/senders?min_count=1")["senders"]
    assert all(s["gmail_url"].endswith("#search/from%3A" + s["from_addr"].replace("@", "%40")) for s in senders)


def test_apply_a_quick_win_and_undo(app):
    c, acc, _ = app
    w = next(x for x in c.ok("/api/wins")["wins"] if x["id"] == "old-promotions")
    p = c.ok("/api/plan", {"kind": w["action"]["kind"], "target": {"query": w["action"]["query"]}})
    assert p["count"] > 0
    r = c.job("/api/apply", {"plan_id": p["plan_id"]})
    assert r["changed"] == p["count"]
    assert "old-promotions" not in {x["id"] for x in c.ok("/api/wins")["wins"]}  # done: no longer offered
    c.job("/api/undo", {"action_id": r["action_id"]})
    assert "old-promotions" in {x["id"] for x in c.ok("/api/wins")["wins"]}


def test_csv_export_needs_the_token(app):
    c, _, _ = app
    code, _, _ = c.call("/api/export.csv", token=False)
    assert code == 403
    code, raw, headers = c.call("/api/export.csv")
    assert code == 200 and headers["Content-Type"].startswith("text/csv")
    assert headers["Content-Disposition"].startswith('attachment; filename="gmail-senders-')
    rows = list(csv.DictReader(io.StringIO(raw.decode())))
    assert len(rows) >= 15 and {"sender", "emails", "suggestion"} <= set(rows[0])
