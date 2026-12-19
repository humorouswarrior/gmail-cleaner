"""Hosted mode: one server for many visitors, behind HTTPS (see docs/HOSTING.md for the threat model). Off unless
GMAIL_CLEANER_HOSTED=1; nothing here changes how the app runs on your own computer (there, the AI default stays the
local model; only the hosted deployment's environment picks the cloud model).

Two kinds of session, chosen per browser by an HttpOnly, Secure, SameSite=Lax cookie named __Host-gc:

  demo  every visitor's default: a private synthetic mailbox behind its own in-process fake Gmail server (it has no
        Google credentials and can't reach Gmail), made on the first API call, thrown away after 2 h idle. At most
        GMAIL_CLEANER_MAX_SANDBOXES exist at once; the least recently used idle one makes room for a new visitor.
  real  a Google account named in GMAIL_CLEANER_ALLOWED_EMAILS, signed in through Google's web-server OAuth flow
        (authorization code + PKCE S256 + single-use state, fixed redirect URI). The refresh token is encrypted at
        rest (Fernet) under DATA/accounts/<sha256(email)>/ (folders 700, files 600), next to that account's cache.
        Anyone else is turned away and their tokens revoked, never stored. The allowlist is checked on every request.

Fail closed: real sign-in is switched on only when the allowlist, the Google client file and the token key are all
present and valid at start; otherwise the server runs the demo only.

Sessions: 256-bit random ids, kept server-side only as SHA-256 hashes, replaced at sign-in; 2 h idle timeout, 24 h
absolute for signed-in sessions. Every API call needs the session's CSRF token (X-GC-Token); state-changing calls
also need a same-origin Origin (or Sec-Fetch-Site: same-origin). Rate limits per client address on new sandboxes,
sign-in, AI calls and the API as a whole. Errors reach the visitor as plain messages, never stack traces. The log
is JSON lines with addresses hashed, and never holds tokens or mail.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlencode, urlsplit

import requests

COOKIE = "__Host-gc"
SCOPES = [
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.settings.basic",
]
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
STATE_TTL = 600
IDLE_TTL = 2 * 3600
REAL_TTL = 24 * 3600  # absolute lifetime of a signed-in session
HSTS = ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

# what a hosted visitor may not do: change the server's AI settings or key, start background timers, run the
# desktop sign-in flow or switch accounts (a session is one mailbox), or make the server fetch a URL they name
BLOCKED = {
    ("POST", "ai/settings"): "AI settings are fixed on the hosted app",
    ("POST", "ai/key"): "AI settings are fixed on the hosted app",
    ("GET", "ai/models"): "not available on the hosted app",
    ("GET", "automation"): "the daily background job runs only on your own computer",
    ("POST", "automation"): "the daily background job runs only on your own computer",
    ("POST", "automation/run"): "the daily background job runs only on your own computer",
    ("GET", "accounts"): "a hosted session is one mailbox: see the account menu",
    ("POST", "accounts/switch"): "sign out and sign in again to use another account",
    ("POST", "accounts/add"): "use “Sign in with Google” instead",
    ("POST", "accounts/remove"): "use “Sign out” instead",
}
# calls that may ask the cloud model (counted against the daily caps)
AI_CALLS = {("POST", "ai/classify"), ("POST", "ai/test"), ("POST", "nl/command"), ("POST", "nl/filter"), ("POST", "nl/preview")}


class HostedError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


def enabled() -> bool:
    return os.environ.get("GMAIL_CLEANER_HOSTED") == "1"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def h(value: str) -> str:
    """A short, stable hash for logs: never a full address or id in the log."""
    return hashlib.sha256(value.strip().lower().encode()).hexdigest()[:12]


def log(event: str, **fields) -> None:
    """One JSON line on stderr. Callers pass hashes (h()) for addresses and ids, and never tokens or mail."""
    print(json.dumps({"t": int(time.time()), "event": event, **fields}), file=sys.stderr, flush=True)


@dataclass
class Config:
    data: str = "/data"
    hosts: tuple[str, ...] = ()
    public_url: str = ""  # https://gmail.example.org; the redirect URI is fixed to this + /oauth/callback
    allowed: frozenset[str] = frozenset()
    google_client: str = ""  # path to the Web application client's JSON
    token_key: str = ""  # path to the Fernet key
    max_sandboxes: int = 20
    max_sessions: int = 2000  # sessions without a sandbox yet (page views)
    idle: int = IDLE_TTL
    ai_per_session: int = 40
    ai_per_user: int = 200
    ai_global: int = 400
    sandboxes_per_ip_hour: int = 6
    signins_per_ip_10min: int = 10
    ai_per_ip_10min: int = 30
    api_per_ip_min: int = 600
    trust_proxy: bool = True
    secure_cookie: bool = True  # False only to try hosted mode on http://localhost

    @classmethod
    def from_env(cls) -> Config:
        hosts = tuple(x.strip().lower() for x in os.environ.get("GMAIL_CLEANER_HOSTS", "").split(",") if x.strip())
        public = os.environ.get("GMAIL_CLEANER_PUBLIC_URL", "").rstrip("/") or (f"https://{hosts[0]}" if hosts else "")
        return cls(
            data=os.environ.get("GMAIL_CLEANER_HOSTED_DATA", "/data"),
            hosts=hosts,
            public_url=public,
            allowed=frozenset(e.strip().lower() for e in os.environ.get("GMAIL_CLEANER_ALLOWED_EMAILS", "").split(",") if e.strip()),
            google_client=os.environ.get("GMAIL_CLEANER_GOOGLE_CLIENT", "/run/secrets/google_client"),
            token_key=os.environ.get("GMAIL_CLEANER_TOKEN_KEY", "/run/secrets/token_key"),
            max_sandboxes=_env_int("GMAIL_CLEANER_MAX_SANDBOXES", 20),
            idle=_env_int("GMAIL_CLEANER_SANDBOX_IDLE", IDLE_TTL),
            ai_per_session=_env_int("GMAIL_CLEANER_AI_PER_SESSION_DAY", 40),
            ai_per_user=_env_int("GMAIL_CLEANER_AI_PER_USER_DAY", 200),
            ai_global=_env_int("GMAIL_CLEANER_AI_GLOBAL_DAY", 400),
            trust_proxy=os.environ.get("GMAIL_CLEANER_TRUST_PROXY", "1") == "1",
            secure_cookie=os.environ.get("GMAIL_CLEANER_INSECURE_COOKIE") != "1",
        )

    @property
    def redirect_uri(self) -> str:
        return self.public_url + "/oauth/callback"

    @property
    def origin(self) -> str:
        u = urlsplit(self.public_url)
        return f"{u.scheme}://{u.netloc}".lower()


@dataclass
class Session:
    key: str  # sha256 of the cookie's id: the raw id is never kept server-side
    csrf: str
    kind: str = "demo"  # demo | real
    email: str = ""
    ip: str = ""
    created: float = field(default_factory=time.time)
    seen: float = field(default_factory=time.time)
    app: object = None  # web.App, made on the first API call
    srv: object = None  # a demo's fake Gmail server
    dir: str = ""
    unsub_origin: str = ""  # a demo's own fake unsubscribe endpoint (plain http on 127.0.0.1)
    ai_day: str = ""
    ai_used: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def busy(self) -> bool:
        return bool(self.app is not None and getattr(self.app, "current", None) is not None)


@dataclass
class Prep:
    """What the web server does with a request in hosted mode: send `response` as is, or run the API call on `app`.
    Either way it sends the `cookies` (Set-Cookie values), and the page embeds `csrf`."""

    session: Session | None = None
    app: object = None
    csrf: str = ""
    cookies: list[str] = field(default_factory=list)
    response: tuple[int, list[tuple[str, str]], bytes] | None = None


class Limiter:
    """At most `n` events per `window` seconds per key."""

    def __init__(self, n: int, window: float):
        self.n, self.window, self.hits, self.lock = n, window, {}, threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        with self.lock:
            q = [t for t in self.hits.get(key, []) if now - t < self.window]
            ok = len(q) < self.n
            if ok:
                q.append(now)
            self.hits[key] = q
            if len(self.hits) > 20_000:  # forget quiet keys
                self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
            return ok


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    return verifier, _b64url(hashlib.sha256(verifier.encode()).digest())


def email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def sid_hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _id_claims(id_token: str) -> dict:
    """The id_token's claims. It came straight from Google's token endpoint over TLS, which OpenID Connect accepts
    in place of checking the signature (Core 1.0, 3.1.3.7); audience, issuer, expiry and email are still checked."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as e:
        raise HostedError(400, "Google's answer couldn't be read; please try signing in again") from e
    if not isinstance(claims, dict):
        raise HostedError(400, "Google's answer couldn't be read; please try signing in again")
    return claims


