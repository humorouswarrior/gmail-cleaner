"""Hosted mode (gmail_cleaner.hosted): sessions, sandboxes, limits, Google sign-in against a fake token endpoint,
the token vault, and isolation between visitors. Nothing here talks to Google or installs anything."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from gmail_cleaner import hosted

HOST = "gmail.example.test"


@pytest.fixture(autouse=True)
def _no_process_wide_http_unsubscribe(monkeypatch):
    """Other tests' demo accounts switch plain-http unsubscribe on for the whole process; hosted mode refuses that."""
    monkeypatch.delenv("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", raising=False)


ORIGIN = "https://" + HOST
ME = "owner@example.com"


class Headers(dict):
    def get(self, k, d=None):
        for key, v in self.items():
            if key.lower() == k.lower():
                return v
        return d


class FakeApp:
    def __init__(self, acct):
        self.acct, self.token, self.current = acct, "", None
        self.pool = None


class FakeSrv:
    def __init__(self):
        self.closed = False

    def shutdown(self):
        self.closed = True

    def server_close(self):
        pass


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def demo_factory(directory):
    with open(os.path.join(directory, "demo.sqlite3"), "w") as f:
        f.write("x")
    return {"dir": directory}, FakeSrv(), "http://127.0.0.1:5555"


def cfg(tmp_path, **kw):
    base = dict(data=str(tmp_path / "data"), hosts=(HOST,), public_url=ORIGIN, max_sandboxes=3, secure_cookie=True)
    base.update(kw)
    return hosted.Config(**base)


def mgr(tmp_path, clock=None, **kw):
    return hosted.Hosted(cfg(tmp_path, **kw), app_factory=FakeApp, demo_factory=demo_factory, now=clock or Clock())


def hdr(cookie="", token=None, method="GET", ip="198.51.100.7", **extra):
    h = Headers({"Host": HOST, "X-Forwarded-For": "10.0.0.1, " + ip})
    if cookie:
        h["Cookie"] = cookie
    if token is not None:
        h["X-GC-Token"] = token
    if method == "POST":
        h["Origin"] = ORIGIN
    h.update(extra)
    return h


def visit(m, cookie="", ip="198.51.100.7"):
    """GET / : returns (cookie string to send back, csrf token)."""
    pre = m.prepare("GET", "/", {}, hdr(cookie, ip=ip), "10.9.9.9")
    assert pre.response is None
    if pre.cookies:
        cookie = pre.cookies[0].split(";")[0]
    return cookie, pre.csrf


def api(m, path, cookie, token, method="GET", query=None, ip="198.51.100.7", **extra):
    return m.prepare(method, "/api/" + path, query or {}, hdr(cookie, token, method, ip=ip, **extra), "10.9.9.9")


# ---------- sessions and cookies ----------


def test_cookie_flags_and_hashed_session_ids(tmp_path):
    m = mgr(tmp_path)
    pre = m.prepare("GET", "/", {}, hdr(), "10.9.9.9")
    c = pre.cookies[0]
    assert c.startswith("__Host-gc=") and "HttpOnly" in c and "Secure" in c and "SameSite=Lax" in c and "Path=/" in c and "Domain" not in c
    raw = c.split(";")[0].split("=", 1)[1]
    assert len(base64.urlsafe_b64decode(raw + "=")) == 32  # 256-bit id
    assert raw not in m.sessions and hashlib.sha256(raw.encode()).hexdigest() in m.sessions  # kept hashed
    # the same cookie finds the same session; an unknown one gets a new session
    cookie = c.split(";")[0]
    assert m.prepare("GET", "/", {}, hdr(cookie), "x").cookies == []
    assert m.prepare("GET", "/", {}, hdr("__Host-gc=" + "A" * 43), "x").cookies


def test_host_header_is_checked(tmp_path):
    m = mgr(tmp_path)
    pre = m.prepare("GET", "/", {}, Headers({"Host": "evil.example"}), "1.2.3.4")
    assert pre.response[0] == 403
    assert m.host_ok(HOST + ":443") and not m.host_ok("127.0.0.1")


