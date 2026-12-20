"""The local web app: a small stdlib server on 127.0.0.1 and a single page (static/).

Security, as in doc-chat's web UI:
  * listens on 127.0.0.1 only;
  * every API call needs the random token generated at start and embedded in the page (X-GC-Token header),
    so other websites open in the same browser can't drive it;
  * the Host header must be a local name (stops DNS rebinding);
  * strict Content-Security-Policy: the page loads nothing from anywhere else and runs no inline script.

Long operations (sync, applying a plan, AI classification, retention) run as background jobs, several at once, on
a small thread pool; the page polls GET /api/jobs to draw a progress bar per job. Jobs that would touch the same
thing (the same senders, the same search, the folder list, or a second sync) are refused with a 409 that names the
job already doing it; everything else runs in parallel. Gmail's quota is shared fairly through one rate gate.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import re
import secrets
import threading
import time
import traceback
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__, actions, analyze, auth, core, filters, insights, llm, organize, sync
from .core import Account
from .gmail import GmailError, track

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"),
)
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
PLAN_TTL = 15 * 60
MAX_COMMAND = 1000  # characters in a plain-English command
WORKERS = 4  # jobs running at once (more wait their turn, shown as queued)
FINISHED_SHOWN = 120  # seconds a finished job stays in /api/jobs
COUNT = re.compile(r"(\d[\d,]*)\s*/\s*(\d[\d,]*)")


# "Include these too": every category a preview leaves alone can be included. Keys as the engine takes them,
# and the reason names the plans report.
INCLUDE_KEYS = ("starred", "important", "protected", "people", "sent")
REASON_KEY = {"starred": "starred", "important": "important", "protected": "protected", "people you write to": "people", "your own sent mail": "sent"}


def parse_include(b: dict) -> set[str]:
    """The categories to include anyway, from {"include": [...]} (the old include_important flag still counts)."""
    raw = b.get("include") or []
    if not isinstance(raw, list):
        raise ApiError(400, "include must be a list")
    bad = [str(x) for x in raw if str(x) not in INCLUDE_KEYS]
    if bad:
        raise ApiError(400, f"can't include {', '.join(bad)} (choose from {', '.join(INCLUDE_KEYS)})")
    inc = {str(x) for x in raw}
    if b.get("include_important"):
        inc.add("important")
    return inc


def _engine_takes_include() -> bool:
    return "include" in inspect.signature(actions.plan).parameters and "include" in inspect.signature(actions.plan_ids).parameters


def cleanup_module():
    """The Archive & Trash engine (gmail_cleaner.cleanup), or a clear 503 if this build doesn't have it."""
    try:
        return importlib.import_module("gmail_cleaner.cleanup")
    except ImportError as e:
        raise ApiError(503, "archive and trash clean-up isn't available in this version") from e


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


ENGINE_ERRORS = (actions.ActionError, organize.OrganizeError, llm.LLMError, filters.FilterError, auth.AuthError)


class Raw:
    """A non-JSON response (a file download)."""

    def __init__(self, data: bytes, content_type: str, filename: str | None = None):
        self.data, self.content_type, self.filename = data, content_type, filename


# ---------- jobs ----------


class Job:
    def __init__(self, kind: str, label: str, keys: set[str], total: int | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.label, self.keys = kind, label, keys
        self.status, self.progress, self.result, self.error = "queued", [], None, None
        self.done, self.total = 0, total
        self.started, self.finished = time.time(), None
        self.lock = threading.Lock()

    def say(self, msg: str) -> None:
        """A progress message; "fetched 450/9339"-style counts also move the bar."""
        self.progress.append(msg)
        del self.progress[:-20]
        m = COUNT.search(msg or "")
        if m:
            self.step(int(m.group(1).replace(",", "")), int(m.group(2).replace(",", "")))

    def step(self, done: int, total: int | None = None) -> None:
        with self.lock:
            if total is not None:
                self.total = total
            self.done = done if self.total is None else min(done, self.total)

    def add(self, n: int) -> None:
        with self.lock:
            self.done += n
            if self.total is not None:
                self.done = min(self.done, self.total)

    @property
    def percent(self) -> int | None:
        if self.status == "done":
            return 100
        if not self.total:
            return None
        return min(100, round(100 * self.done / self.total))

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "done": self.done,
            "total": self.total,
            "percent": self.percent,
            "message": self.error or (self.progress[-1] if self.progress else ""),
            "progress": self.progress[-1] if self.progress else "",
            "result": self.result,
            "error": self.error,
            "started": self.started,
            "finished": self.finished,
            "seconds": round((self.finished or time.time()) - self.started, 1),
        }


def sender_keys(senders) -> set[str]:
    return {"s:" + str(s).lower() for s in senders}


def plan_keys(p: actions.Plan) -> set[str]:
    """What a plan touches: its senders, or its search (for a search target)."""
    keys = set()
    for s in p.senders:
        keys.add("q:" + s[len("search: ") :] if s.startswith("search: ") else "s:" + s.lower())
    return keys


class App:
    def __init__(self, account: Account):
        self.acc = account
        self.token = secrets.token_hex(16)
        self.jobs: dict[str, Job] = {}
        self.plans: dict[str, tuple[float, actions.Plan]] = {}
        self.lock = threading.Lock()  # guards self.jobs and the claimed keys
        self.pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="gc-job")
        self.rule_sugg: dict[str, dict] = {}  # the suggested rules last shown, by id (one-click set-up finds them here)
        self.cmds: dict[str, tuple[float, dict]] = {}  # plain-English commands as parsed here: only these can be run

    @property
    def g(self):
        return self.acc.gmail

    @property
    def store(self):
        return self.acc.store

    @property
    def current(self) -> Job | None:
        """The oldest unfinished job (kept for the status endpoint)."""
        live = [j for j in self.jobs.values() if not j.finished]
        return min(live, key=lambda j: j.started) if live else None

    def _claim(self, keys: set[str], label: str) -> None:
        """Refuse work that overlaps a running job (same senders, search, folder list, or a second sync)."""
        for j in self.jobs.values():
            if not j.finished and j.keys & keys:
                what = sorted(j.keys & keys)[0]
                thing = {"sync": "a sync", "folders": "the folder list", "classify": "AI suggestions", "retention": "retention"}.get(
                    what, what.split(":", 1)[-1]
                )
                raise ApiError(409, f'busy: "{j.label}" is already working on {thing}; it\'ll be free when that finishes')

    def start(self, kind: str, label: str, fn, keys: set[str] | None = None, total: int | None = None, count_ids: bool = True) -> Job:
        """Run fn(job) in the background, in parallel with other jobs that don't overlap it."""
        keys = set(keys or {kind})
        with self.lock:
            self._claim(keys, label)
            job = Job(kind, label, keys, total)
            self.jobs[job.id] = job

        def run():
            job.status = "running"
            try:
                if count_ids:
                    with track(job.add):  # every batch of messages changed moves the bar
                        job.result = fn(job)
                else:  # the job reports its own steps (senders, rules, batches of senders)
                    job.result = fn(job)
                job.status = "done"
                if job.total is not None:
                    job.done = job.total
            except ENGINE_ERRORS as e:
                job.status, job.error = "error", str(e)
            except GmailError as e:
                job.status, job.error = "error", str(e)
            except Exception as e:  # never leave a job "running" forever
                traceback.print_exc()
                job.status, job.error = "error", f"{type(e).__name__}: {e}"
            finally:
                job.finished = time.time()
                with self.lock:
                    for jid in [j for j, x in self.jobs.items() if x.finished and time.time() - x.finished > 3600]:
                        self.jobs.pop(jid, None)

        self.pool.submit(run)
        return job

    def recent(self) -> list[dict]:
        now = time.time()
        with self.lock:
            jobs = [j for j in self.jobs.values() if not j.finished or now - j.finished < FINISHED_SHOWN]
        return [j.as_dict() for j in sorted(jobs, key=lambda j: j.started)]

    def quick(self, fn, keys: set[str] | None = None):
        """A small change done in the request (create a folder, protect a sender): refused only if a running job
        touches the same thing."""
        if keys:
            with self.lock:
                self._claim(keys, "")
        return fn()

    def archived_ids(self, senders: list[str]) -> list[str]:
        """Ids of these senders' archived mail: not in the inbox, Trash or Spam."""
        if not senders:
            return []
        marks = ",".join("?" * len(senders))
        with self.store.db() as c:
            rows = c.execute(
                f"SELECT id FROM messages WHERE from_addr IN ({marks}) AND labels NOT LIKE '% INBOX %' "
                "AND labels NOT LIKE '% TRASH %' AND labels NOT LIKE '% SPAM %' ORDER BY date DESC",
                senders,
            ).fetchall()
        return [r["id"] for r in rows]

    def label_names(self) -> dict[str, str]:
        return {lab["id"]: lab["name"] for lab in self.g.labels()}

    def resolve_spec(self, spec) -> dict:
        """A filter spec from the page: folder names become label ids (filters.py works on ids)."""
        spec = dict(spec or {})
        names = spec.pop("label", None)
        if names:
            ids = list(spec.get("label_ids") or [])
            for name in [names] if isinstance(names, str) else names:
                ids.append(organize.resolve_folder(self.g, str(name)))
            spec["label_ids"] = [i for i in ids if i != "ALL"]
        return filters.validate(spec)

    def peek_plan(self, pid: str) -> actions.Plan:
        item = self.plans.get(pid or "")
        if not item or time.time() - item[0] > PLAN_TTL:
            raise ApiError(410, "that preview has expired; preview the action again")
        return item[1]

    # ---- plans: preview first, then apply exactly what was previewed ----
    def keep_plan(self, p: actions.Plan) -> str:
        now = time.time()
        for pid in [k for k, (t, _) in self.plans.items() if now - t > PLAN_TTL]:
            self.plans.pop(pid, None)
        pid = secrets.token_hex(8)
        self.plans[pid] = (now, p)
        return pid

    def take_plan(self, pid: str) -> actions.Plan:
        item = self.plans.pop(pid or "", None)
        if not item or time.time() - item[0] > PLAN_TTL:
            raise ApiError(410, "that preview has expired; preview the action again")
        return item[1]

    def make_plan(self, b: dict) -> actions.Plan:
        kind = str(b.get("kind", ""))
        label = (b.get("label") or "").strip() or None
        source = organize.resolve_folder(self.g, b.get("source") or "inbox") if kind == "move" else "INBOX"
        inc = parse_include(b)
        force = bool(b.get("force"))
        if _engine_takes_include():
            common = {"include": inc, "force": force, "label": label, "source": source}
            if kind == "unlabel":  # the label's id (it must exist; removing it from emails never deletes it)
                try:
                    common["label_id"] = organize.resolve_folder(self.g, label or "")
                except organize.OrganizeError as e:
                    raise ApiError(400, str(e)) from e
        else:  # an older engine: important via its own flag, protected / people / sent through force; starred can't be
            common = {
                "include_important": "important" in inc,
                "force": force or bool(inc & {"protected", "people", "sent"}),
                "label": label,
                "source": source,
            }
        target = b.get("target") or {}
        if target.get("archived_from"):  # these senders' mail that's out of the inbox (Archive & Trash)
            who = [str(a).lower() for a in target["archived_from"]][:500]
            return actions.plan_ids(self.store, kind, self.archived_ids(who), **common)
        if target.get("ids"):
            return actions.plan_ids(self.store, kind, [str(i) for i in target["ids"]], **common)
        if target.get("filter") is not None:
            return actions.plan_filter(self.store, self.acc.me, kind, self.resolve_spec(target["filter"]), **common)
        if target.get("query"):
            return actions.plan_query(self.g, self.store, kind, str(target["query"]), **common)
        if target.get("domain"):
            who = actions.senders_in_domain(self.store, str(target["domain"]))
            if not who:
                raise ApiError(404, f"no mail from {target['domain']} in the cache (sync first?)")
        else:
            who = [str(s) for s in target.get("senders") or []]
            if not who:
                raise ApiError(400, "choose at least one sender, a domain or a search")
        return actions.plan(self.store, kind, who, older_than_days=int(b.get("older_than_days") or 0), **common)


