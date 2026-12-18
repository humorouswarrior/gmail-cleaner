"""The local web app: a small stdlib server on 127.0.0.1 and a single page (static/).

Security, as in doc-chat's web UI:
  * listens on 127.0.0.1 only;
  * every API call needs the random token generated at start and embedded in the page (X-GC-Token header),
    so other websites open in the same browser can't drive it;
  * the Host header must be a local name (stops DNS rebinding);
  * strict Content-Security-Policy: the page loads nothing from anywhere else and runs no inline script.

Long operations (sync, applying a plan, AI classification, retention) run as background jobs that the page
polls. Only one job that changes mail runs at a time.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import traceback
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import __version__, actions, analyze, insights, llm, organize, sync
from .core import Account
from .gmail import GmailError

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


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code, self.msg = code, msg


ENGINE_ERRORS = (actions.ActionError, organize.OrganizeError, llm.LLMError)


class Raw:
    """A non-JSON response (a file download)."""

    def __init__(self, data: bytes, content_type: str, filename: str | None = None):
        self.data, self.content_type, self.filename = data, content_type, filename


# ---------- jobs ----------


class Job:
    def __init__(self, kind: str, label: str):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.label = kind, label
        self.status, self.progress, self.result, self.error = "running", [], None, None
        self.started, self.finished = time.time(), None

    def say(self, msg: str) -> None:
        self.progress.append(msg)
        del self.progress[:-20]

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "status": self.status,
            "progress": self.progress[-1] if self.progress else "",
            "result": self.result,
            "error": self.error,
            "seconds": round((self.finished or time.time()) - self.started, 1),
        }


class App:
    def __init__(self, account: Account):
        self.acc = account
        self.token = secrets.token_hex(16)
        self.jobs: dict[str, Job] = {}
        self.plans: dict[str, tuple[float, actions.Plan]] = {}
        self.write = threading.Lock()  # one change to the mailbox at a time
        self.current: Job | None = None

    @property
    def g(self):
        return self.acc.gmail

    @property
    def store(self):
        return self.acc.store

    def start(self, kind: str, label: str, fn) -> Job:
        """Run fn(job) in the background, holding the write lock."""
        if not self.write.acquire(blocking=False):
            raise ApiError(409, f"busy: {self.current.label if self.current else 'another change'} is still running")
        job = Job(kind, label)
        self.jobs[job.id] = job
        self.current = job

        def run():
            try:
                job.result = fn(job)
                job.status = "done"
            except ENGINE_ERRORS as e:
                job.status, job.error = "error", str(e)
            except GmailError as e:
                job.status, job.error = "error", str(e)
            except Exception as e:  # never leave a job "running" forever
                traceback.print_exc()
                job.status, job.error = "error", f"{type(e).__name__}: {e}"
            finally:
                job.finished = time.time()
                self.current = None
                self.write.release()
                for jid in [j for j, x in self.jobs.items() if x.finished and time.time() - x.finished > 3600]:
                    self.jobs.pop(jid, None)

        threading.Thread(target=run, daemon=True).start()
        return job

    def quick(self, fn):
        """A small change (create a folder, protect a sender): refused while a job is changing mail."""
        if not self.write.acquire(blocking=False):
            raise ApiError(409, "busy: wait for the running change to finish")
        try:
            return fn()
        finally:
            self.write.release()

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
        common = {"include_important": bool(b.get("include_important")), "force": bool(b.get("force")), "label": label, "source": source}
        target = b.get("target") or {}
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
    app: App  # set by make_server
    server_version = f"gmail-cleaner/{__version__}"

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        super().end_headers()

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
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ApiError(413, "request too large")
        try:
            b = json.loads(self.rfile.read(n) or b"{}")
        except ValueError as e:
            raise ApiError(400, "invalid JSON") from e
        if not isinstance(b, dict):
            raise ApiError(400, "expected a JSON object")
        return b

    def _static(self, path: str):
        name = "index.html" if path in ("/", "/index.html") else path.removeprefix("/static/")
        if "/" in name or name.startswith(".") or not os.path.isfile(os.path.join(STATIC, name)):
            return self._json({"error": "not found"}, 404)
        with open(os.path.join(STATIC, name), "rb") as f:
            data = f.read()
        if name == "index.html":
            data = data.replace(b"__GC_TOKEN__", self.app.token.encode())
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
        try:
            if not self._host_ok():
                raise ApiError(403, "forbidden host")
            if not u.path.startswith("/api/"):
                if method == "GET":
                    return self._static(u.path)
                raise ApiError(404, "not found")
            token = self.headers.get("X-GC-Token") or ""
            if not secrets.compare_digest(token, self.app.token):
                raise ApiError(403, "missing or wrong token (reload the page)")
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            body = self._body() if method == "POST" else {}
            fn = ROUTES.get((method, u.path[5:]))
            if not fn:
                raise ApiError(404, "not found")
            out = fn(self.app, q, body)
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
        "job": app.current.as_dict() if app.current else None,
        "ai": {"local": llm.available("local"), "cloud": llm.available("cloud")},
    }


def api_sync(app: App, q, b):
    full = bool(b.get("full"))
    job = app.start("sync", "full sync" if full else "sync", lambda j: sync.sync(app.g, app.store, full=full, progress=j.say))
    return job.as_dict()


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


def api_wins(app: App, q, b):
    return {"wins": insights.quick_wins(app.store, app.acc.me)}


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


def api_sender(app: App, q, b):
    addr = q.get("addr", "").lower()
    return {"address": addr, "messages": app.store.messages_of(addr, limit=_int(q, "limit", 15)), "protected": addr in app.store.protected()}


def api_largest(app: App, q, b):
    return {"messages": analyze.largest(app.store, app.acc.me, min(_int(q, "limit", 50), 500))}


def api_plan(app: App, q, b):
    p = app.make_plan(b)
    return {"plan_id": app.keep_plan(p), **p.as_dict()}


def api_apply(app: App, q, b):
    p = app.take_plan(str(b.get("plan_id", "")))
    job = app.start("apply", p.describe(), lambda j: actions.apply(app.g, app.store, p))
    return job.as_dict()


def api_undo(app: App, q, b):
    aid = int(b.get("action_id") or 0)
    job = app.start("undo", f"undo #{aid}", lambda j: actions.undo(app.g, app.store, aid))
    return job.as_dict()


def api_history(app: App, q, b):
    return {"actions": app.store.actions(min(_int(q, "limit", 100), 500))}


def api_unsubscribe(app: App, q, b):
    return app.quick(lambda: actions.unsubscribe(app.store, str(b.get("sender", ""))))


def api_filter(app: App, q, b):
    sender = str(b.get("sender", "")).strip()
    if not sender:
        raise ApiError(400, "give a sender")
    return app.quick(lambda: actions.make_filter(app.g, app.store, sender, label=(b.get("label") or None), mark_read=bool(b.get("mark_read"))))


def api_protect(app: App, q, b):
    sender = str(b.get("sender", "")).strip()
    if not sender:
        raise ApiError(400, "give a sender")
    app.store.protect(sender, bool(b.get("on", True)))
    return {"sender": sender.lower(), "protected": bool(b.get("on", True))}


def api_folders(app: App, q, b):
    return {"folders": organize.folders(app.g, app.store)}


def api_folder_create(app: App, q, b):
    return app.quick(lambda: {"id": organize.create_folder(app.g, str(b.get("name", "")))})


def api_folder_rename(app: App, q, b):
    return app.quick(lambda: organize.rename_folder(app.g, app.store, str(b.get("id", "")), str(b.get("name", ""))))


def api_folder_merge(app: App, q, b):
    src, dst = str(b.get("src", "")), str(b.get("dst", ""))
    job = app.start("merge", "merge folders", lambda j: organize.merge_folders(app.g, app.store, src, dst))
    return job.as_dict()


def api_folder_delete(app: App, q, b):
    return app.quick(lambda: organize.delete_folder(app.g, app.store, str(b.get("id", "")), force=bool(b.get("force"))))


def api_structure(app: App, q, b):
    return {"folders": organize.suggest_structure(app.store, app.acc.me, min_count=_int(q, "min_count", 3))}


def api_structure_apply(app: App, q, b):
    mapping = b.get("mapping") or {}
    if not isinstance(mapping, dict) or not all(isinstance(v, list) for v in mapping.values()):
        raise ApiError(400, "mapping is {folder: [sender, ...]}")
    mapping = {organize.valid_folder(k): [str(s) for s in v] for k, v in mapping.items() if v}
    if not mapping:
        raise ApiError(400, "nothing to apply: every folder is empty")
    skip, filters = bool(b.get("skip_inbox", True)), bool(b.get("create_filters", True))
    job = app.start(
        "structure",
        f"organise into {len(mapping)} folders",
        lambda j: organize.apply_structure(app.g, app.store, mapping, skip_inbox=skip, create_filters=filters),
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
    job = app.start("rule", f"rule for {pattern}", lambda j: organize.add_rule(app.g, app.store, match, pattern, folder, **kwargs))
    return job.as_dict()


def api_rule_delete(app: App, q, b):
    return app.quick(lambda: organize.delete_rule(app.g, app.store, int(b.get("id") or 0)))


def api_retention(app: App, q, b):
    if b.get("dry_run", True):
        return {"results": organize.run_retention(app.g, app.store, dry_run=True)}
    job = app.start("retention", "retention", lambda j: organize.run_retention(app.g, app.store))
    return job.as_dict()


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
    job = app.start("classify", f"AI ({backend}) on {len(rows)} senders", lambda j: llm.classify(app.store, rows, backend, progress=j.say))
    return job.as_dict()


ROUTES = {
    ("GET", "status"): api_status,
    ("POST", "sync"): api_sync,
    ("GET", "job"): api_job,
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
    ("POST", "filter"): api_filter,
    ("POST", "protect"): api_protect,
    ("GET", "folders"): api_folders,
    ("POST", "folders/create"): api_folder_create,
    ("POST", "folders/rename"): api_folder_rename,
    ("POST", "folders/merge"): api_folder_merge,
    ("POST", "folders/delete"): api_folder_delete,
    ("GET", "structure"): api_structure,
    ("POST", "structure/apply"): api_structure_apply,
    ("GET", "rules"): api_rules,
    ("POST", "rules/add"): api_rule_add,
    ("POST", "rules/delete"): api_rule_delete,
    ("POST", "retention"): api_retention,
    ("POST", "ai/classify"): api_classify,
}


def make_server(account: Account, port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    handler = type("BoundHandler", (Handler,), {"app": App(account)})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    srv.app = handler.app
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/"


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