def _page(title: str, text: str, code: int = 200) -> tuple[int, list[tuple[str, str]], bytes]:
    from html import escape

    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><body><h1>{escape(title)}</h1><p>{escape(text)}</p><p><a href='/'>Back to Gmail Cleaner</a></p>"
    ).encode()
    return (
        code,
        [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"), ("Content-Security-Policy", "default-src 'none'")],
        body,
    )


def _redirect(url: str) -> tuple[int, list[tuple[str, str]], bytes]:
    return 303, [("Location", url), ("Cache-Control", "no-store")], b""


def _json(obj, code: int) -> tuple[int, list[tuple[str, str]], bytes]:
    return code, [("Content-Type", "application/json"), ("Cache-Control", "no-store")], json.dumps(obj).encode()


class TokenVault:
    """Refresh tokens, encrypted at rest with Fernet, one folder per account (mode 700, files 600)."""

    def __init__(self, root: str, key: bytes):
        from cryptography.fernet import Fernet  # the optional "hosted" extra

        self.root, self.f = root, Fernet(key)
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)

    def dir(self, email: str) -> str:
        d = os.path.join(self.root, email_hash(email))
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    def _path(self, email: str) -> str:
        return os.path.join(self.dir(email), "token.enc")

    def save(self, email: str, data: dict) -> None:
        path = self._path(email)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(self.f.encrypt(json.dumps(data).encode()))
        os.replace(tmp, path)

    def load(self, email: str) -> dict | None:
        from cryptography.fernet import InvalidToken

        try:
            with open(self._path(email), "rb") as f:
                return json.loads(self.f.decrypt(f.read()))
        except (FileNotFoundError, InvalidToken, ValueError):
            return None

    def forget(self, email: str) -> None:
        try:
            os.remove(self._path(email))
        except FileNotFoundError:
            pass