# ---------- HTTP ----------


class Handler(BaseHTTPRequestHandler):
    app: App | None = None  # set by make_server (one app; in hosted mode each session has its own)
    hosted = None  # hosted.Hosted in hosted mode (sessions, sign-in, limits); None on your own computer
    _cookies: list[str] = []
    server_version = f"gmail-cleaner/{__version__}"

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        if self.hosted is not None:
            from .hosted import HSTS

            self.send_header(*HSTS)
            for c in self._cookies:
                self.send_header("Set-Cookie", c)
            self._cookies = []  # once per response
        super().end_headers()

    def _send(self, code: int, headers: list[tuple[str, str]], body: bytes):
        """A response hosted mode made itself (a redirect, a sign-in page, a refusal)."""
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        data = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _raw(self, r: Raw):
        self.send_response(200)
        self.send_header("Content-Type", r.content_type)
        self.send_header("Content-Length", str(len(r.data)))
        self.send_header("Cache-Control", "no-store")
        if r.filename:
            self.send_header("Content-Disposition", f'attachment; filename="{r.filename}"')
        self.end_headers()
        self.wfile.write(r.data)

    def _host_ok(self) -> bool:
        host = self.headers.get("Host") or ""
        host = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
        return host in LOCAL_HOSTS

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError as e:
            raise ApiError(400, "bad Content-Length") from e
        if n < 0:
            raise ApiError(400, "bad Content-Length")
        if n > 1_000_000:
            raise ApiError(413, "request too large")
        try:
            b = json.loads(self.rfile.read(n) or b"{}")
        except ValueError as e:
            raise ApiError(400, "invalid JSON") from e
        if not isinstance(b, dict):
            raise ApiError(400, "expected a JSON object")
        return b

    def _static(self, path: str, token: str | None = None):
        name = "index.html" if path in ("/", "/index.html") else path.removeprefix("/static/")
        if "/" in name or name.startswith(".") or not os.path.isfile(os.path.join(STATIC, name)):
            return self._json({"error": "not found"}, 404)
        with open(os.path.join(STATIC, name), "rb") as f:
            data = f.read()
        if name == "index.html":
            data = data.replace(b"__GC_TOKEN__", (token if token is not None else self.app.token).encode())
        self.send_response(200)
        self.send_header("Content-Type", TYPES.get(os.path.splitext(name)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if name == "index.html":
            self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _route(self, method: str):
        u = urlsplit(self.path)
        self._cookies = []
        app = self.app
        try:
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if self.hosted is not None:  # the Host check, session cookie, CSRF token, limits and sign-in: all in prepare()
                pre = self.hosted.prepare(method, u.path, q, self.headers, self.client_address[0])
                self._cookies = list(pre.cookies)
                if pre.response is not None:
                    return self._send(*pre.response)
                if not u.path.startswith("/api/"):
                    if method == "GET":
                        return self._static(u.path, token=pre.csrf)
                    raise ApiError(404, "not found")
                app = pre.app
                app.hosted, app.hosted_session = self.hosted, pre.session
            else:
                if not self._host_ok():
                    raise ApiError(403, "forbidden host")
                if not u.path.startswith("/api/"):
                    if method == "GET":
                        return self._static(u.path)
                    raise ApiError(404, "not found")
                token = self.headers.get("X-GC-Token") or ""
                if not secrets.compare_digest(token, self.app.token):
                    raise ApiError(403, "missing or wrong token (reload the page)")
            body = self._body() if method == "POST" else {}
            path = u.path[5:]
            fn = ROUTES.get((method, path))
            if not fn and method == "GET" and re.fullmatch(r"history/\d+", path):  # GET /api/history/<id>
                fn, q["id"] = api_history_detail, path.split("/")[1]
            if not fn:
                raise ApiError(404, "not found")
            out = fn(app, q, body)
            if isinstance(out, Raw):
                return self._raw(out)
            return self._json(out)
        except ApiError as e:
            self._json({"error": e.msg}, e.code)
        except ENGINE_ERRORS as e:
            self._json({"error": str(e)}, 400)
        except GmailError as e:
            self._json({"error": str(e)}, 502)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # an engine's own error (NLError, …) is the request's fault; anything else is ours
            if type(e).__module__.startswith("gmail_cleaner.") and type(e).__name__.endswith("Error"):
                return self._json({"error": str(e)}, 400)
            if self.hosted is not None:  # a reference for the logs, never a stack trace or message
                return self._json(self.hosted.error_body(e), 500)
            traceback.print_exc()
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def _int(q: dict, k: str, default: int = 0) -> int:
    try:
        return int(q.get(k, default) or default)
    except ValueError as e:
        raise ApiError(400, f"{k} must be a number") from e


# ---------- API ----------


def api_status(app: App, q, b):
    acc = app.acc
    return {
        "me": acc.me,
        "demo": acc.demo,
        "overview": analyze.overview(acc.store, acc.me),
        "cached": acc.store.count(),
        "synced": bool(acc.store.get_meta("history_id")),
        "last_sync": int(acc.store.get_meta("last_sync") or 0) or None,
        "job": app.current.as_dict() if app.current else None,
        "ai": {"local": llm.available("local"), "cloud": llm.available("cloud")},
        **(app.hosted.status(app.hosted_session) if getattr(app, "hosted", None) else {}),
    }


def api_sync(app: App, q, b):
    full = bool(b.get("full"))
    job = app.start(
        "sync", "Full sync" if full else "Sync", lambda j: sync.sync(app.g, app.store, full=full, progress=j.say), keys={"sync"}, count_ids=False
    )
    return job.as_dict()


def api_jobs(app: App, q, b):
    return {"jobs": app.recent()}


def api_job(app: App, q, b):
    job = app.jobs.get(q.get("id", ""))
    if not job:
        raise ApiError(404, "no such job")
    return job.as_dict()


def api_senders(app: App, q, b):
    rows = analyze.senders(
        app.store,
        app.acc.me,
        search=q.get("search", ""),
        min_count=_int(q, "min_count", 1),
        subscriptions_only=q.get("subscriptions_only") in ("1", "true"),
        older_than_days=_int(q, "older_than_days"),
        sort=q.get("sort", "count"),
        limit=min(_int(q, "limit", 500), 2000),
    )
    for r in rows:
        r["gmail_url"] = insights.gmail_link(app.acc.me, f"from:{r['from_addr']}")
    return {"senders": rows}


def _merge_suggestions(app: App, labels: dict[str, str] | None = None) -> list[dict]:
    """organize.suggest_merges, when the engine has it (it's optional: no suggestions otherwise)."""
    suggest = getattr(organize, "suggest_merges", None)
    if not suggest:
        return []
    try:
        return suggest(app.store, app.acc.me, labels if labels is not None else app.label_names()) or []
    except ENGINE_ERRORS:
        return []


def api_wins(app: App, q, b):
    labels = app.label_names()
    return {"wins": insights.quick_wins(app.store, app.acc.me, labels=labels, merges=_merge_suggestions(app, labels))}


def api_merges(app: App, q, b):
    """Suggested folder merges for the Tidy folders panel, and how many folders there are."""
    folders = organize.folders(app.g, app.store)
    return {"folders": len(folders), "suggestions": _merge_suggestions(app)}


def _merge_into(app: App, into: str, sources: list[str]) -> dict:
    many = getattr(organize, "merge_many", None)
    if many:
        return many(app.g, app.store, into, sources)
    moved, deleted = 0, []
    for src in sources:
        r = organize.merge_folders(app.g, app.store, src, into)
        moved += r.get("moved", r.get("changed", 0)) or 0
        deleted.append(src)
    return {"moved": moved, "deleted": deleted, "description": f"Merged {len(sources)} folder(s)"}


def api_folders_merge_many(app: App, q, b):
    """Merge folders: {groups: [{into: id, from: [id, ...]}, ...]} as one job (a bar; progress per email moved)."""
    groups = [g for g in b.get("groups") or [] if isinstance(g, dict) and g.get("into") and g.get("from")]
    if not groups:
        raise ApiError(400, "choose folders to merge")
    for g in groups:
        g["into"], g["from"] = str(g["into"]), [str(x) for x in g["from"] if str(x) != str(g["into"])]
        if not g["from"]:
            raise ApiError(400, "a folder can't be merged into itself")
    counts = {f["id"]: f.get("total", 0) for f in organize.folders(app.g, app.store)}
    total = sum(counts.get(x, 0) for g in groups for x in g["from"]) or None
    n = sum(len(g["from"]) for g in groups)

    def run(job):
        out = {"moved": 0, "deleted": [], "descriptions": []}
        for g in groups:
            r = _merge_into(app, g["into"], g["from"])
            out["moved"] += r.get("moved", 0) or 0
            out["deleted"] += list(r.get("deleted") or [])
            out["descriptions"].append(r.get("description", ""))
        out["description"] = "; ".join(d for d in out["descriptions"] if d)
        return out

    job = app.start("merge", f"Merge {n} folder{'' if n == 1 else 's'}", run, keys={"folders"}, total=total)
    return job.as_dict()


def api_storage(app: App, q, b):
    return insights.storage(app.store, app.acc.me)


def api_domains(app: App, q, b):
    rows = insights.domains(app.store, app.acc.me, sort=q.get("sort", "count"), limit=min(_int(q, "limit", 200), 2000))
    subscribed = {r["from_addr"] for r in analyze.senders(app.store, app.acc.me, subscriptions_only=True, limit=10000)}
    for d in rows:
        d["gmail_url"] = insights.gmail_link(app.acc.me, f"from:{d['domain']}")
        d["mailing_lists"] = [a for a in d["addresses"] if a in subscribed]
    return {"domains": rows}


def api_export(app: App, q, b):
    stamp = time.strftime("%Y-%m-%d")
    return Raw(insights.export_csv(app.store, app.acc.me).encode(), "text/csv; charset=utf-8", f"gmail-senders-{stamp}.csv")


def _with_links(app: App, msgs: list[dict]) -> list[dict]:
    for m in msgs:
        labels = m["labels"] if isinstance(m.get("labels"), list) else (m.get("labels") or "").split()
        m["labels"] = labels
        m["unread"], m["starred"], m["important"] = "UNREAD" in labels, "STARRED" in labels, "IMPORTANT" in labels
        m["gmail_url"] = filters.gmail_message_url(app.acc.me, m.get("thread_id"))
    return msgs


def api_sender(app: App, q, b):
    addr = q.get("addr", "").lower()
    msgs = _with_links(app, app.store.messages_of(addr, limit=min(_int(q, "limit", 50), 200)))
    try:
        rec = organize.recommend_for_sender(app.store, app.acc.me, addr, labels=app.label_names())
    except Exception:  # a suggestion is a nicety; the detail still loads without it
        rec = None
    return {
        "address": addr,
        "messages": msgs,
        "protected": addr in app.store.protected(),
        "gmail_url": insights.gmail_link(app.acc.me, f"from:{addr}"),
        "recommendation": rec,
    }


def api_largest(app: App, q, b):
    """The biggest emails, optionally only those larger than min_mb and older than older_than_days."""
    spec = {}
    if q.get("min_mb"):
        spec["larger_mb"] = float(q["min_mb"])
    if _int(q, "older_than_days"):
        spec["older_than_days"] = _int(q, "older_than_days")
    res = filters.run(app.store, app.acc.me, spec, sort="size_desc", limit=min(_int(q, "limit", 100), 500))
    return {"messages": res["rows"], "total": res["total"], "total_bytes": res["total_bytes"]}


def api_plan(app: App, q, b):
    p = app.make_plan(b)
    d = p.as_dict()
    skipped = sorted(k for k, v in p.skipped_ids.items() if v)
    keys = {**REASON_KEY, **(d.get("include_keys") or {})}
    return {
        "plan_id": app.keep_plan(p),
        **d,
        "skipped_kinds": skipped,
        "include_keys": keys,
        "includable": d.get("includable") or [r for r in skipped if r in keys],
        "included": sorted(parse_include(b)),
    }


SKIP_NOTES = {
    "starred": "You starred these. Starred emails are usually ones you wanted to keep.",
    "important": "Gmail marked these important.",
    "people you write to": "You've written to these senders.",
    "protected": "You protected these senders.",
    "your own sent mail": "These are emails you sent.",
}


def api_skipped(app: App, q, b):
    """The emails a previewed plan leaves alone for one reason (starred, important, …), up to 500."""
    p = app.peek_plan(q.get("plan_id", ""))
    reason = q.get("reason", "")
    ids = p.skipped_ids.get(reason, [])
    rows = app.store.snapshot(ids[:500])
    with app.store.db() as c:  # labels for the badges
        for r in rows:
            lab = c.execute("SELECT labels FROM messages WHERE id=?", (r["id"],)).fetchone()
            r["labels"] = lab["labels"] if lab else ""
    _with_links(app, rows)
    return {"reason": reason, "total": len(ids), "messages": rows, "note": SKIP_NOTES.get(reason, ""), "can_include": reason in REASON_KEY}


def api_apply(app: App, q, b):
    p = app.take_plan(str(b.get("plan_id", "")))
    job = app.start("apply", p.describe(), lambda j: actions.apply(app.g, app.store, p), keys=plan_keys(p), total=len(p.ids))
    return job.as_dict()


def api_undo(app: App, q, b):
    aid = int(b.get("action_id") or 0)
    a = app.store.action(aid)
    if not a:
        raise ApiError(404, f"no action {aid}")
    targets = [t for t in (a["target"] or "").split(", ") if t]
    keys = {f"undo:{aid}"} | {("q:" + t[8:]) if t.startswith("search: ") else ("s:" + t.lower()) for t in targets}
    label = f"Undo: {a['kind']} of {len(a['message_ids']):,} messages" if a["message_ids"] else f"Undo: {a['kind']}"
    job = app.start("undo", label, lambda j: actions.undo(app.g, app.store, aid), keys=keys, total=len(a["message_ids"]) or None)
    return job.as_dict()


def api_history(app: App, q, b):
    rows = app.store.actions(min(_int(q, "limit", 200), 1000))
    if q.get("kind"):
        rows = [r for r in rows if r["kind"] == q["kind"]]
    if _int(q, "days"):
        rows = [r for r in rows if r["at"] >= time.time() - _int(q, "days") * 86400]
    return {"actions": rows}


def api_history_detail(app: App, q, b):
    d = app.store.action_detail(_int(q, "id"))
    if not d:
        raise ApiError(404, "no such action")
    for m in d["messages"]:
        m["gmail_url"] = filters.gmail_message_url(app.acc.me, m.get("thread_id"))
    return d


def _unsub(app: App, sender: str) -> dict:
    """actions.unsubscribe, with the hosted demo's rule for plain-http links (only its own fake server's)."""
    return actions.unsubscribe(app.store, sender, allow_http=getattr(app, "unsub_http_ok", None))


def api_unsubscribe(app: App, q, b):
    sender = str(b.get("sender", ""))
    return app.quick(lambda: _unsub(app, sender), keys=sender_keys([sender]))


def api_unsubscribe_many(app: App, q, b):
    """Unsubscribe from several senders as one job, with progress per sender."""
    senders = [str(s) for s in b.get("senders") or [] if str(s).strip()]
    if not senders:
        raise ApiError(400, "choose at least one sender")

    def run(job):
        done, failed, manual = 0, 0, []
        for n, s in enumerate(senders, 1):
            try:
                r = _unsub(app, s)
                if r["method"] == "one-click" and r["ok"]:
                    done += 1
                else:
                    if r["method"] == "one-click":
                        failed += 1
                    manual.append({"s": s, "url": r.get("url"), "mailto": r.get("mailto")})
            except ENGINE_ERRORS as e:
                failed += 1
                manual.append({"s": s, "error": str(e)})
            job.step(n, len(senders))
        return {"done": done, "failed": failed, "manual": manual}

    n = len(senders)
    job = app.start("unsubscribe", f"Unsubscribe from {n} list{'' if n == 1 else 's'}", run, keys=sender_keys(senders), total=n, count_ids=False)
    return job.as_dict()


def api_filter(app: App, q, b):
    sender = str(b.get("sender", "")).strip()
    if not sender:
        raise ApiError(400, "give a sender")
    return app.quick(
        lambda: actions.make_filter(app.g, app.store, sender, label=(b.get("label") or None), mark_read=bool(b.get("mark_read"))),
        keys=sender_keys([sender]),
    )


def api_protect(app: App, q, b):
    sender = str(b.get("sender", "")).strip()
    if not sender:
        raise ApiError(400, "give a sender")
    app.store.protect(sender, bool(b.get("on", True)))
    return {"sender": sender.lower(), "protected": bool(b.get("on", True))}


def api_folders(app: App, q, b):
    return {"folders": organize.folders(app.g, app.store)}


def api_folder_create(app: App, q, b):
    return app.quick(lambda: {"id": organize.create_folder(app.g, str(b.get("name", "")))}, keys={"folders"})


def api_folder_rename(app: App, q, b):
    return app.quick(lambda: organize.rename_folder(app.g, app.store, str(b.get("id", "")), str(b.get("name", ""))), keys={"folders"})


def api_folder_merge(app: App, q, b):
    src, dst = str(b.get("src", "")), str(b.get("dst", ""))
    job = app.start("merge", "Merge folders", lambda j: organize.merge_folders(app.g, app.store, src, dst), keys={"folders"})
    return job.as_dict()


def api_folder_delete(app: App, q, b):
    return app.quick(lambda: organize.delete_folder(app.g, app.store, str(b.get("id", "")), force=bool(b.get("force"))), keys={"folders"})


def api_structure(app: App, q, b):
    return {"folders": organize.suggest_structure(app.store, app.acc.me, min_count=_int(q, "min_count", 3), labels=app.label_names())}


def api_structure_apply(app: App, q, b):
    mapping = b.get("mapping") or {}
    if not isinstance(mapping, dict) or not all(isinstance(v, list) for v in mapping.values()):
        raise ApiError(400, "mapping is {folder: [sender, ...]}")
    mapping = {organize.valid_folder(k): [str(s) for s in v] for k, v in mapping.items() if v}
    if not mapping:
        raise ApiError(400, "nothing to apply: every folder is empty")
    skip, filters = bool(b.get("skip_inbox", True)), bool(b.get("create_filters", True))
    # per-folder "Auto-file": those folders get a rule + Gmail filter per sender, so new mail is filed as it arrives;
    # the rest only have their existing mail moved. Without the list, create_filters applies to every folder.
    auto = b.get("auto_folders")
    auto = {organize.valid_folder(str(f)) for f in auto} if isinstance(auto, list) else (set(mapping) if filters else set())
    parts = [(True, {k: v for k, v in mapping.items() if k in auto}), (False, {k: v for k, v in mapping.items() if k not in auto})]
    everyone = [s for v in mapping.values() for s in v]

    def run(job):
        done, total = {"folders": 0, "senders": 0, "messages": 0, "rules": 0}, len(everyone)
        for make_filters, part in parts:
            if not part:
                continue
            base = done["senders"]
            r = organize.apply_structure(
                app.g, app.store, part, skip_inbox=skip, create_filters=make_filters, progress=lambda d, _t, base=base: job.step(base + d, total)
            )
            for k in done:
                done[k] += r.get(k, 0)
        return done

    job = app.start(
        "structure",
        f"Organise {len(everyone)} senders into {len(mapping)} folders",
        run,
        keys=sender_keys(everyone),
        total=len(everyone),
        count_ids=False,
    )
    return job.as_dict()


def api_rules(app: App, q, b):
    return {"rules": app.store.rules()}


def api_rule_add(app: App, q, b):
    days = b.get("retention_days")
    kwargs = {
        "skip_inbox": bool(b.get("skip_inbox", True)),
        "mark_read": bool(b.get("mark_read")),
        "retention_days": int(days) if days not in (None, "", 0, "0") else None,
        "retention_action": (b.get("retention_action") or None) if days not in (None, "", 0, "0") else None,
        "apply_now": bool(b.get("apply_now", True)),
        "include_important": bool(b.get("include_important")),
    }
    match, pattern, folder = str(b.get("match", "sender")), str(b.get("pattern", "")), (b.get("folder") or None)
    if match == "domain":
        keys = sender_keys(actions.senders_in_domain(app.store, pattern)) | {"d:" + pattern.lower().lstrip("@")}
    elif match == "query":
        keys = {"q:" + pattern}
    else:
        keys = sender_keys([pattern])
    job = app.start(
        "rule",
        f"Rule: {pattern} → {folder or 'no folder'}",
        lambda j: organize.add_rule(app.g, app.store, match, pattern, folder, **kwargs),
        keys=keys,
    )
    return job.as_dict()


def api_rule_delete(app: App, q, b):
    return app.quick(lambda: organize.delete_rule(app.g, app.store, int(b.get("id") or 0)), keys={"rules"})


def api_retention(app: App, q, b):
    if b.get("dry_run", True):
        return {"results": organize.run_retention(app.g, app.store, dry_run=True)}
    job = app.start(
        "retention", "Retention clean-up", lambda j: organize.run_retention(app.g, app.store, progress=j.step), keys={"retention"}, count_ids=False
    )
    return job.as_dict()


HOSTED_CLASSIFY_MAX = 60


def api_classify(app: App, q, b):
    backend = str(b.get("backend", "local"))
    if backend == "cloud" and not b.get("confirm_cloud"):
        raise ApiError(400, "the cloud model receives sender names, subject lines and previews: confirm to continue")
    llm.config(backend)  # fails fast without a key
    wanted = {s.lower() for s in b.get("senders") or []}
    rows = analyze.senders(app.store, app.acc.me, min_count=int(b.get("min_count") or 2), limit=int(b.get("limit") or 60))
    if wanted:
        rows = [r for r in analyze.senders(app.store, app.acc.me, limit=2000) if r["from_addr"] in wanted]
    if not rows:
        raise ApiError(400, "no senders to classify (sync first?)")
    if getattr(app, "hosted", None):  # one counted AI request is at most this many senders on the shared free tier
        rows = rows[:HOSTED_CLASSIFY_MAX]
    n = len(rows)
    job = app.start(
        "classify",
        f"AI suggestions ({backend}) for {n} sender{'' if n == 1 else 's'}",
        lambda j: llm.classify(app.store, rows, backend, progress=j.say),
        keys={"classify"},
        total=n,
        count_ids=False,
    )
    return job.as_dict()


# ---------- filter page ----------


def api_filter_run(app: App, q, b):
    spec = app.resolve_spec(b.get("spec"))
    res = filters.run(
        app.store,
        app.acc.me,
        spec,
        sort=str(b.get("sort") or "date_desc"),
        limit=min(int(b.get("limit") or 100), 500),
        offset=max(int(b.get("offset") or 0), 0),
    )
    query, missing = filters.to_gmail_query(spec, app.label_names())
    return {**res, "gmail_query": query, "unexpressible": missing}


def api_filter_export(app: App, q, b):
    import csv
    import io

    spec = app.resolve_spec(b.get("spec"))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["from", "name", "subject", "date", "size_bytes", "unread", "starred", "important", "category", "labels", "gmail_url"])
    offset = 0
    while True:
        res = filters.run(app.store, app.acc.me, spec, limit=500, offset=offset)
        for r in res["rows"]:
            w.writerow(
                [
                    r["from_addr"],
                    r["from_name"] or "",
                    r["subject"],
                    time.strftime("%Y-%m-%d", time.gmtime(r["date"] or 0)),
                    r["size"],
                    r["unread"],
                    r["starred"],
                    r["important"],
                    r["category"],
                    " ".join(r["labels"]),
                    r["gmail_url"],
                ]
            )
        offset += 500
        if offset >= res["total"]:
            break
    return Raw(out.getvalue().encode(), "text/csv; charset=utf-8", "filtered-emails.csv")


def api_filter_rule(app: App, q, b):
    """Make the filter a rule: a Gmail filter for new mail (and the existing mail filed now)."""
    spec = app.resolve_spec(b.get("spec"))
    query, missing = filters.to_gmail_query(spec, app.label_names())
    if missing or not query:
        raise ApiError(
            400, "this filter can't be a Gmail rule: " + (", ".join(missing) or "it has no criteria") + " can't be expressed in Gmail search"
        )
    folder = b.get("folder") or None
    kwargs = {"skip_inbox": bool(b.get("skip_inbox", True)), "mark_read": bool(b.get("mark_read")), "apply_now": True}
    job = app.start(
        "rule",
        f"Rule: {query} → {folder or 'no folder'}",
        lambda j: organize.add_rule(app.g, app.store, "query", query, folder, **kwargs),
        keys={"q:" + query},
    )
    return job.as_dict()


def api_views(app: App, q, b):
    return {"views": filters.views(app.store)}


def api_view_save(app: App, q, b):
    name = str(b.get("name", "")).strip()
    if not name:
        raise ApiError(400, "give the view a name")
    return filters.save_view(app.store, name, filters.validate(b.get("spec")))


def api_view_delete(app: App, q, b):
    return {"deleted": filters.delete_view(app.store, str(b.get("name", "")))}


# ---------- AI settings ----------


def api_ai_settings(app: App, q, b):
    s = llm.settings()
    if getattr(app, "hosted", None):  # the server's key: not even its last characters
        s["cloud"] = {**s["cloud"], "key_hint": ""}
    return s


def api_ai_settings_save(app: App, q, b):
    return llm.save_settings(b)


def api_ai_key(app: App, q, b):
    if b.get("remove"):
        llm.clear_cloud_key()
    else:
        key = str(b.get("key", "")).strip()
        if not key:
            raise ApiError(400, "paste the API key")
        llm.set_cloud_key(key)
    return llm.settings()  # never the key itself


def api_ai_test(app: App, q, b):
    return llm.test_backend(str(b.get("backend", "local")))


def api_ai_models(app: App, q, b):
    try:
        return {"models": llm.local_models(q.get("base_url") or None)}
    except Exception as e:  # the server isn't running: an empty list, and why
        return {"models": [], "error": str(e)}


# ---------- accounts ----------


def api_accounts(app: App, q, b):
    if app.acc.demo:
        return {"demo": True, "accounts": [], "current": app.acc.me}
    return {"demo": False, "accounts": auth.accounts(), "current": app.acc.me}


def _busy(app: App) -> bool:
    return any(not j.finished for j in app.jobs.values())


def api_account_switch(app: App, q, b):
    email = str(b.get("email", "")).strip().lower()
    if not email:
        raise ApiError(400, "choose an account")
    if app.acc.demo:
        raise ApiError(400, "the demo has no other accounts")
    if _busy(app):
        raise ApiError(409, "busy: wait for the running jobs to finish before switching accounts")
    acc = core.open_account(email, interactive=False)
    auth.set_current(email)
    with app.lock:
        app.acc = acc
        app.plans.clear()
    return {"current": acc.me, "synced": bool(acc.store.get_meta("history_id"))}


def api_account_add(app: App, q, b):
    if app.acc.demo:
        raise ApiError(400, "the demo has no other accounts")
    job = app.start(
        "account",
        "Add an account: finish signing in in the browser tab that opened",
        lambda j: {"email": auth.add_account(open_browser=True)},
        keys={"account"},
        count_ids=False,
    )
    return job.as_dict()


def api_account_remove(app: App, q, b):
    email = str(b.get("email", "")).strip().lower()
    if not email:
        raise ApiError(400, "choose an account")
    if app.acc.demo:
        raise ApiError(400, "the demo has no other accounts")
    if email == app.acc.me and _busy(app):
        raise ApiError(409, "busy: wait for the running jobs to finish first")
    auth.remove_account(email, delete_data=bool(b.get("delete_data")))
    if email == app.acc.me:
        others = [a["email"] for a in auth.accounts() if a["email"] != email]
        if others:
            acc = core.open_account(others[0], interactive=False)
            auth.set_current(others[0])
            with app.lock:
                app.acc, app.plans = acc, {}
        return {"removed": email, "current": others[0] if others else None, "signed_out": not others}
    return {"removed": email, "current": app.acc.me, "signed_out": False}


# ---------- folders: the Folders page ----------


def _folder_stats(app: App) -> dict[str, dict]:
    """label id -> {size, newest} from the cache (organize.folders has the counts)."""
    out: dict[str, dict] = {}
    with app.store.db() as c:
        for r in c.execute("SELECT labels, size, date FROM messages WHERE labels LIKE '% Label_%'"):
            for lid in r["labels"].split():
                if lid.startswith("Label_"):
                    st = out.setdefault(lid, {"size": 0, "newest": 0})
                    st["size"] += r["size"] or 0
                    st["newest"] = max(st["newest"], r["date"] or 0)
    return out


def folder_url(me: str, name: str) -> str:
    return f"https://mail.google.com/mail/?authuser={quote(me)}#label/{quote(name, safe='')}"


def api_folders_manage(app: App, q, b):
    """Everything the Folders page shows: the tree with counts, sizes and newest dates, the KPIs and merge ideas."""
    rows = organize.folders(app.g, app.store)
    stats = _folder_stats(app)
    names = [f["name"] for f in rows]
    for f in rows:
        st = stats.get(f["id"], {})
        f["leaf"] = f["name"].rsplit("/", 1)[-1]
        f["size"], f["newest"] = st.get("size", 0), st.get("newest") or None
        f["children"] = sum(1 for n in names if n.startswith(f["name"] + "/"))
        f["gmail_url"] = folder_url(app.acc.me, f["name"])
    empty = [f for f in rows if not f.get("total")]
    small = [f for f in rows if 0 < (f.get("total") or 0) <= 3]
    return {
        "folders": rows,
        "overview": {"count": len(rows), "empty": len(empty), "empty_ids": [f["id"] for f in empty], "small": len(small)},
        "suggestions": _merge_suggestions(app, {f["id"]: f["name"] for f in rows}),
    }


FOLDER_OPS = ("create", "rename", "move", "merge", "merge_many", "delete", "delete_many")


def api_folders_run(app: App, q, b):
    """One folder operation as a job (a bar in the tray, a line in History):
    {op: create, name} · {op: rename, id, name} · {op: move, id, parent (id, or "" for the top level)} ·
    {op: merge, id, into} · {op: merge_many, ids, into} · {op: delete, id, force} · {op: delete_many, ids, force}."""
    op = str(b.get("op", ""))
    if op not in FOLDER_OPS:
        raise ApiError(400, f"unknown folder operation (choose from {', '.join(FOLDER_OPS)})")
    folders = {f["id"]: f for f in organize.folders(app.g, app.store)}

    def need(lid) -> dict:
        if str(lid) not in folders:
            raise ApiError(404, "no such folder")
        return folders[str(lid)]

    def ids_of(key="ids") -> list[str]:
        raw = b.get(key)
        if not isinstance(raw, list) or not raw:
            raise ApiError(400, "choose at least one folder")
        out = list(dict.fromkeys(str(x) for x in raw))
        for lid in out:
            need(lid)
        return out

    total = None
    if op == "create":
        name = organize.valid_folder(str(b.get("name", "")))
        if any(f["name"].lower() == name.lower() for f in folders.values()):
            raise ApiError(400, f"a folder called {name!r} already exists")

        def run(job):
            lid = organize.create_folder(app.g, name)
            app.store.log_action("create-folder", name, f"created folder {name}", [], None)
            return {"id": lid, "description": f"Created {name}"}

        label = f"Create {name}"
    elif op in ("rename", "move"):
        f = need(b.get("id"))
        if op == "rename":
            new = organize.valid_folder(str(b.get("name", "")))
        else:
            parent = str(b.get("parent") or "")
            if parent:
                pf = need(parent)
                if pf["id"] == f["id"] or pf["name"].startswith(f["name"] + "/"):
                    raise ApiError(400, "a folder can't go inside itself")
                new = pf["name"] + "/" + f["name"].rsplit("/", 1)[-1]
            else:
                new = f["name"].rsplit("/", 1)[-1]
        if new == f["name"]:
            raise ApiError(400, "that's where it already is" if op == "move" else "that's its name already")
        if any(o["name"].lower() == new.lower() and o["id"] != f["id"] for o in folders.values()):
            raise ApiError(400, f"a folder called {new!r} already exists (merge them instead)")

        def run(job):
            r = organize.rename_folder(app.g, app.store, f["id"], new)
            return {**r, "name": new, "description": f"{f['name']} is now {new}"}

        label = f"{'Rename' if op == 'rename' else 'Move'} {f['name']}"
    elif op in ("merge", "merge_many"):
        into = need(b.get("into"))["id"]
        srcs = [need(b.get("id"))["id"]] if op == "merge" else ids_of()
        srcs = [x for x in srcs if x != into]
        if not srcs:
            raise ApiError(400, "a folder can't be merged into itself")
        total = sum(folders[x].get("total") or 0 for x in srcs) or None

        def run(job):
            return _merge_into(app, into, srcs)

        label = f"Merge {len(srcs)} folder{'' if len(srcs) == 1 else 's'} into {folders[into]['name']}"
    else:  # delete, delete_many
        lids = [need(b.get("id"))["id"]] if op == "delete" else ids_of()
        force = bool(b.get("force"))
        full = [folders[x]["name"] for x in lids if folders[x].get("total")]
        if full and not force:
            raise ApiError(
                400,
                f"{', '.join(full[:5])}{' and more' if len(full) > 5 else ''} still hold mail; the mail would be kept "
                "but lose the folder. Confirm to delete anyway.",
            )
        lids.sort(key=lambda x: -folders[x]["name"].count("/"))  # sub-folders first

        def run(job):
            gone, kept = [], 0
            for lid in lids:
                r = organize.delete_folder(app.g, app.store, lid, force=force)
                gone.append(r["deleted"])
                kept += r.get("messages_kept", 0)
            return {"deleted": gone, "messages_kept": kept, "description": f"Deleted {len(gone)} folder{'' if len(gone) == 1 else 's'}"}

        label = f"Delete {folders[lids[0]]['name']}" if len(lids) == 1 else f"Delete {len(lids)} folders"
    return app.start("folders", label, run, keys={"folders"}, total=total).as_dict()


# ---------- archive & trash ----------


def api_archive_summary(app: App, q, b):
    s = cleanup_module().archive_summary(app.store, app.acc.me)
    names = app.label_names()
    for f in s.get("by_folder") or []:
        f["name"] = names.get(f.get("label_id"), f.get("label_id"))
    for r in s.get("by_sender") or []:
        r.setdefault("gmail_url", insights.gmail_link(app.acc.me, f"from:{r['from_addr']} -in:inbox"))
    return s


def _cached(app: App, fn, *a, **kw):
    """Call an engine function, letting it use (and fill) the local cache when it takes one."""
    if "store" in inspect.signature(fn).parameters:
        kw["store"] = app.store
    return fn(*a, **kw)


def api_trash_summary(app: App, q, b):
    return cleanup_module().trash_summary(app.g, app.acc.me)


def api_trash_page(app: App, q, b):
    limit = max(1, min(_int(q, "limit", 50), 100))
    mod = cleanup_module()
    return _cached(app, mod.trash_page, app.g, app.acc.me, page_token=q.get("token") or None, limit=limit)


def api_trash_senders(app: App, q, b):
    mod = cleanup_module()
    if not hasattr(mod, "trash_senders"):
        return {"available": False, "senders": []}
    return {"available": True, "senders": _cached(app, mod.trash_senders, app.g, app.acc.me)}


def api_trash_restore(app: App, q, b):
    ids = b.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i) for i in ids):
        raise ApiError(400, "choose the emails to restore")
    mod = cleanup_module()
    n = len(ids)
    job = app.start(
        "restore",
        f"Restore {n} email{'' if n == 1 else 's'} from Trash",
        lambda j: mod.restore(app.g, app.store, ids),
        keys={"t:" + i for i in ids},
        total=n,
    )
    return job.as_dict()


