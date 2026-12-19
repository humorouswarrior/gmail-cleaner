"""The hosted app end to end: the real web server in hosted mode, with real demo sandboxes (each its own in-process
fake Gmail). Sign-in with Google is off here (no secrets: it fails closed), so every visitor is a demo session."""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

from gmail_cleaner import hosted, web
from tests.test_web import BROWSER, CDP


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", raising=False)  # other tests' demos switch it on
    port = _free_port()
    cfg = hosted.Config(
        data=str(tmp_path / "data"),
        hosts=("127.0.0.1",),
        public_url=f"http://127.0.0.1:{port}",
        google_client=str(tmp_path / "missing-client.json"),
        token_key=str(tmp_path / "missing-key"),
        secure_cookie=False,  # plain http on localhost: __Host- cookies need https
        trust_proxy=False,
        ai_per_session=3,
        max_sandboxes=4,
    )
    mgr = hosted.Hosted(cfg, app_factory=web.App)
    srv, url = web.make_server(None, port, host="127.0.0.1", hosted=mgr)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield url.rstrip("/"), mgr
    finally:
        srv.shutdown()
        mgr.shutdown()
        srv.server_close()


class Visitor:
    """A browser stand-in: keeps the session cookie and the page's CSRF token."""

    def __init__(self, url):
        self.url, self.cookie, self.csrf = url, "", ""

    def _req(self, path, data=None, headers=None, method=None):
        h = {"Cookie": self.cookie} if self.cookie else {}
        h.update(headers or {})
        req = urllib.request.Request(self.url + path, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def open(self):
        code, headers, body = self._req("/")
        assert code == 200
        for c in headers.get_all("Set-Cookie") or []:
            self.cookie = c.split(";")[0]
        self.csrf = re.search(rb'name="gc-token" content="([^"]+)"', body).group(1).decode()
        return headers, body

    def call(self, path, body=None, token=True, origin=True):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-GC-Token"] = self.csrf if token is True else token
        if body is not None and origin:
            h["Origin"] = self.url if origin is True else origin
        code, headers, raw = self._req("/api/" + path, json.dumps(body).encode() if body is not None else None, h)
        try:
            return code, json.loads(raw)
        except ValueError:
            return code, {"raw": raw.decode(errors="replace")}

    def ok(self, path, body=None):
        code, j = self.call(path, body)
        assert code == 200, (path, code, j)
        return j

    def job(self, started, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            j = self.ok(f"job?id={started['id']}")
            if j["status"] in ("done", "error"):
                return j
            time.sleep(0.2)
        raise AssertionError("job didn't finish")


def test_page_sets_a_session_cookie_and_embeds_its_token(site):
    url, mgr = site
    v = Visitor(url)
    headers, body = v.open()
    cookie = headers.get_all("Set-Cookie")[0]
    assert cookie.startswith("gc=") and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert b"__GC_TOKEN__" not in body and len(v.csrf) > 30
    assert headers.get("Strict-Transport-Security")
    assert "frame-ancestors 'none'" in headers.get("Content-Security-Policy", "")
    st = v.ok("status")
    assert st["hosted"] is True and st["session"] == "demo" and st["can_sign_in"] is False and st["sign_in_url"] is None
    assert st["demo"] is True and st["cached"] > 100 and st["ai_per_day"] == 3
    # the session is remembered: no new cookie on the next request
    code, headers, _ = v._req("/")
    assert code == 200 and not headers.get_all("Set-Cookie")


def test_csrf_token_origin_and_host_are_required(site):
    url, _ = site
    v = Visitor(url)
    v.open()
    assert v.call("status", token=False)[0] == 403
    assert v.call("status", token="x" * 43)[0] == 403
    assert v.call("folders/create", {"name": "Nope"}, origin="https://evil.example")[0] == 403
    assert v.call("folders/create", {"name": "Nope"}, origin=False)[0] == 403  # no Origin, no Sec-Fetch-Site
    code, _, _ = v._req("/api/status", headers={"X-GC-Token": v.csrf, "Host": "evil.example"})
    assert code == 403
    # another visitor's token doesn't work with this cookie
    w = Visitor(url)
    w.open()
    assert v.call("status", token=w.csrf)[0] == 403


def test_two_sessions_are_isolated(site):
    url, _ = site
    a, b = Visitor(url), Visitor(url)
    a.open()
    b.open()
    assert a.cookie != b.cookie and a.csrf != b.csrf
    a.ok("folders/create", {"name": "Only A"})
    names_a = {f["name"] for f in a.ok("folders")["folders"]}
    names_b = {f["name"] for f in b.ok("folders")["folders"]}
    assert "Only A" in names_a and "Only A" not in names_b
    # b's history doesn't show a's work, and a's job ids mean nothing to b
    sync = a.ok("sync", {})
    assert b.call(f"job?id={sync['id']}")[0] == 404


def test_blocked_endpoints(site):
    url, _ = site
    v = Visitor(url)
    v.open()
    for path, body in [
        ("ai/settings", {"default_backend": "local"}),
        ("ai/key", {"key": "sk-nope"}),
        ("automation", {"enabled": True}),
        ("automation/run", {}),
        ("accounts/switch", {"email": "x@example.com"}),
        ("accounts/add", {}),
        ("accounts/remove", {"email": "x@example.com"}),
    ]:
        assert v.call(path, body)[0] == 403, path
    for path in ("accounts", "automation", "ai/models?base_url=http://169.254.169.254/"):
        assert v.call(path)[0] == 403, path
    # reading the AI settings is fine, but never even the last characters of the server's key
    s = v.ok("ai/settings")
    assert s["cloud"]["key_hint"] == ""


def test_ai_requests_are_capped_per_session(site):
    url, _ = site
    v = Visitor(url)
    v.open()
    for _ in range(3):
        r = v.ok("nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})
        assert r["kind"] == "archive"
    code, j = v.call("nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})
    assert code == 429 and "AI requests" in j["error"]
    st = v.ok("status")
    assert st["ai_used_today"] == 3
    # another visitor has their own allowance
    w = Visitor(url)
    w.open()
    assert w.call("nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})[0] == 200


def test_no_stack_trace_reaches_a_visitor(site, monkeypatch):
    url, _ = site

    def boom(app, q, b):
        raise RuntimeError("secret detail /data/sessions/abc")

    monkeypatch.setitem(web.ROUTES, ("GET", "storage"), boom)
    v = Visitor(url)
    v.open()
    code, j = v.call("storage")
    assert code == 500
    assert "reference" in j["error"] and "secret" not in json.dumps(j) and "Traceback" not in json.dumps(j)


def test_new_endpoints_work_per_session(site):
    """The quick-win details, sender details, plain-English commands (parse, preview, run) and Triage's new folder."""
    url, _ = site
    v = Visitor(url)
    v.open()
    wins = v.ok("wins")["wins"]
    wid = next(w["id"] for w in wins if not w.get("tidy"))
    d = v.ok(f"wins/detail?id={wid}")
    assert d["senders"] and d["totals"]["emails"] > 0
    s = v.ok("senders/detail?addr=deals@megastore.com")
    assert s["count"] > 0
    cmd = v.ok("nl/command", {"text": "mark all from deals@megastore.com as read", "backend": "offline"})
    pv = v.ok("nl/preview", {"cmd_id": cmd["cmd_id"]})
    assert pv
    done = v.job(v.ok("nl/execute", {"cmd_id": cmd["cmd_id"]}))
    assert done["status"] == "done", done
    # a command id is this session's: another visitor can't run it
    w = Visitor(url)
    w.open()
    assert w.call("nl/execute", {"cmd_id": cmd["cmd_id"]})[0] in (400, 404, 410)
    nf = v.job(v.ok("triage/new_folder", {"sender": "promo@fashionhub.com", "name": "Shopping/FashionHub", "rule": False}))
    assert nf["status"] == "done", nf
    assert "Shopping/FashionHub" in {f["name"] for f in v.ok("folders")["folders"]}


def test_logout_gives_a_fresh_demo(site):
    url, _ = site
    v = Visitor(url)
    v.open()
    v.ok("folders/create", {"name": "Before"})
    code, headers, _ = v._req("/api/logout", b"{}", {"X-GC-Token": v.csrf, "Origin": url, "Content-Type": "application/json"}, method="POST")
    assert code == 200 and "Max-Age=0" in headers.get_all("Set-Cookie")[0]
    v.cookie = ""
    v.open()
    assert "Before" not in {f["name"] for f in v.ok("folders")["folders"]}


@pytest.mark.skipif(not BROWSER, reason="no Chromium-based browser")
def test_hosted_demo_in_a_browser(site):
    url, _ = site
    prof = tempfile.mkdtemp(prefix="gc-hosted-browser-")
    extra = ["--no-sandbox"] if os.environ.get("CI") else []
    proc = subprocess.Popen(
        [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *extra, f"--user-data-dir={prof}", "--remote-debugging-port=0", "about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        pf = os.path.join(prof, "DevToolsActivePort")
        end = time.time() + (90 if os.environ.get("CI") else 30)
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
        b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=url + "/")
        b.wait("document.querySelectorAll('#wins .win').length > 2")
        # the hosted banner: demo, AI requests left; no Keep it tidy; the account menu offers a fresh demo
        b.wait("document.querySelector('#demo-banner').textContent.includes('AI requests left today: 3 of 3')", 20)
        assert "Nothing touches a real account" in b.js("document.querySelector('#demo-banner').textContent")
        assert b.js("document.querySelector('#auto-btn').classList.contains('hidden')") is True
        assert b.js("document.querySelector('#demo-banner a[href=\"/oauth/start\"]')") is None  # sign-in is off here
        b.js("document.querySelector('#acct-btn').click()")
        assert "fresh demo mailbox" in b.js("document.querySelector('#acct-menu').textContent")
        b.js("document.querySelector('#acct-btn').click()")
        # a POST from the page passes the Origin / Sec-Fetch-Site check, and an AI call is counted
        b.js("api('nl/command', {text: 'archive all from deals@megastore.com', backend: 'offline'}).then(() => 'ok')")
        b.wait("document.querySelector('#demo-banner').textContent.includes('AI requests left today: 2 of 3')", 10)
        # AI settings: shown, read-only
        b.js("document.querySelector('#ai-settings-btn').click()")
        b.wait("document.querySelector('#ai-dlg').open")
        b.wait("document.querySelector('#ai-default-note').textContent.includes('fixed on the hosted app')", 10)
        assert b.js("document.querySelector('#ai-save').classList.contains('hidden')") is True
        b.js("document.querySelector('#ai-cancel').click()")
        shots = os.environ.get("SHOTS")
        for w in (1400, 390):
            b.send("Emulation.setDeviceMetricsOverride", width=w, height=900 if w > 600 else 844, deviceScaleFactor=1, mobile=w <= 600)
            time.sleep(0.6)
            if shots:
                os.makedirs(shots, exist_ok=True)
                with open(os.path.join(shots, f"hosted-light-{w}.png"), "wb") as f:
                    f.write(base64.b64decode(b.send("Page.captureScreenshot", format="png")["data"]))
        assert b.errors() == []
    finally:
        proc.terminate()
        proc.wait(10)
        shutil.rmtree(prof, ignore_errors=True)