def test_csrf_token_and_origin_on_every_post(tmp_path):
    m = mgr(tmp_path)
    cookie, csrf = visit(m)
    assert api(m, "status", cookie, None).response[0] == 403  # no token
    assert api(m, "status", cookie, "wrong").response[0] == 403
    assert api(m, "status", cookie, csrf).response is None
    # a POST from another site is refused even with the token (and without an Origin at all)
    h = hdr(cookie, csrf, "POST")
    h["Origin"] = "https://evil.example"
    assert m.prepare("POST", "/api/sync", {}, h, "x").response[0] == 403
    h = hdr(cookie, csrf)
    assert m.prepare("POST", "/api/sync", {}, h, "x").response[0] == 403
    # Origin: null (Referrer-Policy: no-referrer) is fine when the browser says the request is same-origin
    h = hdr(cookie, csrf, Origin="null", **{"Sec-Fetch-Site": "same-origin"})
    assert m.prepare("POST", "/api/sync", {}, h, "x").response is None
    assert api(m, "sync", cookie, csrf, "POST").response is None


def test_blocked_endpoints(tmp_path):
    m = mgr(tmp_path)
    cookie, csrf = visit(m)
    for method, path in hosted.BLOCKED:
        pre = api(m, path, cookie, csrf, method)
        assert pre.response[0] == 403, path
        assert json.loads(pre.response[2])["error"]


def test_client_ip_trusts_only_the_last_hop(tmp_path):
    m = mgr(tmp_path)
    assert m.client_ip(Headers({"X-Forwarded-For": "6.6.6.6, 203.0.113.9"}), "172.18.0.2") == "203.0.113.9"
    assert m.client_ip(Headers({}), "172.18.0.2") == "172.18.0.2"
    m.cfg.trust_proxy = False
    assert m.client_ip(Headers({"X-Forwarded-For": "6.6.6.6"}), "172.18.0.2") == "172.18.0.2"


# ---------- sandboxes ----------


def test_sandbox_is_lazy_capped_evicted_and_expires(tmp_path):
    clock = Clock()
    m = mgr(tmp_path, clock)
    sessions = []
    for i in range(3):
        cookie, csrf = visit(m, ip=f"203.0.113.{i}")
        assert m.live_sandboxes() == i  # a page view alone makes no sandbox
        pre = api(m, "status", cookie, csrf, ip=f"203.0.113.{i}")
        assert pre.app is not None and pre.app.token == csrf
        sessions.append((cookie, csrf, pre.session))
        clock.t += 10
    assert m.live_sandboxes() == 3
    first = sessions[0][2]
    first_dir = first.dir
    assert os.path.isdir(first_dir) and stat.S_IMODE(os.stat(first_dir).st_mode) == 0o700
    # a fourth visitor evicts the least recently used idle sandbox
    sessions[1][2].seen = clock.t  # touch the second
    cookie, csrf = visit(m, ip="203.0.113.50")
    assert api(m, "status", cookie, csrf, ip="203.0.113.50").app is not None
    assert m.live_sandboxes() == 3 and first.key not in m.sessions and not os.path.exists(first_dir)
    # busy sandboxes are never evicted: when all are busy, the newcomer is told to wait
    for s in m.sessions.values():
        if s.app is not None:
            s.app.current = object()
    cookie, csrf = visit(m, ip="203.0.113.60")
    assert api(m, "status", cookie, csrf, ip="203.0.113.60").response[0] == 503
    for s in m.sessions.values():
        if s.app is not None:
            s.app.current = None
    # two hours idle: gone, files and fake server too
    clock.t += hosted.IDLE_TTL + 1
    srvs = [s.srv for s in m.sessions.values() if s.srv]
    m.cleanup()
    assert m.live_sandboxes() == 0 and all(x.closed for x in srvs)
    assert os.listdir(os.path.join(m.cfg.data, "sessions")) == []