# ---------- suggestions, plain-English commands, triage, automation (engines: suggest, nl, triage, automation) ----------


def engine(name: str):
    """One of the optional engines (gmail_cleaner.suggest, nl, triage, automation), or a clear 503 without it."""
    try:
        return importlib.import_module("gmail_cleaner." + name)
    except ImportError as e:
        raise ApiError(503, f"this version doesn't have {name} yet") from e


def _engine_errors(*mods) -> tuple:
    """The engine's own error classes (NLError, SuggestError, …) next to the usual ones, to answer them as a 400."""
    extra = tuple(v for m in mods for k, v in vars(m).items() if k.endswith("Error") and isinstance(v, type) and issubclass(v, Exception))
    return ENGINE_ERRORS + extra


DISMISSED = "dismissed_rule_suggestions"


def _dismissed(app: App) -> list[str]:
    try:
        v = json.loads(app.store.get_meta(DISMISSED) or "[]")
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _ai_backend(want: str | None = None) -> tuple[str | None, str]:
    """The AI backend to use (the one asked for, else the default) if it answers; else None, the offline fallback."""
    want = want if want in ("local", "cloud") else llm.default_backend()
    try:
        if llm.available(want):
            return want, {"local": "Local model", "cloud": "Cloud model"}[want]
    except Exception:  # an unreachable server is "not available", never an error
        pass
    return None, "Offline (no AI model answering)"