class Quota:
    """Daily AI calls: overall (demo visitors) and per signed-in account, kept in a file across restarts."""

    def __init__(self, path: str):
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path) as f:
                self.d = json.load(f)
        except (FileNotFoundError, ValueError):
            self.d = {}

    def _today(self) -> dict:
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if self.d.get("day") != day:
            self.d = {"day": day, "global": 0, "users": {}}
        return self.d

    def take(self, key: str | None, limit: int, global_limit: int | None) -> int:
        """Count one call; returns how many are left. Raises HostedError(429) at a cap."""
        with self.lock:
            d = self._today()
            if global_limit is not None and d["global"] >= global_limit:
                raise HostedError(429, "the demo's AI allowance for today is used up; it resets at midnight UTC")
            used = d["users"].get(key, 0) if key else 0
            if key and used >= limit:
                raise HostedError(429, f"you've used today's {limit} AI requests; they reset at midnight UTC")
            if key:
                d["users"][key] = used + 1
            if global_limit is not None:
                d["global"] += 1
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)
            return (limit - used - 1) if key else (global_limit - d["global"])


class Hosted:
    """Sessions, sandboxes, sign-in and limits for the hosted app. `app_factory(account)` makes the web app's
    per-mailbox object (web.App); the other factories exist so tests can swap in fakes."""

    def __init__(self, cfg: Config, app_factory, demo_factory=None, real_factory=None, now=time.time):
        if os.environ.get("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE") == "1":
            raise RuntimeError("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE must not be set in hosted mode")
        if not cfg.hosts or not cfg.public_url:
            raise RuntimeError("hosted mode needs GMAIL_CLEANER_HOSTS (and so a public URL)")
        self.cfg, self.app_factory, self.now = cfg, app_factory, now
        self.demo_factory = demo_factory or _make_demo
        self.real_factory = real_factory or self._make_real
        self.sessions: dict[str, Session] = {}  # by sha256(session id)
        self.pending: dict[str, dict] = {}  # OAuth state -> {session, verifier, at}
        self.lock = threading.Lock()
        self.sandbox_limit = Limiter(cfg.sandboxes_per_ip_hour, 3600)
        self.signin_limit = Limiter(cfg.signins_per_ip_10min, 600)
        self.ai_limit = Limiter(cfg.ai_per_ip_10min, 600)
        self.api_limit = Limiter(cfg.api_per_ip_min, 60)
        os.makedirs(cfg.data, mode=0o700, exist_ok=True)
        sessions_dir = os.path.join(cfg.data, "sessions")
        os.makedirs(sessions_dir, mode=0o700, exist_ok=True)
        for name in os.listdir(sessions_dir):  # a previous run's sandboxes went with its fake servers
            shutil.rmtree(os.path.join(sessions_dir, name), ignore_errors=True)
        self.quota = Quota(os.path.join(cfg.data, "ai_quota.json"))
        self.client, self.vault, why = self._load_secrets()
        self.real_enabled = self.client is not None and self.vault is not None
        log("start", real_sign_in=self.real_enabled, reason=why, allowed=len(cfg.allowed), hosts=list(cfg.hosts))

    # ---------- secrets: fail closed ----------

    def _load_secrets(self):
        """(client, vault, reason): both or neither. Anything missing or malformed switches real sign-in off."""
        if not self.cfg.allowed:
            return None, None, "no allowed accounts"
        try:
            with open(self.cfg.google_client) as f:
                info = (json.load(f) or {}).get("web") or {}
        except (OSError, ValueError, AttributeError):
            return None, None, "no Google client file"
        if not (info.get("client_id") and info.get("client_secret")):
            return None, None, "the Google client isn't a Web application client"
        redirects = info.get("redirect_uris")
        if redirects is not None and self.cfg.redirect_uri not in redirects:
            return None, None, "the Google client doesn't list this server's redirect URI"
        client = {
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "auth_uri": info.get("auth_uri", "https://accounts.google.com/o/oauth2/v2/auth"),
            "token_uri": info.get("token_uri", "https://oauth2.googleapis.com/token"),
        }
        for k in ("auth_uri", "token_uri"):
            if not client[k].startswith("https://") and os.environ.get("GMAIL_CLEANER_TEST_OAUTH") != "1":
                return None, None, "the Google client's endpoints must be https"
        try:
            with open(self.cfg.token_key) as f:
                key = f.read().strip().encode()
            vault = TokenVault(os.path.join(self.cfg.data, "accounts"), key)
        except ImportError:
            return None, None, "the cryptography package isn't installed"
        except (OSError, ValueError):
            return None, None, "no valid token key"
        return client, vault, "ok"

    # ---------- requests ----------

    def host_ok(self, host: str) -> bool:
        host = (host or "").lower()
        host = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
        return host in self.cfg.hosts

    def client_ip(self, headers, peer: str) -> str:
        """The visitor's address: the last X-Forwarded-For hop (the one our Caddy appended), else the peer."""
        if self.cfg.trust_proxy:
            last = (headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if last:
                return last
        return peer

    def same_origin(self, headers) -> bool:
        """A state-changing request must come from our own page: its Origin is ours, or (when the browser sends
        Origin: null because of Referrer-Policy: no-referrer) Sec-Fetch-Site says same-origin."""
        origin = (headers.get("Origin") or "").strip().lower()
        if origin and origin != "null":
            return origin == self.cfg.origin
        return (headers.get("Sec-Fetch-Site") or "").strip().lower() == "same-origin"

    def prepare(self, method: str, path: str, query: dict, headers, peer: str) -> Prep:
        """Everything hosted mode adds to a request, in one place (see web.Handler._route)."""
        if not self.host_ok(headers.get("Host") or ""):
            return Prep(response=_json({"error": "forbidden host"}, 403))
        ip = self.client_ip(headers, peer)
        if not self.api_limit.allow("api:" + ip, self.now()):
            return Prep(response=_json({"error": "too many requests; slow down a little"}, 429))
        self.cleanup()
        sess, cookies = self._session(headers.get("Cookie") or "", ip)
        pre = Prep(session=sess, csrf=sess.csrf, cookies=cookies)
        api = path[5:] if path.startswith("/api/") else None
        try:
            if method == "POST" and not self.same_origin(headers):
                raise HostedError(403, "cross-site request refused")
            if path == "/oauth/start" and method == "GET":
                pre.response = _redirect(self.oauth_start(sess, ip, login_hint=query.get("hint", "")))
                return pre
            if path == "/oauth/callback" and method == "GET":
                new, cookie = self.oauth_callback(sess, query, ip)
                pre.session, pre.csrf, pre.cookies = new, new.csrf, [cookie]
                pre.response = _redirect("/")
                return pre
            if api is None:
                return pre  # the page or a static file: no sandbox needed yet
            if not secrets.compare_digest(headers.get("X-GC-Token") or "", sess.csrf):
                raise HostedError(403, "missing or wrong token (reload the page)")
            if (method, api) == ("POST", "logout"):
                pre.cookies = [self.logout(sess, revoke=str(query.get("revoke", "")) == "1")]
                pre.response = _json({"ok": True}, 200)
                return pre
            if (method, api) in BLOCKED:
                raise HostedError(403, BLOCKED[(method, api)])
            if self.is_ai_call(method, api, query):
                if not self.ai_limit.allow("ai:" + ip, self.now()):
                    raise HostedError(429, "too many AI requests; please wait a few minutes")
                self.ai_quota_check(sess)
            pre.app = self.ensure_app(sess, ip)
        except HostedError as e:
            if e.code == 401 and api is not None:  # the sign-in is gone: back to a fresh demo session
                pre.cookies = [self.cookie("", max_age=0)]
            pre.response = _json({"error": e.msg}, e.code) if api is not None else _page("Couldn't sign you in", e.msg, e.code)
        return pre

    def status(self, sess: Session | None) -> dict:
        """Merged into GET /api/status, so the page can offer "Sign in with Google" or "Sign out"."""
        if not sess:
            return {"hosted": True}
        today = time.strftime("%Y-%m-%d", time.gmtime())
        return {
            "hosted": True,
            "session": sess.kind,
            "email": sess.email or None,
            "can_sign_in": self.real_enabled,
            "sign_in_url": "/oauth/start" if self.real_enabled else None,
            "ai_per_day": self.cfg.ai_per_user if sess.kind == "real" else self.cfg.ai_per_session,
            "ai_used_today": sess.ai_used if sess.ai_day == today else 0,
        }

    def error_body(self, exc: BaseException) -> dict:
        """What a visitor sees for an unexpected server error: a reference, never a stack trace or message."""
        ref = secrets.token_hex(4)
        log("error", ref=ref, type=type(exc).__name__)
        return {"error": f"something went wrong on the server (reference {ref})"}

    # ---------- sessions ----------

    @property
    def cookie_name(self) -> str:
        return COOKIE if self.cfg.secure_cookie else "gc"  # __Host- cookies need https

    def cookie(self, sid: str, max_age: int | None = None) -> str:
        parts = [f"{self.cookie_name}={sid}", "Path=/", "HttpOnly", "SameSite=Lax"]
        if self.cfg.secure_cookie:
            parts.append("Secure")
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        return "; ".join(parts)

    def _new(self, ip: str, kind: str = "demo", email: str = "") -> tuple[Session, str]:
        sid = secrets.token_urlsafe(32)  # 256 bits
        now = self.now()
        return Session(key=sid_hash(sid), csrf=secrets.token_urlsafe(32), kind=kind, email=email, ip=ip, created=now, seen=now), sid

    def _session(self, cookie_header: str, ip: str) -> tuple[Session, list[str]]:
        sid = ""
        try:
            c = SimpleCookie(cookie_header)
            if self.cookie_name in c:
                sid = c[self.cookie_name].value
        except CookieError:
            pass
        now = self.now()
        with self.lock:
            s = self.sessions.get(sid_hash(sid)) if 20 <= len(sid) <= 100 else None
            if s and s.kind == "real" and s.email not in self.cfg.allowed:  # the allowlist, on every request
                self.sessions.pop(s.key, None)
                gone, s = s, None
            else:
                gone = None
            if s:
                s.seen = now
                return s, []
            if len(self.sessions) >= self.cfg.max_sessions:  # drop the oldest page views that never used the API
                idle = sorted((x for x in self.sessions.values() if x.app is None and x.kind == "demo"), key=lambda x: x.seen)
                for x in idle[: max(1, len(idle) // 4)]:
                    self.sessions.pop(x.key, None)
            s, raw = self._new(ip)
            self.sessions[s.key] = s
        if gone:
            log("session_dropped", why="not allowed", user=h(gone.email))
            self._close(gone)
        return s, [self.cookie(raw)]

    def ensure_app(self, sess: Session, ip: str = ""):
        """The session's web app: the demo sandbox (made now if new) or the signed-in account."""
        with sess.lock:
            if sess.app is not None:
                return sess.app
            if sess.kind == "real":
                acct = self.real_factory(sess.email)
                sess.dir = self.vault.dir(sess.email)
            else:
                if not self.sandbox_limit.allow("sb:" + (ip or sess.ip), self.now()):
                    raise HostedError(429, "too many new demo mailboxes from your network; please try again in an hour")
                self._make_room(sess)
                sess.dir = os.path.join(self.cfg.data, "sessions", sess.key[:32])
                os.makedirs(sess.dir, mode=0o700, exist_ok=True)
                acct, sess.srv, sess.unsub_origin = self.demo_factory(sess.dir)
            app = self.app_factory(acct)
            app.token = sess.csrf  # the page's token is the session's
            app.unsub_http_ok = lambda url, s=sess: self.allow_http_unsubscribe(s, url)  # for actions.unsubscribe
            sess.app = app
            if sess.kind == "demo":
                log("sandbox", session=sess.key[:12], live=self.live_sandboxes())
            return app

    def live_sandboxes(self) -> int:
        return sum(1 for s in self.sessions.values() if s.kind == "demo" and s.app is not None)

    def _make_room(self, sess: Session) -> None:
        with self.lock:
            live = [s for s in self.sessions.values() if s.kind == "demo" and s.app is not None and s is not sess]
            if len(live) < self.cfg.max_sandboxes:
                return
            idle = sorted((s for s in live if not s.busy), key=lambda s: s.seen)
            if not idle:
                raise HostedError(503, "the demo is busy right now; please try again in a few minutes")
            victim = idle[0]
            self.sessions.pop(victim.key, None)
        self._close(victim)

    def _close(self, s: Session) -> None:
        app, s.app = s.app, None
        pool = getattr(app, "pool", None)
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        if s.srv is not None:
            try:
                s.srv.shutdown()
                s.srv.server_close()
            except Exception:
                pass
            s.srv = None
        if s.kind == "demo" and s.dir:
            shutil.rmtree(s.dir, ignore_errors=True)

    def cleanup(self) -> None:
        """Drop sessions idle past the limit (2 h) and signed-in ones past their 24 h lifetime."""
        now = self.now()
        with self.lock:
            gone = [
                s
                for s in self.sessions.values()
                if not s.busy and (now - s.seen > self.cfg.idle or (s.kind == "real" and now - s.created > REAL_TTL))
            ]
            for s in gone:
                self.sessions.pop(s.key, None)
            for st, p in list(self.pending.items()):
                if now - p["at"] > STATE_TTL:
                    self.pending.pop(st, None)
        for s in gone:
            self._close(s)

    def shutdown(self) -> None:
        with self.lock:
            all_ = list(self.sessions.values())
            self.sessions.clear()
        for s in all_:
            self._close(s)

    # ---------- AI caps ----------

    def is_ai_call(self, method: str, api: str, query: dict) -> bool:
        if (method, api) in AI_CALLS:
            return True
        return method == "GET" and api == "suggestions/rules" and str(query.get("ai", "0")) not in ("", "0", "false")

    def ai_quota_check(self, sess: Session) -> int:
        """Count one AI call; HostedError(429) past a cap. Returns the calls left today."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if sess.ai_day != day:
            sess.ai_day, sess.ai_used = day, 0
        if sess.kind == "real":
            left = self.quota.take("u:" + email_hash(sess.email), self.cfg.ai_per_user, None)
        else:
            if sess.ai_used >= self.cfg.ai_per_session:
                raise HostedError(429, f"this demo session has used its {self.cfg.ai_per_session} AI requests for today")
            self.quota.take(None, 0, self.cfg.ai_global)
            left = self.cfg.ai_per_session - sess.ai_used - 1
        sess.ai_used += 1
        return left

    # ---------- unsubscribe ----------

    def allow_http_unsubscribe(self, sess: Session | None, url: str) -> bool:
        """Plain-http one-click unsubscribe only to a demo sandbox's own fake server. Real mail must use https to a
        public address (actions.public_url checks that)."""
        if not sess or sess.kind != "demo" or not sess.unsub_origin:
            return False
        u, o = urlsplit(url), urlsplit(sess.unsub_origin)
        return (u.scheme, u.hostname, u.port) == (o.scheme, o.hostname, o.port)

    # ---------- Google sign-in ----------

    def oauth_start(self, sess: Session, ip: str, login_hint: str = "", consent: bool = False) -> str:
        if not self.real_enabled:
            raise HostedError(403, "signing in with a real Gmail account isn't available on this server; the demo works without it")
        if not self.signin_limit.allow("start:" + ip, self.now()):
            raise HostedError(429, "too many sign-in attempts; please wait a few minutes")
        state = secrets.token_urlsafe(32)
        verifier, challenge = pkce_pair()
        with self.lock:
            if len(self.pending) > 1000:
                for st, _ in sorted(self.pending.items(), key=lambda kv: kv[1]["at"])[:500]:
                    self.pending.pop(st, None)
            self.pending[state] = {"session": sess.key, "verifier": verifier, "at": self.now()}
        params = {
            "client_id": self.client["client_id"],
            "redirect_uri": self.cfg.redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent" if consent else "select_account consent",
        }
        if login_hint and "@" in login_hint and len(login_hint) < 200:
            params["login_hint"] = login_hint
        return self.client["auth_uri"] + "?" + urlencode(params)

    def oauth_callback(self, sess: Session, query: dict, ip: str) -> tuple[Session, str]:
        """Finish signing in: the new signed-in session and its cookie. HostedError carries a message for the
        visitor (shown as a small page)."""
        if not self.real_enabled:
            raise HostedError(403, "signing in with a real Gmail account isn't available on this server")
        if not self.signin_limit.allow("cb:" + ip, self.now()):
            raise HostedError(429, "too many sign-in attempts; please wait a few minutes")
        if query.get("error"):
            raise HostedError(400, "Google sign-in was cancelled")
        state, code = query.get("state", ""), query.get("code", "")
        with self.lock:
            p = self.pending.pop(state, None) if state else None  # single use, whatever happens next
        if not p or not secrets.compare_digest(p["session"], sess.key) or self.now() - p["at"] > STATE_TTL:
            raise HostedError(400, "this sign-in link has expired or was started in another browser; please start again")
        if not code or len(code) > 2048:
            raise HostedError(400, "Google didn't send a sign-in code")
        c = self.client
        try:
            r = requests.post(
                c["token_uri"],
                data={
                    "code": code,
                    "client_id": c["client_id"],
                    "client_secret": c["client_secret"],
                    "redirect_uri": self.cfg.redirect_uri,
                    "grant_type": "authorization_code",
                    "code_verifier": p["verifier"],
                },
                timeout=20,
                allow_redirects=False,
            )
            tok = r.json() if r.status_code < 400 else None
        except (requests.RequestException, ValueError) as e:
            raise HostedError(502, "couldn't reach Google to finish signing in") from e
        if not isinstance(tok, dict):
            raise HostedError(400, "Google refused the sign-in code; please start again")
        claims = _id_claims(str(tok.get("id_token", "")))
        email = str(claims.get("email", "")).strip().lower()
        try:
            fresh = float(claims.get("exp", 0)) > self.now()
        except (TypeError, ValueError):
            fresh = False
        if not (
            claims.get("aud") == c["client_id"]
            and claims.get("iss") in ISSUERS
            and fresh
            and claims.get("email_verified") in (True, "true")
            and email
        ):
            _revoke(tok)
            log("signin_refused", why="claims")
            raise HostedError(400, "Google's answer didn't check out; please try again")
        if email not in self.cfg.allowed:
            _revoke(tok)  # never keep a sign-in we won't use
            log("signin_refused", why="not allowed", user=h(email))
            raise HostedError(
                403,
                "That Google account isn't on this server's list. The public demo works without signing in; to clean up "
                "your own mailbox, run Gmail Cleaner on your computer (free and open source).",
            )
        if GMAIL_SCOPE not in str(tok.get("scope") or "").split():
            _revoke(tok)
            raise HostedError(400, "Gmail access wasn't granted; please sign in again and tick the Gmail permission")
        old = self.vault.load(email) or {}
        refresh = tok.get("refresh_token") or old.get("refresh_token")
        if not refresh:
            raise HostedError(400, "Google didn't return a long-term sign-in; please sign in again")
        self.vault.save(email, {"email": email, "refresh_token": refresh, "scopes": str(tok.get("scope") or "").split(), "at": int(self.now())})
        new, raw = self._new(ip, kind="real", email=email)  # a fresh id at sign-in: no session fixation
        with self.lock:
            self.sessions.pop(sess.key, None)
            self.sessions[new.key] = new
        self._close(sess)
        log("signin", user=h(email))
        return new, self.cookie(raw, max_age=REAL_TTL)

    def logout(self, sess: Session, revoke: bool = False) -> str:
        """Forget the session (with revoke, the stored Google sign-in too). Returns a cookie that clears it."""
        with self.lock:
            self.sessions.pop(sess.key, None)
        self._close(sess)
        if revoke and sess.kind == "real" and self.vault:
            _revoke({"refresh_token": (self.vault.load(sess.email) or {}).get("refresh_token")})
            self.vault.forget(sess.email)
        if sess.kind == "real":
            log("signout", user=h(sess.email), revoked=revoke)
        return self.cookie("", max_age=0)

    def _make_real(self, email: str):
        """The signed-in account: Gmail through the stored refresh token, with its own cache."""
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.credentials import Credentials

        from .core import Account
        from .gmail import API, Gmail
        from .store import Store

        data = self.vault.load(email) if self.vault else None
        if not data:
            raise HostedError(401, "your sign-in has expired; please sign in again")
        c = self.client
        creds = Credentials(
            None,
            refresh_token=data["refresh_token"],
            token_uri=c["token_uri"],
            client_id=c["client_id"],
            client_secret=c["client_secret"],
            scopes=data.get("scopes") or SCOPES,
        )
        store = Store(os.path.join(self.vault.dir(email), "cache.sqlite3"))
        return Account(Gmail(AuthorizedSession(creds), API), store, email)


def _revoke(tok: dict) -> None:
    t = tok.get("refresh_token") or tok.get("access_token")
    if not t:
        return
    try:
        requests.post(REVOKE_URL, data={"token": t}, timeout=10)
    except requests.RequestException:
        pass


def _make_demo(directory: str):
    """A synthetic mailbox behind its own in-process fake Gmail server (127.0.0.1, no Google credentials), synced
    into a cache in `directory`. Like core.demo_account, but plain-http unsubscribe isn't switched on process-wide."""
    from . import fake, sync
    from .core import Account
    from .gmail import Gmail
    from .store import Store

    mb = fake.Mailbox()
    srv, base = fake.serve(mb)
    origin = base.split("/gmail/")[0]
    fake.synthetic_mailbox(mb, unsub_base=origin)
    g = Gmail(requests.Session(), base, per_second=1000)
    acct = Account(g, Store(os.path.join(directory, "demo.sqlite3")), fake.ME, demo=True)
    sync.sync(g, acct.store)
    return acct, srv, origin


def main(argv=None) -> None:
    """python -m gmail_cleaner.hosted --host 0.0.0.0 --port 8770 (what the container runs; see deploy/)."""
    ap = argparse.ArgumentParser(prog="gmail-cleaner-hosted", description="Gmail Cleaner, hosted: public demo plus allowlisted sign-in")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8770)
    a = ap.parse_args(argv)
    os.environ["GMAIL_CLEANER_HOSTED"] = "1"
    from . import web

    mgr = Hosted(Config.from_env(), app_factory=web.App)
    srv, _ = web.make_server(None, a.port, host=a.host, hosted=mgr)
    stop = threading.Event()

    def sweep():  # idle sandboxes go even when nobody is visiting
        while not stop.wait(300):
            mgr.cleanup()

    threading.Thread(target=sweep, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        mgr.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