def test_new_sandboxes_are_rate_limited_per_address(tmp_path):
    m = mgr(tmp_path, max_sandboxes=50, sandboxes_per_ip_hour=2)
    codes = []
    for _ in range(3):
        cookie, csrf = visit(m)
        pre = api(m, "status", cookie, csrf)
        codes.append(pre.response[0] if pre.response else 200)
    assert codes == [200, 200, 429]


def test_sessions_are_isolated(tmp_path):
    m = mgr(tmp_path)
    a_cookie, a_csrf = visit(m, ip="203.0.113.1")
    b_cookie, b_csrf = visit(m, ip="203.0.113.2")
    a = api(m, "status", a_cookie, a_csrf, ip="203.0.113.1")
    b = api(m, "status", b_cookie, b_csrf, ip="203.0.113.2")
    assert a.app is not b.app and a.session.dir != b.session.dir
    # one visitor's token doesn't open the other's session, and its cookie with the other's token fails too
    assert api(m, "status", a_cookie, b_csrf).response[0] == 403
    assert api(m, "status", b_cookie, a_csrf).response[0] == 403


def test_real_demo_sandbox_never_reaches_gmail(tmp_path):
    """The real sandbox builder: the fake Gmail server on loopback, no Google credentials, own cache."""
    acct, srv, origin = hosted._make_demo(str(tmp_path))
    acct2, srv2, origin2 = hosted._make_demo(str(tmp_path / "b"))
    try:
        assert acct.demo and acct.gmail.base.startswith("http://127.0.0.1:")
        assert "googleapis" not in acct.gmail.base and not acct.gmail.s.headers.get("Authorization")
        assert type(acct.gmail.s).__name__ == "Session"  # a plain session: no AuthorizedSession, no tokens
        assert origin != origin2 and acct.store.path != acct2.store.path
        assert os.environ.get("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE") != "1"
        with acct.store.db() as c:
            assert c.execute("SELECT count(*) FROM messages").fetchone()[0] > 100
    finally:
        for s in (srv, srv2):
            s.shutdown()
            s.server_close()


def test_http_unsubscribe_only_to_the_sandboxes_own_fake(tmp_path):
    m = mgr(tmp_path)
    cookie, csrf = visit(m)
    s = api(m, "status", cookie, csrf).session
    assert m.allow_http_unsubscribe(s, "http://127.0.0.1:5555/unsub?x=1")
    assert not m.allow_http_unsubscribe(s, "http://127.0.0.1:5556/unsub")
    assert not m.allow_http_unsubscribe(s, "http://169.254.169.254/")
    s.kind = "real"
    assert not m.allow_http_unsubscribe(s, "http://127.0.0.1:5555/unsub")


def test_refuses_to_start_with_process_wide_http_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setenv("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", "1")
    with pytest.raises(RuntimeError):
        mgr(tmp_path)


# ---------- AI caps ----------


def test_ai_caps_per_session_global_and_per_address(tmp_path):
    m = mgr(tmp_path, ai_per_session=2, ai_global=3, max_sandboxes=10)
    cookie, csrf = visit(m)
    ok = [api(m, "nl/command", cookie, csrf, "POST").response for _ in range(3)]
    assert ok[0] is None and ok[1] is None and ok[2][0] == 429
    assert api(m, "suggestions/rules", cookie, csrf, query={"ai": "1"}).response[0] == 429
    assert api(m, "suggestions/rules", cookie, csrf, query={"ai": "0"}).response is None  # no AI: not counted
    cookie2, csrf2 = visit(m, ip="203.0.113.77")
    assert api(m, "ai/classify", cookie2, csrf2, "POST", ip="203.0.113.77").response is None
    r = api(m, "ai/classify", cookie2, csrf2, "POST", ip="203.0.113.77").response
    assert r[0] == 429 and "today" in json.loads(r[2])["error"]  # the global cap (3)
    # the global count survives a restart
    m2 = mgr(tmp_path, ai_per_session=2, ai_global=3)
    assert m2.quota.d["global"] == 3
    # per address
    m3 = mgr(tmp_path / "x", ai_per_session=100, ai_global=1000, ai_per_ip_10min=2)
    cookie, csrf = visit(m3)
    codes = [(api(m3, "nl/filter", cookie, csrf, "POST").response or (200,))[0] for _ in range(3)]
    assert codes == [200, 200, 429]