def api_rule_suggestions(app: App, q, b):
    """Suggested rules, learnt from the mailbox (and, with ai=1, from the AI model too); dismissed ones left out."""
    mod = engine("suggest")
    use_ai = q.get("ai") in ("1", "true")
    backend, used = _ai_backend(q.get("backend")) if use_ai else (None, "")
    rows = mod.rule_suggestions(app.store, app.acc.me, app.label_names(), use_ai=bool(backend), backend=backend, limit=min(_int(q, "limit", 20), 50))
    note = getattr(rows, "note", None) or (
        "No AI model is answering (see AI settings); these come from your mailbox activity." if use_ai and not backend else ""
    )
    model = getattr(rows, "model", None)
    gone = set(_dismissed(app))
    rows = [r for r in rows or [] if str(r.get("id")) not in gone]
    with app.lock:
        app.rule_sugg = {str(r["id"]): r for r in rows}
    label = (used + (f" ({model})" if model else "")) if use_ai else ""
    return {"suggestions": rows, "ai": use_ai, "backend": backend, "backend_label": label, "note": note, "dismissed": len(gone)}


def _find_rule_suggestion(app: App, sid: str) -> dict:
    found = getattr(app, "rule_sugg", {}).get(sid)
    if found:
        return found
    for r in engine("suggest").rule_suggestions(app.store, app.acc.me, app.label_names()) or []:
        if str(r.get("id")) == sid:
            return r
    raise ApiError(404, "that suggestion is gone (the mailbox changed); refresh the list")