# ---------- Google sign-in (fake token endpoint) ----------


def _jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class FakeGoogle:
    def __init__(self):
        self.reply, self.requests = {}, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                outer.requests.append((self.path, parse_qs(body)))
                data = json.dumps(outer.reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def google(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    from cryptography.fernet import Fernet

    g = FakeGoogle()
    monkeypatch.setenv("GMAIL_CLEANER_TEST_OAUTH", "1")
    monkeypatch.setattr(hosted, "REVOKE_URL", g.url + "/revoke")
    client = tmp_path / "client.json"
    client.write_text(
        json.dumps(
            {
                "web": {
                    "client_id": "cid.apps.googleusercontent.com",
                    "client_secret": "shh",
                    "auth_uri": g.url + "/auth",
                    "token_uri": g.url + "/token",
                    "redirect_uris": [ORIGIN + "/oauth/callback"],
                }
            }
        )
    )
    key = tmp_path / "token_key"
    key.write_bytes(Fernet.generate_key())
    yield g, str(client), str(key)
    g.close()


def real_mgr(tmp_path, google, clock=None, allowed=(ME,)):
    g, client, key = google
    made = []

    def real_factory(email):
        made.append(email)
        return {"email": email}

    m = hosted.Hosted(
        cfg(tmp_path, allowed=frozenset(allowed), google_client=client, token_key=key),
        app_factory=FakeApp,
        demo_factory=demo_factory,
        real_factory=real_factory,
        now=clock or Clock(),
    )
    return m, made


def _good_reply(m, email=ME, **over):
    claims = {
        "aud": "cid.apps.googleusercontent.com",
        "iss": "https://accounts.google.com",
        "exp": m.now() + 3600,
        "email": email,
        "email_verified": True,
    }
    claims.update(over)
    return {
        "access_token": "ya29.secret-access",
        "refresh_token": "1//secret-refresh",
        "id_token": _jwt(claims),
        "scope": " ".join(hosted.SCOPES),
    }


def _start(m, cookie):
    pre = m.prepare("GET", "/oauth/start", {}, hdr(cookie), "x")
    assert pre.response[0] == 303, pre.response
    loc = dict(pre.response[1])["Location"]
    q = {k: v[0] for k, v in parse_qs(urlsplit(loc).query).items()}
    return q


def test_fail_closed_without_secrets(tmp_path):
    m = mgr(tmp_path, allowed=frozenset({ME}), google_client=str(tmp_path / "missing.json"), token_key=str(tmp_path / "nokey"))
    assert not m.real_enabled
    cookie, _ = visit(m)
    pre = m.prepare("GET", "/oauth/start", {}, hdr(cookie), "x")
    assert pre.response[0] == 403 and b"<script" not in pre.response[2]
    assert m.status(pre.session)["can_sign_in"] is False


def test_fail_closed_with_bad_key_or_wrong_redirect(tmp_path, google):
    g, client, key = google
    bad = tmp_path / "bad_key"
    bad.write_text("not a fernet key")
    m = hosted.Hosted(cfg(tmp_path, allowed=frozenset({ME}), google_client=client, token_key=str(bad)), app_factory=FakeApp)
    assert not m.real_enabled
    m = hosted.Hosted(
        cfg(tmp_path, public_url="https://other.example", allowed=frozenset({ME}), google_client=client, token_key=key), app_factory=FakeApp
    )
    assert not m.real_enabled


def test_oauth_flow_pkce_state_and_session_rotation(tmp_path, google):
    g = google[0]
    m, made = real_mgr(tmp_path, google)
    assert m.real_enabled
    cookie, demo_csrf = visit(m)
    old_key = next(iter(m.sessions))
    q = _start(m, cookie)
    assert q["redirect_uri"] == ORIGIN + "/oauth/callback" and q["code_challenge_method"] == "S256" and q["access_type"] == "offline"
    assert set(q["scope"].split()) == set(hosted.SCOPES) and len(q["state"]) >= 40
    g.reply = _good_reply(m)
    pre = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "4/abc"}, hdr(cookie), "x")
    assert pre.response[0] == 303 and dict(pre.response[1])["Location"] == "/"
    # PKCE: the verifier sent matches the challenge
    sent = g.requests[-1][1]
    verifier = sent["code_verifier"][0]
    assert hosted._b64url(hashlib.sha256(verifier.encode()).digest()) == q["code_challenge"]
    assert sent["redirect_uri"] == [ORIGIN + "/oauth/callback"] and sent["grant_type"] == ["authorization_code"]
    # a new session id (and CSRF token); the pre-sign-in session is gone
    new_cookie = pre.cookies[0].split(";")[0]
    assert new_cookie != cookie and "Max-Age=86400" in pre.cookies[0] and old_key not in m.sessions
    assert pre.csrf != demo_csrf
    a = api(m, "status", new_cookie, pre.csrf)
    assert a.app is not None and a.session.kind == "real" and made == [ME]
    # state is single use
    again = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "4/abc"}, hdr(new_cookie), "x")
    assert again.response[0] == 400
    # the refresh token is stored encrypted, mode 600, in a folder named by the address's hash
    d = os.path.join(m.cfg.data, "accounts", hosted.email_hash(ME))
    raw = open(os.path.join(d, "token.enc"), "rb").read()
    assert b"secret-refresh" not in raw and ME.encode() not in raw
    assert stat.S_IMODE(os.stat(os.path.join(d, "token.enc")).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert m.vault.load(ME)["refresh_token"] == "1//secret-refresh"


def test_oauth_state_bound_to_browser_and_expiring(tmp_path, google):
    g = google[0]
    clock = Clock()
    m, _ = real_mgr(tmp_path, google, clock)
    cookie, _ = visit(m)
    other, _ = visit(m, ip="203.0.113.99")
    q = _start(m, cookie)
    g.reply = _good_reply(m)
    # another browser can't finish this sign-in
    assert m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(other), "x").response[0] == 400
    # and the state was used up by that attempt
    assert m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x").response[0] == 400
    q = _start(m, cookie)
    clock.t += hosted.STATE_TTL + 1
    assert m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x").response[0] == 400
    assert m.prepare("GET", "/oauth/callback", {"state": "forged", "code": "c"}, hdr(cookie), "x").response[0] == 400