def _add_rule_from(app: App, rule: dict) -> dict:
    days = rule.get("retention_days")
    return organize.add_rule(
        app.g,
        app.store,
        str(rule.get("match") or "sender"),
        str(rule.get("pattern") or ""),
        rule.get("folder") or None,
        skip_inbox=bool(rule.get("skip_inbox", True)),
        mark_read=bool(rule.get("mark_read")),
        retention_days=int(days) if days else None,
        retention_action=(rule.get("retention_action") or None) if days else None,
    )


def _rule_keys(app: App, rule: dict) -> set[str]:
    match, pattern = str(rule.get("match") or "sender"), str(rule.get("pattern") or "")
    if match == "domain":
        return sender_keys(actions.senders_in_domain(app.store, pattern)) | {"d:" + pattern.lower().lstrip("@")}
    return {"q:" + pattern} if match == "query" else sender_keys([pattern])


def api_rule_suggestion_apply(app: App, q, b):
    """One-click set-up of a suggested rule (its Gmail filter, and the mail already matching filed now), as a job."""
    sid = str(b.get("id", ""))
    s = _find_rule_suggestion(app, sid)
    mod = engine("suggest")
    rule = s.get("rule") or {}

    def run(job):
        r = mod.apply_rule_suggestion(app.g, app.store, s)
        with app.lock:
            getattr(app, "rule_sugg", {}).pop(sid, None)
        return r

    keys = {"rules"} if rule.get("match") == "folder" else _rule_keys(app, rule) | {"rules"}
    return app.start("rule", f"Set up: {s.get('title') or rule.get('pattern')}", run, keys=keys).as_dict()