def test_oauth_refuses_unlisted_accounts_and_bad_claims(tmp_path, google):
    g = google[0]
    m, made = real_mgr(tmp_path, google)
    for reply in (
        _good_reply(m, email="stranger@example.com"),
        _good_reply(m, aud="someone-else"),
        _good_reply(m, iss="https://evil.example"),
        _good_reply(m, exp=m.now() - 5),
        _good_reply(m, email_verified=False),
    ):
        cookie, _ = visit(m)
        q = _start(m, cookie)
        g.reply = reply
        n = len(g.requests)
        pre = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x")
        assert pre.response[0] in (400, 403) and pre.response[2].count(b"secret") == 0
        assert any(p == "/revoke" for p, _ in g.requests[n:])  # tokens revoked, not kept
    assert made == [] and not os.path.exists(os.path.join(m.cfg.data, "accounts", hosted.email_hash("stranger@example.com"), "token.enc"))
    # Gmail permission not granted
    cookie, _ = visit(m)
    q = _start(m, cookie)
    g.reply = dict(_good_reply(m), scope="openid email")
    assert m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x").response[0] == 400


def test_allowlist_checked_on_every_request_and_absolute_timeout(tmp_path, google):
    g = google[0]
    clock = Clock()
    m, _ = real_mgr(tmp_path, google, clock)
    cookie, _ = visit(m)
    q = _start(m, cookie)
    g.reply = _good_reply(m)
    pre = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x")
    real_cookie, csrf = pre.cookies[0].split(";")[0], pre.csrf
    assert api(m, "status", real_cookie, csrf).session.kind == "real"
    # removed from the allowlist (config reload): the very next request is a fresh demo session
    m.cfg.allowed = frozenset()
    nxt = api(m, "status", real_cookie, csrf)
    assert nxt.response[0] == 403 and nxt.session.kind == "demo"
    # absolute lifetime: 24 h even when active
    m.cfg.allowed = frozenset({ME})
    cookie, _ = visit(m)
    q = _start(m, cookie)
    g.reply = _good_reply(m)
    pre = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x")
    real_cookie, csrf = pre.cookies[0].split(";")[0], pre.csrf
    for _ in range(25):
        clock.t += 3600
        api(m, "status", real_cookie, csrf)  # active every hour
    assert api(m, "status", real_cookie, csrf).session.kind == "demo"