def api_suggestion_apply(app: App, q, b):
    """Set up a rule suggestion given whole ({suggestion: {...rule}}: the folder panel's and sender chips'), as a job.
    suggest.apply_rule_suggestion checks it again against the mailbox first."""
    s = b.get("suggestion")
    if not isinstance(s, dict) or not isinstance(s.get("rule"), dict):
        raise ApiError(400, "that suggestion has no rule to set up")
    mod = engine("suggest")
    rule = s["rule"]
    keys = {"rules"} if rule.get("match") == "folder" else _rule_keys(app, rule)
    return app.start(
        "rule", f"Set up: {s.get('title') or rule.get('pattern')}", lambda j: mod.apply_rule_suggestion(app.g, app.store, s), keys=keys
    ).as_dict()


def api_rule_suggestion_dismiss(app: App, q, b):
    sid = str(b.get("id", "")).strip()
    if not sid:
        raise ApiError(400, "which suggestion?")
    ids = _dismissed(app)
    if b.get("undo"):
        ids = [x for x in ids if x != sid]
    elif sid not in ids:
        ids = (ids + [sid])[-500:]
    app.store.set_meta(DISMISSED, json.dumps(ids))
    return {"dismissed": ids}


def api_rule_create(app: App, q, b):
    """Create a rule given as {rule: {match, pattern, folder, ...}} (a suggestion's or a plain-English command's), as a job."""
    rule = b.get("rule")
    if not isinstance(rule, dict) or not str(rule.get("pattern") or "").strip():
        raise ApiError(400, "the rule needs something to match")
    label = f"Rule: {rule['pattern']} → {rule.get('folder') or 'no folder'}"
    return app.start("rule", label, lambda j: _add_rule_from(app, rule), keys=_rule_keys(app, rule)).as_dict()


def api_folder_panel(app: App, q, b):
    """Everything about one folder: numbers, sub-folders, top senders, ages, its rules and suggestions."""
    lid_ = q.get("id", "")
    labels = app.label_names()
    if lid_ not in labels:
        raise ApiError(404, "no such folder")
    d = engine("suggest").folder_panel(app.store, app.acc.me, lid_, labels)
    f = d.setdefault("folder", {"id": lid_, "name": labels[lid_]})
    f.setdefault("name", labels[lid_])
    f["gmail_url"] = folder_url(app.acc.me, f["name"])
    for s in d.get("top_senders") or []:
        addr = s.get("from_addr") or s.get("sender") or s.get("address")
        if addr:
            s.setdefault("from_addr", addr)
            s.setdefault("gmail_url", insights.gmail_link(app.acc.me, f"from:{addr} label:{f['name']}"))
    return d


def api_sender_suggestions(app: App, q, b):
    """One suggestion per sender for the rows on screen: {addr: suggestion or null}."""
    mod = engine("suggest")
    addrs = [a.strip().lower() for a in (q.get("addrs") or "").split(",") if a.strip()][:200]
    labels = app.label_names()
    out = {}
    for a in addrs:
        try:
            out[a] = mod.sender_suggestion(app.store, app.acc.me, a, labels)
        except _engine_errors(mod):
            out[a] = None
    return {"suggestions": out}


def api_largest_hints(app: App, q, b):
    mod = engine("suggest")
    rows = mod.largest_suggestions(app.store, app.acc.me, limit=min(_int(q, "limit", 100), 500)) or []
    return {"hints": {r["id"]: {"hint": r.get("hint"), "reason": r.get("reason", "")} for r in rows if r.get("id") and r.get("hint")}}


def _nl(app: App, b: dict, fn_name: str) -> dict:
    """nl.parse_command / parse_filter: the default AI model if one answers, else nl's own offline parser."""
    nl = engine("nl")
    text = str(b.get("text", "")).strip()
    if not text:
        raise ApiError(400, "type what you'd like to do")
    if len(text) > MAX_COMMAND:
        raise ApiError(413, f"that's too long: keep it under {MAX_COMMAND} characters")
    backend = b.get("backend") if b.get("backend") in ("local", "cloud", "offline") else None
    try:
        r = getattr(nl, fn_name)(text, app.label_names(), backend=backend, store=app.store, me=app.acc.me)
    except nl.NLError as e:
        raise ApiError(422, f"Sorry, I couldn't work that out: {e}") from e
    except llm.LLMError as e:
        raise ApiError(422, f"The AI model didn't manage that ({e}). Try again, or pick Offline in AI settings.") from e
    via = str(r.get("via") or "")
    label = "Offline: the built-in reader (no AI model answering)" if via == "offline" else f"AI model: {via}" if via else ""
    return {**r, "backend": via, "backend_label": label, "note": ""}


def api_nl_command(app: App, q, b):
    r = _nl(app, b, "parse_command")
    if r.get("target") and isinstance(r["target"], dict) and r["target"].get("filter") is not None and r["target"]["filter"].get("label"):
        r["target"]["filter"] = app.resolve_spec(r["target"]["filter"])  # folder names → ids, as the Filter page expects
    r["text"] = str(b.get("text", "")).strip()
    r["cmd_id"] = _keep_cmd(app, {k: v for k, v in r.items() if k not in ("backend_label", "note")})
    return r


def api_nl_filter(app: App, q, b):
    r = _nl(app, b, "parse_filter")
    if isinstance(r.get("spec"), dict) and r["spec"].get("label"):
        r["spec"] = app.resolve_spec(r["spec"])
    return r


def api_triage_queue(app: App, q, b):
    mod = engine("triage")
    rows = mod.queue(app.store, app.acc.me, app.label_names(), limit=min(_int(q, "limit", 40), 200)) or []
    for r in rows:
        r["gmail_url"] = insights.gmail_link(app.acc.me, f"from:{r['sender']} in:inbox")
    left = mod.remaining(app.store, app.acc.me) if hasattr(mod, "remaining") else len(rows)
    return {"queue": rows, "remaining": left}


TRIAGE_DECISIONS = ("keep", "archive", "unsubscribe", "move", "trash", "skip", "combo", "undo")


def api_triage_decide(app: App, q, b):
    """Record a decision for a sender; with run (unsubscribe only, the others go through plan → apply), act on it."""
    mod = engine("triage")
    sender, decision = str(b.get("sender", "")).strip().lower(), str(b.get("decision", ""))
    if not sender:
        raise ApiError(400, "which sender?")
    if decision not in TRIAGE_DECISIONS:
        raise ApiError(400, f"decide one of {', '.join(TRIAGE_DECISIONS[:-1])}")
    out = {"sender": sender, "decision": decision}
    if decision == "undo":  # forget the decision, so the sender comes back to the queue
        fn = getattr(mod, "undecide", None) or getattr(mod, "forget", None)
        if fn:
            out["result"] = fn(app.store, sender)
        else:
            mod.decisions(app.store)  # makes sure its table exists
            with app.store.db() as c:
                out["result"] = {"forgotten": c.execute("DELETE FROM triage_decisions WHERE sender=?", (sender,)).rowcount}
        return out
    if b.get("run") and decision == "unsubscribe":
        out["unsubscribe"] = app.quick(lambda: _unsub(app, sender), keys=sender_keys([sender]))
    out["result"] = mod.decide(app.store, sender, decision)
    return out


def api_triage_reset(app: App, q, b):
    return {"reset": True, "result": engine("triage").reset(app.store)}


def _call(fn, **kw):
    """Call fn with the keyword arguments it takes (the automation engine's signatures are its own)."""
    params = inspect.signature(fn).parameters
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return fn(**kw)
    return fn(**{k: v for k, v in kw.items() if k in params})


def api_automation(app: App, q, b):
    mod = engine("automation")
    st = dict(_call(mod.status, store=app.store) or {})
    m = re.search(r"(\d{1,2}:\d{2})", str(st.get("schedule") or ""))
    st.setdefault("time", m.group(1).zfill(5) if m else None)
    return {**st, "demo": app.acc.demo}


def api_automation_set(app: App, q, b):
    """Turn the daily tidy-up on (a systemd user timer: sync, then the retention rules) or off."""
    mod = engine("automation")
    when = str(b.get("time") or "07:00")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", when):
        raise ApiError(400, "time is HH:MM, e.g. 07:00")
    if b.get("enabled"):
        if app.acc.demo and not b.get("allow_demo"):
            raise ApiError(400, "the demo mailbox can't be tidied on a schedule: run gmail-cleaner on your own account")
        _call(mod.enable, schedule="daily", time=when, account=app.acc.me)
    else:
        _call(mod.disable)
    return api_automation(app, q, b)


def api_automation_run(app: App, q, b):
    mod = engine("automation")
    return app.start(
        "tidy", "Tidy now: sync and retention", lambda j: _call(mod.run, acct=app.acc, progress=j.say), keys={"sync", "retention"}, count_ids=False
    ).as_dict()


def _today_start() -> float:
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def api_undo_today(app: App, q, b):
    """Undo every undoable step taken today, newest first, as one job. GET-style dry run with {dry_run: true}."""
    since = _today_start()
    todo = [a for a in app.store.actions(1000) if a["at"] >= since and a["undoable"]]
    if b.get("dry_run"):
        return {"count": len(todo), "emails": sum(a["count"] for a in todo), "actions": [{"id": a["id"], "detail": a["detail"]} for a in todo]}
    if not todo:
        raise ApiError(400, "nothing from today can be undone")
    total = sum(a["count"] for a in todo) or None

    def run(job):
        done, failed = [], []
        for a in todo:  # newest first: store.actions is newest first
            try:
                actions.undo(app.g, app.store, a["id"])
                done.append(a["id"])
            except ENGINE_ERRORS + (GmailError,) as e:
                failed.append({"id": a["id"], "detail": a["detail"], "error": str(e)})
        return {"undone": len(done), "failed": failed, "description": f"Undid {len(done)} step{'' if len(done) == 1 else 's'} from today"}

    keys = {f"undo:{a['id']}" for a in todo}
    return app.start("undo", f"Undo all from today ({len(todo)} step{'' if len(todo) == 1 else 's'})", run, keys=keys, total=total).as_dict()


# ---------- details: a quick win's or a sender's whole story (insights.win_detail / sender_detail) ----------


def _insight(name: str):
    fn = getattr(insights, name, None)
    if not fn:
        raise ApiError(503, f"this version doesn't have {name} yet")
    return fn


def _full_rows(app: App, msgs: list[dict]) -> list[dict]:
    """Sample emails with their thread and labels filled in from the cache (for Open in Gmail and the badges)."""
    need = [m["id"] for m in msgs if m.get("id") and ("thread_id" not in m or "labels" not in m)]
    if need:
        with app.store.db() as c:
            got = {r["id"]: r for r in c.execute(f"SELECT id, thread_id, labels FROM messages WHERE id IN ({','.join('?' * len(need))})", need)}
        for m in msgs:
            r = got.get(m.get("id"))
            if r:
                m.setdefault("thread_id", r["thread_id"])
                m.setdefault("labels", r["labels"])
    return _with_links(app, msgs)


def _decorate_sender(app: App, s: dict) -> dict:
    """Links for one sender of a detail: Open in Gmail, and only safe unsubscribe links (https, mailto)."""
    addr = s.get("from_addr") or s.get("sender") or s.get("address")
    if addr:
        s["from_addr"] = addr
        s["gmail_url"] = insights.gmail_link(app.acc.me, f"from:{addr}")  # always ours: never a link from the data
    u = s.get("unsubscribe")
    if isinstance(u, dict):
        url, mailto = analyze.safe_unsubscribe(u.get("url"), u.get("mailto"))
        s["unsubscribe"] = {**u, "url": url, "mailto": mailto} if (url or mailto or u.get("one_click")) else None
    if isinstance(s.get("samples"), list) and all(isinstance(m, dict) for m in s["samples"]):
        _full_rows(app, s["samples"])
    return s


def api_win_detail(app: App, q, b):
    """Everything behind one quick win: totals, every sender (with unsubscribe links), newest emails, what's left alone."""
    wid = q.get("id", "").strip()
    if not wid:
        raise ApiError(400, "which quick win?")
    try:
        d = _insight("win_detail")(app.store, app.acc.me, wid, app.label_names())
    except (KeyError, LookupError, getattr(insights, "InsightError", LookupError)) as e:
        raise ApiError(404, "that quick win is gone (the mailbox changed); refresh the list") from e
    if not d:
        raise ApiError(404, "that quick win is gone (the mailbox changed); refresh the list")
    for s in d.get("senders") or []:
        _decorate_sender(app, s)
    if isinstance(d.get("samples"), list):
        _full_rows(app, d["samples"])
    return d


def api_sender_detail(app: App, q, b):
    addr = q.get("addr", "").strip().lower()
    if not addr:
        raise ApiError(400, "which sender?")
    try:
        d = _insight("sender_detail")(app.store, app.acc.me, addr, app.label_names())
    except getattr(insights, "InsightError", LookupError) as e:
        raise ApiError(404, str(e)) from e
    if not d:
        raise ApiError(404, f"no mail from {addr} in the cache")
    _decorate_sender(app, d)
    d["protected"] = addr in app.store.protected()
    return d


# ---------- triage: a new folder for a sender ----------


def api_triage_new_folder(app: App, q, b):
    """Create a folder, move the sender's inbox mail into it (and file future mail there too, with rule), as a job."""
    mod = engine("triage")
    fn = getattr(mod, "move_to_new_folder", None)
    if not fn:
        raise ApiError(503, "this version can't make a folder from Triage yet")
    sender, name = str(b.get("sender", "")).strip().lower(), str(b.get("name", "")).strip().strip("/")
    if not sender:
        raise ApiError(400, "which sender?")
    if not name:
        raise ApiError(400, "give the new folder a name")
    also_rule = bool(b.get("rule", True))
    inc = parse_include(b)

    def run(job):
        if inc:
            return fn(app.g, app.store, sender, name, also_rule=also_rule, include=inc)  # records the decision "move" itself
        return fn(app.g, app.store, sender, name, also_rule=also_rule)

    keys = sender_keys([sender]) | ({"rules"} if also_rule else set())
    return app.start("move", f"Triage: {sender} → new folder {name}", run, keys=keys).as_dict()


# ---------- triage: several actions at once for one sender (e.g. unsubscribe + trash) ----------


def _combo_args(b: dict) -> tuple[str, list, set[str], str]:
    sender = str(b.get("sender", "")).strip().lower()
    if not sender:
        raise ApiError(400, "which sender?")
    steps = b.get("actions")
    if not isinstance(steps, list) or not steps:
        raise ApiError(400, "choose at least one action")
    scope = str(b.get("scope") or "inbox")
    return sender, steps, parse_include(b), scope


def _triage_fn(name: str):
    fn = getattr(engine("triage"), name, None)
    if not fn:
        raise ApiError(503, "this version can't combine actions in Triage yet")
    return fn


def api_triage_preview(app: App, q, b):
    """What a combination would do for a sender, step by step (nothing changes)."""
    sender, steps, inc, scope = _combo_args(b)
    try:
        return _triage_fn("preview_combo")(app.g, app.store, sender, steps, include=inc, scope=scope)
    except (ValueError, actions.ActionError) as e:  # TriageError, ActionError
        raise ApiError(400, str(e)) from e


def api_triage_combo(app: App, q, b):
    """Do a combination for a sender as one job: unsubscribe first, then label/move/read/star, then archive/trash."""
    sender, steps, inc, scope = _combo_args(b)
    mod = engine("triage")
    run_combo = _triage_fn("run_combo")
    try:
        mod.normalize_combo(steps)
    except ValueError as e:
        raise ApiError(400, str(e)) from e

    def run(job):
        return run_combo(
            app.g, app.store, sender, steps, include=inc, scope=scope, unsubscribe=lambda s: _unsub(app, s), progress=lambda d, t, _k: job.step(d, t)
        )

    names = ", ".join(str(s.get("kind") if isinstance(s, dict) else s) for s in steps)
    return app.start("triage", f"Triage: {sender} ({names})", run, keys=sender_keys([sender]), count_ids=False).as_dict()


def api_triage_combo_undo(app: App, q, b):
    """Undo every step of a combination (newest first); the sender comes back to the queue."""
    ids = b.get("action_ids")
    if not isinstance(ids, list) or not all(str(i).isdigit() for i in ids) or len(ids) > 20:
        raise ApiError(400, "action_ids must be a short list of action numbers")
    sender = str(b.get("sender", "")).strip().lower() or None
    undo_combo = _triage_fn("undo_combo")
    keys = {f"undo:{i}" for i in ids} | (sender_keys([sender]) if sender else set())
    label = f"Undo triage of {sender or 'a sender'}"
    return app.start("undo", label, lambda j: undo_combo(app.g, app.store, ids, sender=sender), keys=keys).as_dict()


# ---------- plain-English commands that do things: preview every step, then run them all ----------

FOLDER_KINDS = {"create_folder", "rename_folder", "delete_folder", "merge_folders"}
BIG_STEP = 500


def _keep_cmd(app: App, r: dict) -> str:
    now = time.time()
    with app.lock:
        for k in [k for k, (t, _) in app.cmds.items() if now - t > PLAN_TTL]:
            app.cmds.pop(k, None)
        cid = secrets.token_hex(8)
        app.cmds[cid] = (now, r)
    return cid


def _get_cmd(app: App, b: dict) -> dict:
    """The command as this server parsed it (by cmd_id): a page can't hand in a command of its own making."""
    item = app.cmds.get(str(b.get("cmd_id") or ""))
    if not item or time.time() - item[0] > PLAN_TTL:
        raise ApiError(410, "that command has expired; type it again")
    return item[1]


def _steps(cmd: dict) -> list[dict]:
    return [s for s in cmd.get("steps") or [] if isinstance(s, dict)] if cmd.get("kind") == "plan" else [cmd]


def _cmd_keys(app: App, cmd: dict) -> set[str]:
    """What a command touches, so it doesn't run over a job working on the same senders or folders."""
    keys: set[str] = set()
    for s in _steps(cmd):
        t = s.get("target") if isinstance(s.get("target"), dict) else {}
        keys |= sender_keys(t.get("senders") or s.get("senders") or [])
        if t.get("domain"):
            keys |= sender_keys(actions.senders_in_domain(app.store, str(t["domain"]))) | {"d:" + str(t["domain"]).lower()}
        if t.get("query"):
            keys.add("q:" + str(t["query"]))
        if s.get("kind") in FOLDER_KINDS:
            keys.add("folders")
        if s.get("rule") or s.get("kind") in ("rule", "retention"):
            keys.add("rules")
    return keys or {"nl"}