def test_logout_forgets_session_and_can_revoke(tmp_path, google):
    g = google[0]
    m, _ = real_mgr(tmp_path, google)
    cookie, _ = visit(m)
    q = _start(m, cookie)
    g.reply = _good_reply(m)
    pre = m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x")
    real_cookie, csrf = pre.cookies[0].split(";")[0], pre.csrf
    out = api(m, "logout", real_cookie, csrf, "POST", query={"revoke": "1"})
    assert out.response[0] == 200 and "Max-Age=0" in out.cookies[0]
    assert m.vault.load(ME) is None and any(p == "/revoke" for p, _ in g.requests)
    assert api(m, "status", real_cookie, csrf).session.kind == "demo"


def test_signin_rate_limited(tmp_path, google):
    m, _ = real_mgr(tmp_path, google)
    m.signin_limit = hosted.Limiter(2, 600)
    cookie, _ = visit(m)
    codes = [m.prepare("GET", "/oauth/start", {}, hdr(cookie), "x").response[0] for _ in range(3)]
    assert codes == [303, 303, 429]


def test_token_vault_round_trip_and_wrong_key(tmp_path):
    pytest.importorskip("cryptography")
    from cryptography.fernet import Fernet

    v = hosted.TokenVault(str(tmp_path / "acc"), Fernet.generate_key())
    v.save(ME, {"refresh_token": "r1"})
    assert v.load(ME) == {"refresh_token": "r1"}
    other = hosted.TokenVault(str(tmp_path / "acc"), Fernet.generate_key())
    assert other.load(ME) is None  # the wrong key reads nothing
    v.forget(ME)
    assert v.load(ME) is None


def test_logs_hash_addresses_and_errors_hide_details(tmp_path, google, capsys):
    g = google[0]
    m, _ = real_mgr(tmp_path, google)
    cookie, _ = visit(m)
    q = _start(m, cookie)
    g.reply = _good_reply(m)
    m.prepare("GET", "/oauth/callback", {"state": q["state"], "code": "c"}, hdr(cookie), "x")
    err = capsys.readouterr().err
    assert '"event": "signin"' in err and ME not in err and "secret" not in err
    body = m.error_body(ValueError("owner@example.com leaked?"))
    assert "owner@example.com" not in body["error"] and "reference" in body["error"]
    assert "owner@example.com" not in capsys.readouterr().err


def test_status_for_the_page(tmp_path):
    m = mgr(tmp_path)
    cookie, csrf = visit(m)
    s = api(m, "status", cookie, csrf).session
    st = m.status(s)
    assert st["hosted"] and st["session"] == "demo" and st["can_sign_in"] is False and st["ai_per_day"] == 40