def _unsub_links(app: App, senders: list[str]) -> list[dict]:
    """Each sender's unsubscribe link (only https or mailto): shown for the user to click, never sent on their behalf."""
    out = []
    with app.store.db() as c:
        for s in senders[:50]:
            r = c.execute(
                "SELECT unsub_url, unsub_mailto, one_click FROM messages WHERE from_addr=? AND (unsub_url IS NOT NULL OR "
                "unsub_mailto IS NOT NULL) ORDER BY date DESC LIMIT 1",
                (str(s).lower(),),
            ).fetchone()
            url, mailto = analyze.safe_unsubscribe(r["unsub_url"], r["unsub_mailto"]) if r else (None, None)
            out.append({"sender": s, "url": url, "mailto": mailto, "one_click": bool(r and r["one_click"])})
    return out


def api_nl_preview(app: App, q, b):
    """Every step of a parsed command with its numbers (emails, size, a few subjects, what's left alone); nothing changes.
    nl.preview re-checks the command against the mailbox; only the command this server parsed (by id) is previewed."""
    nl = engine("nl")
    fn = getattr(nl, "preview", None)
    if not fn:
        raise ApiError(503, "this version can only preview single actions")
    cmd = _get_cmd(app, b)
    try:
        out = fn(app.g, app.store, app.acc.me, {k: v for k, v in cmd.items() if not k.startswith("_")}, app.label_names()) or []
    except nl.NLError as e:
        raise ApiError(422, str(e)) from e
    pv = out if isinstance(out, dict) else {"steps": out}
    steps = [st for st in pv.get("steps") or [] if isinstance(st, dict)]
    raw = _steps(cmd)
    for i, st in enumerate(steps):
        if isinstance(st.get("samples"), list) and all(isinstance(m, dict) for m in st["samples"]):
            _full_rows(app, st["samples"])
        if st.get("kind") == "unsubscribe":
            links = st.get("links") or st.get("unsubscribe")
            if not isinstance(links, list):
                src = raw[i] if i < len(raw) else {}
                t = src.get("target") if isinstance(src.get("target"), dict) else {}
                who = st.get("senders") or t.get("senders") or []
                if t.get("domain") and not who:
                    who = actions.senders_in_domain(app.store, str(t["domain"]))
                links = _unsub_links(app, [str(w) for w in who])
            st["links"] = [_safe_link(x) for x in links if isinstance(x, dict)]
        st["danger"] = st.get("kind") in ("delete_folder", "trash") or int(st.get("count") or 0) >= BIG_STEP
    total = pv.get("total")
    total = int(total.get("count") or 0) if isinstance(total, dict) else int(total or sum(int(st.get("count") or 0) for st in steps))
    over_cap = bool(pv.get("over_cap"))
    with app.lock:
        cid = str(b.get("cmd_id"))
        if cid in app.cmds:
            t, c = app.cmds[cid]
            app.cmds[cid] = (t, {**c, "_previewed": total, "_over_cap": over_cap})
    return {"steps": steps, "total": total, "danger": over_cap or any(st["danger"] for st in steps), "over_cap": over_cap, "cap": pv.get("cap")}


def _safe_link(x: dict) -> dict:
    url, mailto = analyze.safe_unsubscribe(x.get("url"), x.get("mailto"))
    return {"sender": str(x.get("sender") or ""), "url": url, "mailto": mailto, "one_click": bool(x.get("one_click"))}


def api_nl_execute(app: App, q, b):
    """Run a previewed command, every step, as one job; the result lists each step and the ids to undo it.
    A command over the engine's cap runs only with big: true (the page's "Yes, do it" after a red confirm)."""
    nl = engine("nl")
    fn = getattr(nl, "execute", None)
    if not fn:
        raise ApiError(503, "this version can't run commands yet")
    cmd = _get_cmd(app, b)
    if "_previewed" not in cmd:
        raise ApiError(400, "preview the command first")
    if cmd.get("_over_cap") and not b.get("big"):
        raise ApiError(400, "that's a big change: confirm it in the preview first")
    total = cmd.get("_previewed") or None
    cmd = {k: v for k, v in cmd.items() if not k.startswith("_")}
    labels = app.label_names()
    text = str(cmd.get("text") or cmd.get("explanation") or "command")[:80]
    cid = str(b.get("cmd_id"))
    with app.lock:  # single use: a double click can't run it twice
        if cid not in app.cmds:
            raise ApiError(410, "that command has expired; type it again")
        app.cmds.pop(cid, None)
    kw = {"confirm": True}
    if b.get("big") and "confirm_big" in inspect.signature(fn).parameters:
        kw["confirm_big"] = True

    def run(job):
        r = fn(app.g, app.store, app.acc.me, cmd, labels, **kw) or {}
        for x in r.get("results") or []:
            if isinstance(x.get("unsubscribe"), list):
                x["unsubscribe"] = [_safe_link(u) for u in x["unsubscribe"] if isinstance(u, dict)]
        return r

    return app.start("nl", f"Do: {text}", run, keys=_cmd_keys(app, cmd), total=total).as_dict()


ROUTES = {
    ("GET", "suggestions/rules"): api_rule_suggestions,
    ("POST", "suggestions/rules/apply"): api_rule_suggestion_apply,
    ("POST", "suggestions/rules/dismiss"): api_rule_suggestion_dismiss,
    ("POST", "suggestions/apply"): api_suggestion_apply,
    ("GET", "suggestions/senders"): api_sender_suggestions,
    ("GET", "suggestions/largest"): api_largest_hints,
    ("POST", "rules/create"): api_rule_create,
    ("GET", "folders/panel"): api_folder_panel,
    ("POST", "nl/command"): api_nl_command,
    ("POST", "nl/filter"): api_nl_filter,
    ("POST", "nl/preview"): api_nl_preview,
    ("POST", "nl/execute"): api_nl_execute,
    ("GET", "wins/detail"): api_win_detail,
    ("GET", "senders/detail"): api_sender_detail,
    ("POST", "triage/new_folder"): api_triage_new_folder,
    ("POST", "triage/preview"): api_triage_preview,
    ("POST", "triage/combo"): api_triage_combo,
    ("POST", "triage/combo_undo"): api_triage_combo_undo,
    ("GET", "triage/queue"): api_triage_queue,
    ("POST", "triage/decide"): api_triage_decide,
    ("POST", "triage/reset"): api_triage_reset,
    ("GET", "automation"): api_automation,
    ("POST", "automation"): api_automation_set,
    ("POST", "automation/run"): api_automation_run,
    ("POST", "history/undo_today"): api_undo_today,
    ("GET", "folders/manage"): api_folders_manage,
    ("POST", "folders/run"): api_folders_run,
    ("GET", "archive/summary"): api_archive_summary,
    ("GET", "trash/summary"): api_trash_summary,
    ("GET", "trash/page"): api_trash_page,
    ("GET", "trash/senders"): api_trash_senders,
    ("POST", "trash/restore"): api_trash_restore,
    ("GET", "status"): api_status,
    ("POST", "sync"): api_sync,
    ("GET", "job"): api_job,
    ("GET", "jobs"): api_jobs,
    ("GET", "skipped"): api_skipped,
    ("POST", "filter/run"): api_filter_run,
    ("POST", "filter/export"): api_filter_export,
    ("POST", "filter/rule"): api_filter_rule,
    ("GET", "views"): api_views,
    ("POST", "views/save"): api_view_save,
    ("POST", "views/delete"): api_view_delete,
    ("GET", "ai/settings"): api_ai_settings,
    ("POST", "ai/settings"): api_ai_settings_save,
    ("POST", "ai/key"): api_ai_key,
    ("POST", "ai/test"): api_ai_test,
    ("GET", "ai/models"): api_ai_models,
    ("GET", "accounts"): api_accounts,
    ("POST", "accounts/switch"): api_account_switch,
    ("POST", "accounts/add"): api_account_add,
    ("POST", "accounts/remove"): api_account_remove,
    ("GET", "senders"): api_senders,
    ("GET", "sender"): api_sender,
    ("GET", "largest"): api_largest,
    ("GET", "wins"): api_wins,
    ("GET", "storage"): api_storage,
    ("GET", "domains"): api_domains,
    ("GET", "export.csv"): api_export,
    ("POST", "plan"): api_plan,
    ("POST", "apply"): api_apply,
    ("POST", "undo"): api_undo,
    ("GET", "history"): api_history,
    ("POST", "unsubscribe"): api_unsubscribe,
    ("POST", "unsubscribe_many"): api_unsubscribe_many,
    ("POST", "filter"): api_filter,
    ("POST", "protect"): api_protect,
    ("GET", "folders"): api_folders,
    ("POST", "folders/create"): api_folder_create,
    ("POST", "folders/rename"): api_folder_rename,
    ("POST", "folders/merge"): api_folder_merge,
    ("POST", "folders/merge_many"): api_folders_merge_many,
    ("GET", "merges"): api_merges,
    ("POST", "folders/delete"): api_folder_delete,
    ("GET", "structure"): api_structure,
    ("POST", "structure/apply"): api_structure_apply,
    ("GET", "rules"): api_rules,
    ("POST", "rules/add"): api_rule_add,
    ("POST", "rules/delete"): api_rule_delete,
    ("POST", "retention"): api_retention,
    ("POST", "ai/classify"): api_classify,
}


def make_server(account: Account | None, port: int = 0, host: str = "127.0.0.1", hosted=None) -> tuple[ThreadingHTTPServer, str]:
    """The local app (one account, bound to 127.0.0.1), or with `hosted` the hosted app: an App per session."""
    if hosted is None:
        if host != "127.0.0.1":
            raise ValueError("only hosted mode listens beyond 127.0.0.1")
        handler = type("BoundHandler", (Handler,), {"app": App(account)})
    else:
        handler = type("HostedHandler", (Handler,), {"app": None, "hosted": hosted})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.app = handler.app
    return srv, f"http://{host}:{srv.server_address[1]}/"


def serve(account: Account, port: int = 8770, open_browser: bool = True) -> None:
    srv, url = make_server(account, port)
    print(f"gmail-cleaner is running at {url}  ({'demo mailbox' if account.demo else account.me})\nCtrl+C to stop", flush=True)
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        srv.server_close()
