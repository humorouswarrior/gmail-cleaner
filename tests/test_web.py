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
            if j["status"] not in ("running", "queued"):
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


def test_guardrails_show_in_the_preview(app, monkeypatch):
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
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


def test_structure_auto_file_per_folder(app):
    """Auto-filed folders get a rule (and Gmail filter) per sender; the others only have their mail moved."""
    c, acc, _ = app
    before = {x["pattern"] for x in c.ok("/api/rules")["rules"]}
    r = c.job(
        "/api/structure/apply",
        {
            "mapping": {"Auto": ["news@techweekly.io"], "Once": ["offers@travelnow.com"]},
            "skip_inbox": False,
            "create_filters": True,
            "auto_folders": ["Auto"],
        },
    )
    assert r["folders"] == 2 and r["senders"] == 2 and r["rules"] == 1
    new = {x["pattern"]: x for x in c.ok("/api/rules")["rules"] if x["pattern"] not in before}
    assert set(new) == {"news@techweekly.io"} and new["news@techweekly.io"]["folder"] == "Auto"
    c.ok("/api/rules/delete", {"id": new["news@techweekly.io"]["id"]})


def test_tidy_folders_merges(app, monkeypatch):
    c, acc, _ = app
    for name in ("Tidy/A", "Tidy/B", "Tidy/C"):
        c.ok("/api/folders/create", {"name": name})
    ids = {f["name"]: f["id"] for f in c.ok("/api/folders")["folders"]}
    sugg = [
        {
            "into": {"id": ids["Tidy/A"], "name": "Tidy/A"},
            "merge": [{"id": ids["Tidy/B"], "name": "Tidy/B", "count": 0}, {"id": ids["Tidy/C"], "name": "Tidy/C", "count": 0}],
            "reason": "similar names",
            "kind": "similar-names",
            "score": 0.9,
        }
    ]
    monkeypatch.setattr(web.organize, "suggest_merges", lambda store, me, labels=None: sugg, raising=False)
    calls = []

    def merge_many(g, store, into, from_ids):
        calls.append((into, list(from_ids)))
        for f in from_ids:
            web.organize.merge_folders(g, store, f, into)
        return {"moved": 0, "deleted": list(from_ids), "description": "merged"}

    monkeypatch.setattr(web.organize, "merge_many", merge_many, raising=False)
    m = c.ok("/api/merges")
    assert m["suggestions"] == sugg and m["folders"] >= 3
    wins = {w["id"]: w for w in c.ok("/api/wins")["wins"]}
    assert wins["tidy-folders"]["title"] == "Tidy 3 folders into 1"
    assert c.call("/api/folders/merge_many", {"groups": []})[0] == 400
    r = c.job("/api/folders/merge_many", {"groups": [{"into": ids["Tidy/A"], "from": [ids["Tidy/B"], ids["Tidy/C"]]}]})
    assert r["deleted"] == [ids["Tidy/B"], ids["Tidy/C"]] and calls == [(ids["Tidy/A"], [ids["Tidy/B"], ids["Tidy/C"]])]
    left = {f["name"] for f in c.ok("/api/folders")["folders"]}
    assert "Tidy/A" in left and not {"Tidy/B", "Tidy/C"} & left
    c.ok("/api/folders/delete", {"id": ids["Tidy/A"], "force": True})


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
        if j["status"] not in ("running", "queued"):
            break
        time.sleep(0.1)
        j = c.ok("/api/job?id=" + j["id"])
    assert j["status"] == "error" and "local model" in j["error"]


def _wait(c, jid, timeout=60):
    for _ in range(timeout * 10):
        j = c.ok("/api/job?id=" + jid)
        if j["status"] not in ("running", "queued"):
            return j
        time.sleep(0.1)
    raise AssertionError("job didn't finish")


def _slow_gmail(srv, delay=0.3):
    """Make every Gmail call take a while, so jobs overlap."""
    g = srv.app.g
    orig = g._call

    def slow(*a, **kw):
        time.sleep(delay)
        return orig(*a, **kw)

    g._call = slow
    return lambda: setattr(g, "_call", orig)


def test_jobs_run_in_parallel_with_progress(app):
    c, _, srv = app
    restore = _slow_gmail(srv)
    try:
        p1 = c.ok("/api/plan", {"kind": "label", "label": "Parallel A", "target": {"senders": ["deals@megastore.com"]}})
        p2 = c.ok("/api/plan", {"kind": "label", "label": "Parallel B", "target": {"senders": ["notifications@github.com"]}})
        assert p1["count"] > 0 and p2["count"] > 0
        j1 = c.ok("/api/apply", {"plan_id": p1["plan_id"]})
        j2 = c.ok("/api/apply", {"plan_id": p2["plan_id"]})
        time.sleep(0.15)
        running = {j["id"]: j for j in c.ok("/api/jobs")["jobs"]}
        assert {j1["id"], j2["id"]} <= set(running)
        assert all(running[x]["status"] in ("running", "queued") for x in (j1["id"], j2["id"]))
        assert sum(running[x]["status"] == "running" for x in (j1["id"], j2["id"])) == 2  # really at the same time
        for f in ("id", "kind", "label", "done", "total", "percent", "status", "message", "started", "finished"):
            assert f in running[j1["id"]], f
        assert running[j1["id"]]["total"] == p1["count"]
        a, b = _wait(c, j1["id"]), _wait(c, j2["id"])
        assert a["status"] == b["status"] == "done"
        assert a["percent"] == 100 and a["done"] == a["total"] == p1["count"]
        assert {x["id"] for x in c.ok("/api/jobs")["jobs"]} >= {j1["id"], j2["id"]}  # finished jobs are still listed
    finally:
        restore()
    for done in (a, b):  # leave the shared mailbox as it was
        _wait(c, c.ok("/api/undo", {"action_id": done["result"]["action_id"]})["id"])


def test_overlapping_jobs_are_refused(app):
    c, _, srv = app
    restore = _slow_gmail(srv)
    try:
        p1 = c.ok("/api/plan", {"kind": "label", "label": "Overlap", "target": {"senders": ["deals@megastore.com"]}})
        p2 = c.ok("/api/plan", {"kind": "label", "label": "Overlap 2", "target": {"senders": ["deals@megastore.com", "promo@fashionhub.com"]}})
        assert p1["count"] > 0
        j1 = c.ok("/api/apply", {"plan_id": p1["plan_id"]})
        code, j, _ = c.call("/api/apply", {"plan_id": p2["plan_id"]})
        assert code == 409 and "busy" in j["error"] and "deals@megastore.com" in j["error"]
        code, j, _ = c.call("/api/unsubscribe", {"sender": "deals@megastore.com"})
        assert code == 409
        s1 = c.ok("/api/sync", {})
        assert c.call("/api/sync", {})[0] == 409  # one sync at a time
        done = _wait(c, j1["id"])
        _wait(c, s1["id"])
    finally:
        restore()
    _wait(c, c.ok("/api/undo", {"action_id": done["result"]["action_id"]})["id"])


def test_sync_reports_progress(app):
    c, acc, _ = app
    acc.store.delete(sorted(acc.store.known_ids())[:120])  # a full sync fetches these again, with progress
    j = c.ok("/api/sync", {"full": True})
    done = _wait(c, j["id"])
    assert done["status"] == "done" and done["percent"] == 100
    assert done["total"] and done["done"] == done["total"]


def test_unsubscribe_many_is_one_job_with_progress(app):
    c, _, _ = app
    j = c.ok("/api/unsubscribe_many", {"senders": ["news@techweekly.io", "hello@designletter.co"]})
    done = _wait(c, j["id"])
    assert done["status"] == "done" and done["total"] == 2 and done["done"] == 2
    assert done["result"]["done"] == 1 and done["result"]["manual"][0]["s"] == "hello@designletter.co"


def test_sender_rows_carry_safe_unsubscribe_links(app):
    c, _, _ = app
    rows = {r["from_addr"]: r for r in c.ok("/api/senders?min_count=1")["senders"]}
    for r in rows.values():
        assert r["unsub_url"] is None or r["unsub_url"].startswith("https://")
        assert r["unsub_mailto"] is None or r["unsub_mailto"].startswith("mailto:")
    assert rows["news@techweekly.io"]["unsub_mailto"].startswith("mailto:")
    d = {x["domain"]: x for x in c.ok("/api/domains")["domains"]}
    assert d["techweekly.io"]["unsubscribe"][0]["sender"] == "news@techweekly.io"


def test_left_alone_panel(app, monkeypatch):
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    c, _, _ = app
    p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["statements@securebank.com", "alex.morgan@gmail.com"]}})
    assert "important" in p["skipped_kinds"] and "people you write to" in p["skipped_kinds"]
    s = c.ok(f"/api/skipped?plan_id={p['plan_id']}&reason=important")
    assert s["total"] == 60 and len(s["messages"]) == 60 and s["can_include"]
    m = s["messages"][0]
    assert m["important"] and "IMPORTANT" in m["labels"] and m["gmail_url"].startswith("https://mail.google.com/mail/?authuser=")
    assert m["subject"] and m["from_addr"] == "statements@securebank.com"
    assert c.ok(f"/api/skipped?plan_id={p['plan_id']}&reason=starred")["total"] == 0
    p2 = c.ok("/api/plan", {"kind": "archive", "include_important": True, "target": {"senders": ["statements@securebank.com"]}})
    assert p2["count"] == 60  # "include these too"
    assert c.call("/api/skipped?plan_id=nope&reason=important")[0] == 410


def test_quick_win_with_senders_left_out(app):
    c, _, _ = app
    w = next(x for x in c.ok("/api/wins")["wins"] if x["id"] == "ignored-lists")
    keep = w["senders"][:1]
    chosen = [s for s in w["senders"] if s not in keep]
    p = c.ok("/api/plan", {"kind": "trash", "target": {"senders": chosen}})
    assert keep[0] not in p["senders"] and set(p["senders"]) == set(chosen)


def test_plans_for_chosen_emails(app):
    c, acc, _ = app
    bank = acc.store.message_ids("statements@securebank.com")[:2]
    shop = acc.store.message_ids("offers@travelnow.com")[:3]
    p = c.ok("/api/plan", {"kind": "archive", "include_important": False, "target": {"ids": bank + shop}})
    assert p["skipped"]["important"] == 2 and "selected" in p["description"]
    p = c.ok("/api/plan", {"kind": "label", "label": "Chosen", "target": {"ids": shop}})
    r = c.job("/api/apply", {"plan_id": p["plan_id"]})
    d = c.ok(f"/api/history/{r['action_id']}")  # history with full details
    assert d["count"] == 3 and d["messages"][0]["gmail_url"] and d["meta"]["label"] == "Chosen" and d["undoable"]
    c.job("/api/undo", {"action_id": r["action_id"]})
    assert c.ok(f"/api/history/{r['action_id']}")["undone_at"]
    hist = c.ok("/api/history?kind=label")["actions"]
    assert hist and all(a["kind"] == "label" for a in hist)


def test_last_sync_in_status_and_sender_detail(app):
    c, acc, _ = app
    st = c.ok("/api/status")
    assert st["last_sync"] and time.time() - st["last_sync"] < 3600
    d = c.ok("/api/sender?addr=deals@megastore.com")
    assert len(d["messages"]) == 50 and d["messages"][0]["gmail_url"] and "unread" in d["messages"][0]
    assert "recommendation" in d


def test_largest_with_filters(app):
    c, _, _ = app
    big = c.ok("/api/largest?min_mb=10")
    assert big["total"] >= 2 and all(m["size"] > 10_000_000 for m in big["messages"])
    assert c.ok("/api/largest?min_mb=10&older_than_days=500")["total"] < big["total"]


def test_filter_page_endpoints(app):
    c, _, _ = app
    r = c.ok("/api/filter/run", {"spec": {"from": "megastore", "unread": True}, "sort": "size_desc", "limit": 10})
    assert r["total"] > 10 and len(r["rows"]) == 10 and r["total_bytes"] > 0
    assert all(row["unread"] for row in r["rows"]) and r["rows"][0]["size"] >= r["rows"][-1]["size"]
    assert "from:" in r["gmail_query"] and "is:unread" in r["gmail_query"] and r["unexpressible"] == []
    assert c.call("/api/filter/run", {"spec": {"larger_mb": "lots"}})[0] == 400  # validated
    code, raw, h = c.call("/api/filter/export", {"spec": {"from": "megastore"}})
    assert code == 200 and "attachment" in h["Content-Disposition"] and raw.count(b"\n") > 100
    c.ok("/api/views/save", {"name": "Shop unread", "spec": {"from": "megastore", "unread": True}})
    assert any(v["name"] == "Shop unread" for v in c.ok("/api/views")["views"])
    c.ok("/api/views/delete", {"name": "Shop unread"})
    assert not any(v["name"] == "Shop unread" for v in c.ok("/api/views")["views"])
    p = c.ok("/api/plan", {"kind": "label", "label": "Filtered", "target": {"filter": {"from": "megastore"}}})
    assert p["count"] == 260 and "matching the filter" in p["description"]
    code, j, _ = c.call("/api/filter/rule", {"spec": {"suggestion": "unsubscribe"}, "folder": "X"})
    assert code == 400 and "can't be a Gmail rule" in j["error"]
    res = c.job("/api/filter/rule", {"spec": {"from": "travelnow.com"}, "folder": "Travel deals", "skip_inbox": False})
    assert res["rule_id"]


def test_ai_settings_never_return_the_key(app, tmp_path, monkeypatch):
    c, _, _ = app
    from gmail_cleaner import auth as gauth

    monkeypatch.setattr(gauth, "CONFIG_DIR", str(tmp_path))
    for k in ("LLM_CLOUD_KEY", "LLM_CLOUD_KEY_FILE", "LLM_CLOUD_URL", "LLM_CLOUD_MODEL", "LLM_BACKEND"):
        monkeypatch.delenv(k, raising=False)
    s = c.ok("/api/ai/settings")
    assert s["cloud"]["key_set"] is False
    s = c.ok("/api/ai/key", {"key": "gsk_secretsecret1234"})
    assert s["cloud"]["key_set"] and s["cloud"]["key_hint"].endswith("1234")
    assert "gsk_secretsecret1234" not in json.dumps(s) and "gsk_secretsecret1234" not in json.dumps(c.ok("/api/ai/settings"))
    assert oct(os.stat(tmp_path / "cloud_key").st_mode & 0o777) == "0o600"
    assert c.ok("/api/status")["ai"]["cloud"] is True  # the Cloud toggle is enabled once a key is saved
    s = c.ok("/api/ai/key", {"remove": True})
    assert s["cloud"]["key_set"] is False


def test_accounts_switch_add_remove(app, monkeypatch):
    c, acc, srv = app
    assert c.ok("/api/accounts")["demo"] is True  # the demo has no switcher
    assert c.call("/api/accounts/switch", {"email": "x@example.com"})[0] == 400
    calls = []
    other = type(acc)(acc.gmail, acc.store, "other@example.com", demo=False)
    listed = [{"email": "you@example.com", "current": True}, {"email": "other@example.com", "current": False}]
    monkeypatch.setattr(web.auth, "accounts", lambda: listed)
    monkeypatch.setattr(web.auth, "set_current", lambda e: calls.append(("current", e)))
    monkeypatch.setattr(web.auth, "add_account", lambda open_browser=True: "new@example.com")
    monkeypatch.setattr(web.auth, "remove_account", lambda e, delete_data=False: calls.append(("remove", e, delete_data)) or True)
    monkeypatch.setattr(web.core, "open_account", lambda email=None, interactive=False: other)
    real = srv.app.acc
    srv.app.acc = type(acc)(acc.gmail, acc.store, acc.me, demo=False)
    try:
        assert len(c.ok("/api/accounts")["accounts"]) == 2
        restore = _slow_gmail(srv, 1.0)
        j = c.ok("/api/sync", {})
        assert c.call("/api/accounts/switch", {"email": "other@example.com"})[0] == 409  # not while jobs run
        restore()
        _wait(c, j["id"])
        r = c.ok("/api/accounts/switch", {"email": "other@example.com"})
        assert r["current"] == "other@example.com" and ("current", "other@example.com") in calls
        assert c.job("/api/accounts/add", {}) == {"email": "new@example.com"}
        c.ok("/api/accounts/remove", {"email": "old@example.com", "delete_data": True})
        assert ("remove", "old@example.com", True) in calls
    finally:
        srv.app.acc = real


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
        b.js(
            "[...document.querySelectorAll('#wins .win')].find(w => w.textContent.includes(\"don't open\"))"
            ".querySelector('.win-acts .btn.primary').click()"
        )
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
        # the Filter page: build a filter, tick two results, preview an action on exactly those
        b.js("document.querySelector('.tabs button[data-tab=filter]').click()")
        b.js("const i = document.querySelector('#fl-domain'); i.value = 'megastore.com'; i.dispatchEvent(new Event('input')); 'ok'")
        b.wait("document.querySelector('#fl-chips .chip') !== null && document.querySelectorAll('#filter-table tbody tr').length > 1", 10)
        assert "megastore.com" in b.js("document.querySelector('#fl-chips').textContent")
        b.js("document.querySelectorAll('#filter-table tbody input[type=checkbox]')[0].click()")
        b.js("document.querySelectorAll('#filter-table tbody input[type=checkbox]')[1].click()")
        assert "2 emails" in b.js("document.querySelector('#bulk-count').textContent")
        assert b.js("document.querySelector('#bulk').classList.contains('show')")
        b.js("document.querySelector('[data-bulk=trash]').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        assert b.js("document.querySelector('#dlg .plan-count').textContent").startswith("2")
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        # AI settings open as a dialog; the key field is never pre-filled
        b.js("document.querySelector('#ai-settings-btn').click()")
        b.wait("document.querySelector('#ai-dlg').open && document.querySelector('#ai-l-preset').options.length > 0", 10)
        assert b.js("(document.querySelector('#ai-c-key') || {value: ''}).value") == ""
        b.js("document.querySelector('#ai-cancel').click()")
        b.wait("!document.querySelector('#ai-dlg').open", 5)
        for tab in ("filter", "organize", "rules", "largest", "history", "wins", "senders"):
            b.js(f"document.querySelector('.tabs button[data-tab={tab}]').click()")
            assert b.js(f"!document.querySelector('#tab-{tab}').classList.contains('hidden')")
        b.js("document.querySelector('.tabs button[data-tab=organize]').click()")
        b.js("document.querySelector('#st-load').click()")
        b.wait("document.querySelectorAll('#structure .st-folder').length > 2")
        # every suggested folder has its own Auto-file switch; the main switch sets them all, and the count follows
        assert b.js("document.querySelectorAll('#structure .st-auto:checked').length") == b.js(
            "document.querySelectorAll('#structure .st-folder').length"
        )
        assert "Gmail filter" in b.js("document.querySelector('#st-count').textContent")
        b.js("document.querySelector('#st-filters').click()")
        assert b.js("document.querySelectorAll('#structure .st-auto:checked').length") == 0
        assert "no rules" in b.js("document.querySelector('#st-count').textContent")
        b.js("document.querySelector('#st-filters').click()")
        # two jobs at once: a thin bar for each at the top, and a tray entry for each
        c, _, srv = app
        restore = _slow_gmail(srv, 2.5)
        try:
            b.js("document.querySelector('#sync-btn').click()")
            b.js(
                "api('plan', {kind: 'label', label: 'Browser bar', target: {senders: ['deals@megastore.com']}})"
                ".then(p => runJob(api('apply', {plan_id: p.plan_id}))); 'started'"  # return at once, not the promise
            )
            b.wait("document.querySelectorAll('#topbars .tb').length >= 2", 20)
            b.wait("document.querySelectorAll('#jobtray .jt.running, #jobtray .jt.queued').length >= 2", 20)
            if os.environ.get("SHOTS"):
                os.makedirs(os.environ["SHOTS"], exist_ok=True)
                for theme in ("light", "dark"):
                    b.js(f"document.documentElement.dataset.theme = '{theme}'")
                    time.sleep(0.4)
                    with open(os.path.join(os.environ["SHOTS"], f"jobs-{theme}.png"), "wb") as f:
                        f.write(base64.b64decode(b.send("Page.captureScreenshot", format="png")["data"]))
        finally:
            restore()
        b.wait("document.querySelectorAll('#topbars .tb:not(.finishing)').length === 0", 60)
        b.wait("document.querySelector('#jobtray .jt.done') !== null", 10)
        for a in c.ok("/api/history")["actions"]:
            if "Browser bar" in a["detail"] and a["undoable"]:
                _wait(c, c.ok("/api/undo", {"action_id": a["id"]})["id"])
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


# ---------- "include these too": every category a preview leaves alone ----------


def _rows(acc, sql, *args):
    with acc.store.db() as db:
        return [dict(r) for r in db.execute(sql, args)]


def _plan_ids(srv, p):
    return set(srv.app.peek_plan(p["plan_id"]).ids)


def test_include_starred_brings_in_the_starred_ids(app):
    c, acc, srv = app
    starred = {r["id"] for r in _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% STARRED %'", "alex.morgan@gmail.com")}
    assert starred
    p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert p["skipped"]["starred"] == len(starred) and not starred & _plan_ids(srv, p)
    assert "starred" in p["includable"] and p["include_keys"]["starred"] == "starred" and p["included"] == []
    p2 = c.ok("/api/plan", {"kind": "archive", "include": ["starred"], "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert starred <= _plan_ids(srv, p2) and p2["count"] == p["count"] + len(starred)
    assert not p2["skipped"].get("starred") and p2["included"] == ["starred"]
    assert c.ok(f"/api/skipped?plan_id={p['plan_id']}&reason=starred")["can_include"]


def test_every_include_key_works(app, monkeypatch):
    c, acc, srv = app
    # important
    base = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["statements@securebank.com"]}})
    assert base["skipped"]["important"] == 60 and base["include_keys"]["important"] == "important"
    assert c.ok("/api/plan", {"kind": "archive", "include": ["important"], "target": {"senders": ["statements@securebank.com"]}})["count"] == 60
    # your own sent mail
    sent = acc.store.message_ids("you@example.com")[:4]
    p = c.ok("/api/plan", {"kind": "trash", "target": {"ids": sent}})
    assert p["skipped"]["your own sent mail"] == 4 and p["count"] == 0 and p["include_keys"]["your own sent mail"] == "sent"
    p = c.ok("/api/plan", {"kind": "trash", "include": ["sent"], "target": {"ids": sent}})
    assert set(sent) == _plan_ids(srv, p)
    # protected senders
    acc.store.protect("digest@medium-like.com")
    try:
        p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["digest@medium-like.com"]}})
        assert p["skipped"]["protected"] > 0 and p["count"] == 0
        p = c.ok("/api/plan", {"kind": "archive", "include": ["protected"], "target": {"senders": ["digest@medium-like.com"]}})
        assert p["count"] > 0 and not p["skipped"].get("protected")
    finally:
        acc.store.protect("digest@medium-like.com", False)
    # people you write to (a preference, off by default)
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")
    p = c.ok("/api/plan", {"kind": "archive", "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert p["skipped"].get("people you write to") and p["count"] == 0
    p = c.ok("/api/plan", {"kind": "archive", "include": ["people"], "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert p["count"] > 0 and p["skipped"]["starred"] > 0  # people in, starred still left alone
    p = c.ok("/api/plan", {"kind": "archive", "include": ["people", "starred"], "target": {"senders": ["alex.morgan@gmail.com"]}})
    assert p["count"] == len(acc.store.message_ids("alex.morgan@gmail.com")) and sorted(p["included"]) == ["people", "starred"]
    # the include toggles work for filter plans too
    p = c.ok("/api/plan", {"kind": "archive", "include": ["starred", "people"], "target": {"filter": {"from": "alex.morgan", "starred": True}}})
    assert p["count"] > 0


def test_invalid_include_values_are_refused(app):
    c, _, _ = app
    for bad in (["everything"], ["starred", "drafts"], "starred", [1]):
        code, j, _ = c.call("/api/plan", {"kind": "archive", "include": bad, "target": {"senders": ["deals@megastore.com"]}})
        assert code == 400, (bad, j)
    assert c.ok("/api/plan", {"kind": "archive", "include": [], "target": {"senders": ["deals@megastore.com"]}})["count"] >= 0


# ---------- archive & trash ----------


def test_archive_summary(app):
    c, acc, _ = app
    s = c.ok("/api/archive/summary")
    assert s["total"] > 0 and s["bytes"] > 0 and 0 <= s["only_archived"]["count"] <= s["total"]
    assert sum(b["count"] for b in s["by_age"]) == s["total"] and s["by_age"][-1]["bucket"]
    top = s["by_sender"][0]
    assert top["from_addr"] and top["count"] > 0 and top["gmail_url"].startswith("https://mail.google.com/")
    assert all(f["name"] for f in s["by_folder"])
    # trashing a sender's archived mail touches only the archived part
    ids = _rows(acc, "SELECT id FROM messages WHERE from_addr='promo@fashionhub.com' AND labels NOT LIKE '% INBOX %' AND labels NOT LIKE '% TRASH %'")
    p = c.ok("/api/plan", {"kind": "trash", "target": {"archived_from": ["promo@fashionhub.com"]}})
    assert p["count"] == len(ids) and p["count"] < len(acc.store.message_ids("promo@fashionhub.com"))


def test_trash_summary_paging_restore_and_undo(app):
    c, acc, _ = app
    before = c.ok("/api/trash/summary")
    assert before["auto_delete_days"] == 30 and before["gmail_url"].startswith("https://mail.google.com/")
    p = c.ok("/api/plan", {"kind": "trash", "target": {"senders": ["updates@oldforum.net"]}})
    assert p["count"] > 3
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    after = c.ok("/api/trash/summary")
    assert after["count"] == before["count"] + p["count"]
    first = c.ok("/api/trash/page?limit=3")
    assert len(first["rows"]) == 3 and first["next_page_token"]
    assert all(r["id"] and r["gmail_url"] for r in first["rows"])
    second = c.ok("/api/trash/page?limit=3&token=" + first["next_page_token"])
    assert not {r["id"] for r in first["rows"]} & {r["id"] for r in second["rows"]}
    senders = c.ok("/api/trash/senders")
    assert senders["available"] and any(s["from_addr"] == "updates@oldforum.net" for s in senders["senders"])
    # restore two: a job, then Undo puts them back in the Trash
    ids = [r["id"] for r in first["rows"][:2]]
    assert c.call("/api/trash/restore", {"ids": []})[0] == 400
    assert c.call("/api/trash/restore", {"ids": ["../etc"]})[0] == 400
    r = c.job("/api/trash/restore", {"ids": ids})
    assert r["restored"] == 2 and r["action_id"]
    assert c.ok("/api/trash/summary")["count"] == after["count"] - 2
    assert not set(ids) & {x["id"] for x in c.ok("/api/trash/page?limit=100")["rows"]}
    c.job("/api/undo", {"action_id": r["action_id"]})
    assert c.ok("/api/trash/summary")["count"] == after["count"]
    # put everything back as it was for the other tests
    rest = [x["id"] for x in c.ok("/api/trash/page?limit=100")["rows"] if x["from_addr"] == "updates@oldforum.net"]
    c.job("/api/trash/restore", {"ids": rest})


def test_trash_endpoints_need_the_token(app):
    c, _, _ = app
    for path in ("/api/archive/summary", "/api/trash/summary", "/api/trash/page", "/api/trash/senders", "/api/folders/manage"):
        assert c.call(path, token=False)[0] == 403, path
    assert c.call("/api/trash/restore", {"ids": ["x"]}, token=False)[0] == 403


def test_trash_senders_is_optional(app, monkeypatch):
    c, _, _ = app
    mod = web.cleanup_module()
    monkeypatch.delattr(mod, "trash_senders")
    assert c.ok("/api/trash/senders") == {"available": False, "senders": []}


# ---------- the Folders page ----------


def _folders(c):
    return {f["name"]: f for f in c.ok("/api/folders/manage")["folders"]}


def test_folders_page_tree_and_kpis(app):
    c, acc, _ = app
    c.job("/api/folders/run", {"op": "create", "name": "FP/Kids/One"})
    r = c.ok("/api/folders/manage")
    f = {x["name"]: x for x in r["folders"]}
    assert {"FP", "FP/Kids", "FP/Kids/One"} <= set(f)
    assert f["FP"]["children"] == 2 and f["FP/Kids"]["leaf"] == "Kids" and f["FP/Kids"]["depth"] == 1
    assert f["FP"]["gmail_url"].endswith("#label/FP") and "authuser=" in f["FP"]["gmail_url"]
    assert f["FP/Kids/One"]["gmail_url"].endswith("#label/FP%2FKids%2FOne")
    assert r["overview"]["count"] == len(r["folders"]) and f["FP"]["id"] in r["overview"]["empty_ids"]
    assert isinstance(r["suggestions"], list)
    assert any("created folder FP/Kids/One" in a["detail"] for a in c.ok("/api/history")["actions"])
    assert c.call("/api/folders/run", {"op": "create", "name": "FP"})[0] == 400  # exists
    assert c.call("/api/folders/run", {"op": "explode"})[0] == 400
    # sizes and newest dates come from the cache
    p = c.ok("/api/plan", {"kind": "label", "label": "FP/Kids", "target": {"senders": ["files@bigshare.net"]}})
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    k = _folders(c)["FP/Kids"]
    assert k["total"] == 1 and k["size"] > 0 and k["newest"]


def test_folders_page_rename_with_children_and_move(app):
    c, _, _ = app
    c.job("/api/folders/run", {"op": "create", "name": "Ren/A/B"})
    c.job("/api/folders/run", {"op": "create", "name": "Dest"})
    f = _folders(c)
    r = c.job("/api/folders/run", {"op": "rename", "id": f["Ren"]["id"], "name": "Renamed"})
    assert len(r["renamed"]) == 3
    f = _folders(c)
    assert {"Renamed", "Renamed/A", "Renamed/A/B"} <= set(f) and "Ren" not in f
    assert c.call("/api/folders/run", {"op": "rename", "id": f["Renamed/A"]["id"], "name": "Dest"})[0] == 400  # taken
    # re-parent: Move into… is a rename to Parent/Name; children follow
    c.job("/api/folders/run", {"op": "move", "id": f["Renamed/A"]["id"], "parent": f["Dest"]["id"]})
    f = _folders(c)
    assert {"Dest/A", "Dest/A/B"} <= set(f) and "Renamed/A" not in f
    assert c.call("/api/folders/run", {"op": "move", "id": f["Dest"]["id"], "parent": f["Dest/A/B"]["id"]})[0] == 400  # into itself
    c.job("/api/folders/run", {"op": "move", "id": f["Dest/A/B"]["id"], "parent": ""})  # to the top level
    assert "B" in _folders(c)
    assert c.call("/api/folders/run", {"op": "rename", "id": "Label_nope", "name": "X"})[0] == 404


def test_folders_page_merge_and_delete(app):
    c, acc, _ = app
    for n in ("Mg/Into", "Mg/One", "Mg/Two", "Mg/Three"):
        c.job("/api/folders/run", {"op": "create", "name": n})
    f = _folders(c)
    p = c.ok("/api/plan", {"kind": "label", "label": "Mg/One", "target": {"senders": ["hello@designletter.co"]}})
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    n = _folders(c)["Mg/One"]["total"]
    assert n > 0
    r = c.job("/api/folders/run", {"op": "merge", "id": f["Mg/One"]["id"], "into": f["Mg/Into"]["id"]})
    assert r["moved"] == n
    assert _folders(c)["Mg/Into"]["total"] == n and "Mg/One" not in _folders(c)
    c.job("/api/folders/run", {"op": "merge_many", "ids": [f["Mg/Two"]["id"], f["Mg/Three"]["id"]], "into": f["Mg/Into"]["id"]})
    assert not {"Mg/Two", "Mg/Three"} & set(_folders(c))
    assert c.call("/api/folders/run", {"op": "merge", "id": f["Mg/Into"]["id"], "into": f["Mg/Into"]["id"]})[0] == 400
    # delete: a non-empty folder needs force; the mail is kept
    code, j, _ = c.call("/api/folders/run", {"op": "delete", "id": f["Mg/Into"]["id"]})
    assert code == 400 and "Confirm" in j["error"]
    before = len(acc.store.message_ids("hello@designletter.co"))
    r = c.job("/api/folders/run", {"op": "delete", "id": f["Mg/Into"]["id"], "force": True})
    assert r["messages_kept"] == n and len(acc.store.message_ids("hello@designletter.co")) == before
    assert "Mg/Into" not in _folders(c)
    assert any("deleted folder Mg/Into" in a["detail"] for a in c.ok("/api/history")["actions"])


def test_folders_page_delete_empty_folders(app):
    c, _, _ = app
    for n in ("Empty1", "Empty2/Sub"):
        c.job("/api/folders/run", {"op": "create", "name": n})
    p = c.ok("/api/plan", {"kind": "label", "label": "NotEmpty", "target": {"senders": ["files@bigshare.net"]}})
    c.job("/api/apply", {"plan_id": p["plan_id"]})
    o = c.ok("/api/folders/manage")["overview"]
    f = _folders(c)
    assert {f["Empty1"]["id"], f["Empty2"]["id"], f["Empty2/Sub"]["id"]} <= set(o["empty_ids"]) and f["NotEmpty"]["id"] not in o["empty_ids"]
    assert o["empty"] == len(o["empty_ids"])
    # the selection includes a folder with mail: refused unless confirmed
    assert c.call("/api/folders/run", {"op": "delete_many", "ids": [f["Empty1"]["id"], f["NotEmpty"]["id"]]})[0] == 400
    r = c.job("/api/folders/run", {"op": "delete_many", "ids": o["empty_ids"]})
    assert len(r["deleted"]) == len(o["empty_ids"]) and r["messages_kept"] == 0
    after = c.ok("/api/folders/manage")["overview"]
    assert after["empty"] == 0 and "NotEmpty" in _folders(c)
    c.job("/api/folders/run", {"op": "delete", "id": f["NotEmpty"]["id"], "force": True})


def _start_browser():
    prof = tempfile.mkdtemp(prefix="gc-browser-")
    extra = ["--no-sandbox"] if os.environ.get("CI") else []
    proc = subprocess.Popen(
        [BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", *extra, f"--user-data-dir={prof}", "--remote-debugging-port=0", "about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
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
    return proc, prof, b


def _shots(b, name, widths=(1400, 390), full=True):
    """With SHOTS=dir: light and dark screenshots of the current view at each width (full page)."""
    if not os.environ.get("SHOTS"):
        return
    os.makedirs(os.environ["SHOTS"], exist_ok=True)
    b.js("document.querySelectorAll('#toasts, #jobtray').forEach(e => e.style.visibility = 'hidden'); 'ok'")
    for w in widths:
        b.send("Emulation.setDeviceMetricsOverride", width=w, height=1300 if w > 600 else 844, deviceScaleFactor=1 if w > 600 else 2, mobile=w <= 600)
        for theme in ("light", "dark"):
            b.js(f"document.documentElement.dataset.theme = '{theme}'")
            time.sleep(0.5)
            shot = b.send("Page.captureScreenshot", format="png", captureBeyondViewport=full and w <= 600)
            with open(os.path.join(os.environ["SHOTS"], f"{name}-{theme}-{w}.png"), "wb") as f:
                f.write(base64.b64decode(shot["data"]))
    b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
    b.js("document.querySelectorAll('#toasts, #jobtray').forEach(e => e.style.visibility = ''); 'ok'")


@pytest.mark.skipif(not BROWSER, reason="no Chromium-family browser found")
def test_archive_trash_folders_and_includes_in_a_browser(app, monkeypatch):
    c, acc, _ = app
    # so the preview shows every category: Priya counts as someone you write to (Alex's starred mail stays "starred")
    monkeypatch.setattr(web.actions, "guarded_people", lambda store: {"priya.sharma@example.org"})
    acc.store.protect("digest@medium-like.com")
    trashed = c.ok("/api/plan", {"kind": "trash", "target": {"senders": ["updates@oldforum.net"]}})
    c.job("/api/apply", {"plan_id": trashed["plan_id"]})
    proc, prof, b = _start_browser()
    try:
        b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=c.url + "/")
        b.wait("document.querySelectorAll('#wins .win').length > 2")
        # Archive & Trash: the Archive tab
        b.js("document.querySelector('.tabs button[data-tab=cleanup]').click()")
        b.wait("document.querySelectorAll('#ar-cards .card').length === 4 && document.querySelectorAll('#ar-table tbody tr').length > 3", 20)
        assert b.js("document.querySelectorAll('#ar-age .sbar').length") == 5
        assert b.js("document.querySelectorAll('#ar-shortcuts .ct-shortcut').length") >= 3
        assert b.js("document.querySelector('#ar-table a.gmail-link').getAttribute('rel')") == "noopener noreferrer"
        b.js("document.querySelectorAll('#ar-table tbody input[type=checkbox]')[0].click()")
        assert not b.js("document.querySelector('#ar-trash').disabled")
        b.js("document.querySelector('#ar-trash').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        b.js("document.querySelectorAll('#ar-table tbody input[type=checkbox]')[0].click()")
        _shots(b, "archive")
        # the Trash tab
        b.js("document.querySelector('#ct-seg button[data-ct=trash]').click()")
        b.wait("document.querySelector('#tr-head .th-n') !== null && document.querySelectorAll('#tr-table tbody tr').length > 0", 20)
        assert "in Trash" in b.js("document.querySelector('#tr-head .th-n').textContent")
        assert "30 days" in b.js("document.querySelector('#tr-head').textContent")
        a = "document.querySelector('#tr-empty-gmail')"
        assert b.js(f"{a}.getAttribute('rel')") == "noopener noreferrer" and b.js(f"{a}.getAttribute('target')") == "_blank"
        b.wait("!document.querySelector('#tr-senders-panel').classList.contains('hidden')", 20)
        _shots(b, "trash")
        n = b.js("document.querySelectorAll('#tr-table tbody tr').length")
        b.js("document.querySelectorAll('#tr-table tbody input[type=checkbox]')[0].click()")
        b.js("document.querySelector('#tr-restore').click()")
        b.wait("[...document.querySelectorAll('#toasts .toast')].some(t => t.textContent.includes('Restored 1 email'))", 20)
        b.wait(f"document.querySelectorAll('#tr-table tbody tr').length === {n - 1}", 20)
        # a preview that leaves every category alone; tick "Include these too" on starred
        ids = (
            [r["id"] for r in _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% STARRED %'", "alex.morgan@gmail.com")]
            + acc.store.message_ids("priya.sharma@example.org")[:3]
            + acc.store.message_ids("statements@securebank.com")[:3]
            + acc.store.message_ids("digest@medium-like.com")[:3]
            + acc.store.message_ids("you@example.com")[:3]
            + acc.store.message_ids("deals@megastore.com")[:5]
        )
        b.js("document.querySelector('.tabs button[data-tab=filter]').click()")
        b.js(f"planApply({{kind: 'trash', target: {{ids: {json.dumps(ids)}}}}}); 'started'")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .left-alone') !== null", 10)
        reasons = b.js("[...document.querySelectorAll('#dlg .la-row')].map(r => r.dataset.reason)")
        assert set(reasons) >= {"starred", "important", "protected", "people you write to", "your own sent mail"}, reasons
        assert b.js("document.querySelectorAll('#dlg input[data-include]').length") == len(reasons)
        before = int(b.js("document.querySelector('#dlg .plan-count').firstChild.textContent").replace(",", ""))
        b.js("document.querySelector('#dlg-left-alone').click()")
        b.js("document.querySelector('#dlg input[data-include=starred]').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .la-row.included') !== null", 10)
        assert b.js("document.querySelector('#dlg input[data-include=starred]').checked") is True
        assert "Starred emails are usually ones you wanted to keep." in b.js("document.querySelector('#dlg .la-row.included').textContent")
        after = int(b.js("document.querySelector('#dlg .plan-count').firstChild.textContent").replace(",", ""))
        assert after > before
        b.js("document.querySelector('#dlg input[data-include=sent]').click()")
        b.wait("document.querySelectorAll('#dlg .la-row.included').length === 2", 10)
        assert "These are emails you sent." in b.js("document.querySelector('#dlg .left-alone').textContent")
        _shots(b, "preview-includes", full=False)
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        # Folders
        c.job("/api/folders/run", {"op": "create", "name": "Browser/Nested/Deep"})
        b.js("document.querySelector('.tabs button[data-tab=folders]').click()")
        b.wait("document.querySelectorAll('#fd-tree .fd-row').length > 2 && document.querySelectorAll('#fd-cards .card').length === 4", 20)
        b.wait("document.querySelector('#fd-tree [data-folder=\"Browser/Nested/Deep\"]') !== null", 20)
        b.js("document.querySelector('#fd-tree [data-folder=\"Browser\"] .caret').click()")
        assert b.js("document.querySelector('#fd-tree [data-folder=\"Browser/Nested\"]')") is None
        b.js("document.querySelector('#fd-tree [data-folder=\"Browser\"] .caret').click()")
        b.js("document.querySelector('#fd-tree [data-folder=\"Browser\"] .more-btn').click()")
        assert b.js("document.querySelectorAll('.fd-menu button').length") == 7
        b.js("document.body.click()")
        b.js("document.querySelector('#fd-tree [data-folder=\"Browser\"] button[aria-label^=Rename]').click()")
        assert "also renames 2 sub-folders" in b.js("document.querySelector('#fd-tree .fd-edit').textContent")
        b.js(
            "{ const i = document.querySelector('#fd-tree .fd-edit input'); i.value = 'Browsed';"
            " i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter'})); } 'ok'"
        )
        b.wait("document.querySelector('#fd-tree [data-folder=\"Browsed/Nested/Deep\"]') !== null", 20)
        b.js("{ const s = document.querySelector('#fd-search'); s.value = 'deep'; s.dispatchEvent(new Event('input')); } 'ok'")
        assert b.js("document.querySelectorAll('#fd-tree .fd-row').length") == 1
        b.js("{ const s = document.querySelector('#fd-search'); s.value = ''; s.dispatchEvent(new Event('input')); } 'ok'")
        _shots(b, "folders")
        assert b.errors() == []
        for f in c.ok("/api/folders/manage")["folders"]:
            if f["name"] == "Browsed":
                c.job(
                    "/api/folders/run",
                    {"op": "delete_many", "ids": [x["id"] for x in c.ok("/api/folders/manage")["folders"] if x["name"].startswith("Browsed")]},
                )
    finally:
        acc.store.protect("digest@medium-like.com", False)
        rest = [x["id"] for x in c.ok("/api/trash/page?limit=100")["rows"] if x["from_addr"] == "updates@oldforum.net"]
        if rest:
            c.job("/api/trash/restore", {"ids": rest})
        proc.terminate()
        shutil.rmtree(prof, ignore_errors=True)


# ---------- suggestions, the folder panel, plain-English commands, triage, automation, undo all ----------


def _ensure_folder(c, name):
    if not any(f["name"] == name for f in c.ok("/api/folders/manage")["folders"]):
        c.job("/api/folders/run", {"op": "create", "name": name})


def _delete_folders(c, prefix):
    ids = [x["id"] for x in c.ok("/api/folders/manage")["folders"] if x["name"] == prefix or x["name"].startswith(prefix + "/")]
    if ids:
        c.job("/api/folders/run", {"op": "delete_many", "ids": ids, "force": True})


def _cleanup_rules(c, before):
    for r in c.ok("/api/rules")["rules"]:
        if r["id"] not in before:
            c.ok("/api/rules/delete", {"id": r["id"]})


def test_rule_suggestions_one_click_set_up(app):
    c, acc, srv = app
    before = {r["id"] for r in c.ok("/api/rules")["rules"]}
    folders_before = {f["name"] for f in c.ok("/api/folders/manage")["folders"]}
    filters_before = len(acc.gmail.list_filters()) if hasattr(acc.gmail, "list_filters") else None
    r = c.ok("/api/suggestions/rules?ai=0")
    assert r["ai"] is False and r["suggestions"]
    s = next(x for x in r["suggestions"] if x["rule"]["match"] == "sender" and x["rule"]["folder"])
    for k in ("id", "title", "why", "source", "confidence", "affects", "rule"):
        assert k in s
    try:
        res = c.job("/api/suggestions/rules/apply", {"id": s["id"]})
        assert res["rule_id"] and res["filter_id"]
        rules = c.ok("/api/rules")["rules"]
        new = [x for x in rules if x["id"] not in before]
        assert [(x["pattern"], x["folder"]) for x in new] == [(s["rule"]["pattern"], s["rule"]["folder"])]
        assert new[0]["filter_id"] == res["filter_id"]  # its Gmail filter was created
        if filters_before is not None:
            assert len(acc.gmail.list_filters()) == filters_before + 1
        # the mail already there was filed now, and that step is in History (undoable)
        if res.get("applied") and res["applied"].get("changed"):
            assert any(a["id"] == res["applied"]["action_id"] and a["undoable"] for a in c.ok("/api/history")["actions"])
            c.job("/api/undo", {"action_id": res["applied"]["action_id"]})
        # a sender with a rule isn't suggested again
        assert s["rule"]["pattern"] not in [x["rule"]["pattern"] for x in c.ok("/api/suggestions/rules")["suggestions"]]
        # an unknown id: a clear 404
        code, j, _ = c.call("/api/suggestions/rules/apply", {"id": "nope"})
        assert code == 404 and "refresh" in j["error"]
    finally:
        _cleanup_rules(c, before)
        if s["rule"]["folder"] not in folders_before:
            _delete_folders(c, s["rule"]["folder"])


def test_rule_suggestions_dismiss_and_undo(app):
    c, acc, _ = app
    first = c.ok("/api/suggestions/rules")["suggestions"][0]
    c.ok("/api/suggestions/rules/dismiss", {"id": first["id"]})
    after = c.ok("/api/suggestions/rules")
    assert first["id"] not in [x["id"] for x in after["suggestions"]] and after["dismissed"] == 1
    assert first["id"] in json.loads(acc.store.get_meta(web.DISMISSED))  # remembered in the store
    c.ok("/api/suggestions/rules/dismiss", {"id": first["id"], "undo": True})
    assert first["id"] in [x["id"] for x in c.ok("/api/suggestions/rules")["suggestions"]]
    assert c.call("/api/suggestions/rules/dismiss", {})[0] == 400


def test_rule_suggestions_ask_ai_without_a_model(app, monkeypatch):
    c, _, _ = app
    monkeypatch.setattr(web.llm, "available", lambda backend: False)
    r = c.ok("/api/suggestions/rules?ai=1")
    assert r["ai"] is True and r["backend"] is None and "Offline" in r["backend_label"] and "No AI model" in r["note"]
    assert r["suggestions"]  # the activity suggestions are still there


def test_rule_suggestions_ask_ai_with_a_fake_model(app, monkeypatch):
    c, _, _ = app
    seen = {}

    def fake(store, me, labels, use_ai=False, backend=None, limit=20):
        seen.update(use_ai=use_ai, backend=backend)
        out = web.engine("suggest").Suggestions(
            [{"id": "ai1", "title": "AI idea", "why": "w", "source": "ai", "confidence": "low", "affects": {"existing": 0, "bytes": 0}, "rule": {}}]
        )
        out.model = "tiny-model"
        return out

    monkeypatch.setattr(web.llm, "available", lambda backend: backend == "local")
    monkeypatch.setattr(web.engine("suggest"), "rule_suggestions", fake)
    r = c.ok("/api/suggestions/rules?ai=1")
    assert seen == {"use_ai": True, "backend": "local"}
    assert r["backend"] == "local" and "tiny-model" in r["backend_label"] and r["suggestions"][0]["source"] == "ai"


def test_folder_panel(app):
    c, acc, _ = app
    _delete_folders(c, "Panel")
    _ensure_folder(c, "Panel")
    p = c.ok("/api/plan", {"kind": "move", "target": {"domain": "megastore.com"}, "label": "Panel/Shop"})
    res = c.job("/api/apply", {"plan_id": p["plan_id"]})
    try:
        f = next(x for x in c.ok("/api/folders/manage")["folders"] if x["name"] == "Panel/Shop")
        d = c.ok("/api/folders/panel?id=" + f["id"])
        assert d["folder"]["name"] == "Panel/Shop" and d["folder"]["count"] == p["count"]
        for k in ("unread", "bytes", "oldest", "newest"):
            assert k in d["folder"]
        assert d["folder"]["gmail_url"].startswith("https://mail.google.com/")
        assert d["top_senders"][0]["from_addr"].endswith("megastore.com") and "gmail_url" in d["top_senders"][0]
        assert sum(b["count"] for b in d["by_age"]) == d["folder"]["count"]
        assert isinstance(d["subfolders"], list) and isinstance(d["rules"], list) and isinstance(d["suggestions"], list)
        parent = next(x for x in c.ok("/api/folders/manage")["folders"] if x["name"] == "Panel")
        assert [s["name"] for s in c.ok("/api/folders/panel?id=" + parent["id"])["subfolders"]] == ["Panel/Shop"]
        assert c.call("/api/folders/panel?id=Label_nope")[0] == 404
        # a folder suggestion's rule goes through suggestions/apply (re-checked by the engine)
        assert c.call("/api/suggestions/apply", {"suggestion": {"title": "x"}})[0] == 400
    finally:
        c.job("/api/undo", {"action_id": res["action_id"]})
        _delete_folders(c, "Panel")


def test_sender_suggestions_and_largest_hints(app):
    c, _, _ = app
    r = c.ok("/api/suggestions/senders?addrs=deals@megastore.com,notifications@github.com,nobody@nowhere.example")
    s = r["suggestions"]
    assert set(s) == {"deals@megastore.com", "notifications@github.com", "nobody@nowhere.example"}
    assert s["nobody@nowhere.example"] is None
    assert s["deals@megastore.com"]["title"] and (s["deals@megastore.com"].get("action") or s["deals@megastore.com"].get("rule"))
    hints = c.ok("/api/suggestions/largest?limit=100")["hints"]
    assert hints and {h["hint"] for h in hints.values()} <= {"trash", "keep"}
    assert all(h["reason"] for h in hints.values())


def test_rules_create_from_a_command(app):
    c, _, _ = app
    before = {r["id"] for r in c.ok("/api/rules")["rules"]}
    try:
        res = c.job("/api/rules/create", {"rule": {"match": "sender", "pattern": "updates@oldforum.net", "folder": "Cmd/Forum", "skip_inbox": True}})
        assert res["rule_id"] and res["filter_id"]
        assert any(r["pattern"] == "updates@oldforum.net" and r["folder"] == "Cmd/Forum" for r in c.ok("/api/rules")["rules"])
        if res.get("applied") and res["applied"].get("action_id"):
            c.job("/api/undo", {"action_id": res["applied"]["action_id"]})
    finally:
        _cleanup_rules(c, before)
        _delete_folders(c, "Cmd")
    assert c.call("/api/rules/create", {"rule": {"match": "sender"}})[0] == 400


def test_nl_command_and_filter_offline(app, monkeypatch):
    c, _, _ = app
    monkeypatch.setattr(web.llm, "default_backend", lambda: "local")
    r = c.ok("/api/nl/command", {"text": "archive emails from deals@megastore.com older than 30 days", "backend": "offline"})
    assert r["kind"] == "archive" and r["target"]["filter"]["from"] == "deals@megastore.com" and r["backend"] == "offline"
    assert "Offline" in r["backend_label"] and r["explanation"]
    p = c.ok("/api/plan", {"kind": r["kind"], "target": r["target"]})  # what the page does next: the usual preview
    assert p["count"] > 0
    f = c.ok("/api/nl/filter", {"text": "big emails from megastore.com older than a year", "backend": "offline"})
    assert f["spec"]["domain"] == "megastore.com" and f["spec"]["older_than_days"] == 365
    # no model reachable at all (whatever runs on this machine): nl's own fallback, still an answer
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(web.llm, "available", lambda backend: False)
    f2 = c.ok("/api/nl/filter", {"text": "emails from megastore.com"})
    assert f2["backend"] == "offline" and f2["spec"]["domain"] == "megastore.com"
    # nonsense: a kind 422 with the reason
    code, j, _ = c.call("/api/nl/command", {"text": "   "})
    assert code == 400
    code, j, _ = c.call("/api/nl/command", {"text": "move everything to", "backend": "offline"})
    assert code in (200, 422)
    if code == 422:
        assert j["error"].startswith("Sorry")


def test_nl_command_with_a_fake_model(app, monkeypatch):
    c, _, _ = app
    nl = web.engine("nl")
    asked = {}

    def fake_ask(system, payload, schema, name, backend):
        asked["backend"] = backend
        return {
            "kind": "move",
            "folder": "Finance",
            "senders": ["statements@securebank.com"],
            "always": True,
            "explanation": "File bank statements in Finance from now on.",
            "unsure": [],
            "_model": "fake-7b",
        }

    monkeypatch.setattr(nl, "_ask", fake_ask)
    r = c.ok("/api/nl/command", {"text": "always move bank statements to Finance", "backend": "local"})
    assert asked["backend"] == "local" and r["backend"] == "fake-7b" and "fake-7b" in r["backend_label"]
    assert r["kind"] == "rule" and r["rule"]["folder"] == "Finance"

    def broken(*a, **k):
        raise web.llm.LLMError("the model returned nonsense")

    monkeypatch.setattr(nl, "_ask", broken)
    code, j, _ = c.call("/api/nl/command", {"text": "archive all from deals@megastore.com", "backend": "local"})
    assert code == 422 and "nonsense" in j["error"]


def test_triage_queue_decide_undo_reset(app):
    c, acc, _ = app
    q = c.ok("/api/triage/queue?limit=40")
    assert q["queue"] and q["remaining"] >= len(q["queue"])
    first = q["queue"][0]
    for k in ("sender", "name", "count_in_inbox", "unread", "subjects", "suggestion", "options"):
        assert k in first
    assert first["gmail_url"].startswith("https://mail.google.com/")
    try:
        c.ok("/api/triage/decide", {"sender": first["sender"], "decision": "keep"})
        assert first["sender"] not in [x["sender"] for x in c.ok("/api/triage/queue?limit=40")["queue"]]
        c.ok("/api/triage/decide", {"sender": first["sender"], "decision": "undo"})  # Undo: back in the queue
        assert c.ok("/api/triage/queue?limit=40")["queue"][0]["sender"] == first["sender"]
        assert c.call("/api/triage/decide", {"sender": first["sender"], "decision": "explode"})[0] == 400
        assert c.call("/api/triage/decide", {"decision": "keep"})[0] == 400
        c.ok("/api/triage/decide", {"sender": first["sender"], "decision": "skip"})
        assert c.ok("/api/triage/reset", {})["reset"] is True
        assert c.ok("/api/triage/queue?limit=40")["queue"][0]["sender"] == first["sender"]
    finally:
        c.ok("/api/triage/reset", {})


def test_automation_with_fakes_only(app, monkeypatch):
    """Never installs anything: every automation call is a fake."""
    c, acc, _ = app
    mod = web.engine("automation")
    state = {"enabled": False, "schedule": None, "calls": []}

    def status(store=None, **kw):
        st = {"supported": True, "enabled": state["enabled"], "schedule": state["schedule"]}
        return {**st, "last_run": None, "last_result": None, "unit": "x.timer"}

    def enable(schedule="daily", time="07:30", account=None, **kw):
        state["calls"].append(("enable", schedule, time, account))
        state.update(enabled=True, schedule=f"every day at {time}")
        return status()

    def disable(**kw):
        state["calls"].append(("disable",))
        state.update(enabled=False, schedule=None)
        return status()

    def run(account=None, *, acct=None, tasks=None, progress=None):
        state["calls"].append(("run", acct.me))
        return {"ok": True, "summary": "synced (0 new); no old mail to tidy"}

    for name, fn in (("status", status), ("enable", enable), ("disable", disable), ("run", run)):
        monkeypatch.setattr(mod, name, fn)
    st = c.ok("/api/automation")
    assert st["enabled"] is False and st["demo"] is True
    code, j, _ = c.call("/api/automation", {"enabled": True, "time": "06:15"})
    assert code == 400 and "demo" in j["error"] and not state["calls"]  # the demo mailbox is never scheduled
    assert c.call("/api/automation", {"enabled": True, "time": "25:00", "allow_demo": True})[0] == 400
    st = c.ok("/api/automation", {"enabled": True, "time": "06:15", "allow_demo": True})
    assert st["enabled"] and st["time"] == "06:15" and state["calls"][-1] == ("enable", "daily", "06:15", acc.me)
    st = c.ok("/api/automation", {"enabled": False})
    assert not st["enabled"] and state["calls"][-1] == ("disable",)
    assert c.job("/api/automation/run", {})["ok"] is True and state["calls"][-1] == ("run", acc.me)


def test_undo_all_from_today(app):
    c, acc, _ = app
    for sender in ("updates@oldforum.net", "digest@medium-like.com"):
        p = c.ok("/api/plan", {"kind": "label", "label": "UndoToday", "target": {"senders": [sender]}})
        c.job("/api/apply", {"plan_id": p["plan_id"]})
    dry = c.ok("/api/history/undo_today", {"dry_run": True})
    assert dry["count"] >= 2 and dry["emails"] > 0
    ids = [a["id"] for a in dry["actions"]]
    assert ids == sorted(ids, reverse=True)  # newest first
    res = c.job("/api/history/undo_today", {})
    assert res["undone"] == dry["count"] and res["failed"] == []
    assert not any(a["undoable"] for a in c.ok("/api/history")["actions"] if a["id"] in ids)
    assert not _rows(acc, "SELECT id FROM messages WHERE labels LIKE ?", "% " + lid(acc, "UndoToday") + " %")
    assert c.call("/api/history/undo_today", {})[0] == 400  # nothing left


@pytest.mark.skipif(not BROWSER, reason="no Chromium-family browser found")
def test_suggestions_triage_and_command_bar_in_a_browser(app):
    c, acc, _ = app
    _delete_folders(c, "Browse")
    _ensure_folder(c, "Browse")
    p = c.ok("/api/plan", {"kind": "move", "target": {"domain": "megastore.com"}, "label": "Browse/MegaStore"})
    moved = c.job("/api/apply", {"plan_id": p["plan_id"]})
    proc, prof, b = _start_browser()
    try:
        b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=c.url + "/")
        b.wait("document.querySelectorAll('#wins .win').length > 2")
        b.wait("!document.querySelector('#ai-picks').classList.contains('hidden') && document.querySelector('#ai-picks .win-nums .v') !== null", 20)
        # Folders: click a folder's name, the panel opens with its numbers, senders and suggestions
        b.js("document.querySelector('.tabs button[data-tab=folders]').click()")
        b.wait("document.querySelector('#fd-tree [data-folder=\"Browse/MegaStore\"] .fd-name') !== null", 20)
        b.js("document.querySelector('#fd-tree [data-folder=\"Browse/MegaStore\"] .fd-name').click()")
        b.wait("document.querySelector('#fp-dlg').open && document.querySelectorAll('#fp-body .fp-senders li').length > 0", 20)
        assert b.js("document.querySelector('#fp-title').textContent") == "Browse/MegaStore"
        assert b.js("document.querySelectorAll('#fp-body .fp-cards .card').length") == 4
        assert "Move to sub-folder" in b.js("document.querySelector('#fp-body .fp-senders').textContent")
        _shots(b, "folder-panel", full=False)
        # a suggestion's Apply opens the usual preview over the panel
        if b.js("document.querySelectorAll('#fp-body .fp-sugg-go').length"):
            b.js(
                "[...document.querySelectorAll('#fp-body .sugg')].find(s => /unread|Archive/.test(s.textContent))"
                "?.querySelector('.fp-sugg-go')?.click(); 'ok'"
            )
            time.sleep(0.5)
            if b.js("document.querySelector('#dlg').open"):
                b.js("document.querySelector('#dlg-cancel').click()")
        b.js("document.querySelector('#fp-close').click()")
        b.wait("!document.querySelector('#fp-dlg').open", 5)
        # and from the ⋯ menu: Organize this folder
        b.js("document.querySelector('#fd-tree [data-folder=\"Browse\"] .more-btn').click()")
        b.js("[...document.querySelectorAll('.fd-menu button')].find(x => x.textContent.includes('Organize this folder')).click()")
        b.wait("document.querySelector('#fp-dlg').open && document.querySelector('#fp-title').textContent === 'Browse'", 10)
        b.wait("document.querySelector('#fp-body .fp-sub') !== null", 20)
        b.js("document.querySelector('#fp-body .fp-sub').click()")  # into the sub-folder, with Back
        b.wait(
            "document.querySelector('#fp-title').textContent === 'Browse/MegaStore'"
            " && !document.querySelector('#fp-back').classList.contains('hidden')",
            10,
        )
        b.js("document.querySelector('#fp-close').click()")
        # Rules: suggested rules on top, with source badges and one-click Set up
        b.js("document.querySelector('.tabs button[data-tab=rules]').click()")
        b.wait("document.querySelectorAll('#rs-list .sugg').length > 2", 20)
        assert "affects" in b.js("document.querySelector('#rs-list .sugg').textContent")
        assert "From your activity" in b.js("document.querySelector('#rs-list').textContent")
        _shots(b, "suggested-rules")
        # Senders: the one-click chips
        b.js("document.querySelector('.tabs button[data-tab=senders]').click()")
        b.wait("document.querySelectorAll('#senders-table .ss-chip').length > 2", 20)
        # Largest: hints and Trash all likely-safe
        b.js("document.querySelector('.tabs button[data-tab=largest]').click()")
        b.wait("document.querySelectorAll('#largest-table .lg-hint').length > 0", 20)
        if not b.js("document.querySelector('#lg-safe').classList.contains('hidden')"):
            b.js("document.querySelector('#lg-safe').click()")
            b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
            b.js("document.querySelector('#dlg-cancel').click()")
            b.wait("!document.querySelector('#dlg').open", 5)
        _shots(b, "largest-hints", full=False)
        # Triage: one card, keys decide, the inline confirm, Undo
        b.js("document.querySelector('.tabs button[data-tab=triage]').click()")
        b.wait("document.querySelector('#tg-card .tg-card') !== null", 20)
        assert b.js("document.querySelector('#tg-count').textContent").startswith("1 of")
        first = b.js("document.querySelector('#tg-card .tg-card').dataset.sender")
        key = "document.dispatchEvent(new KeyboardEvent('keydown', {key: '%s', bubbles: true})); 'ok'"
        b.js(key % "a")
        b.wait("document.querySelector('#tg-card .tg-confirm') !== null", 10)
        _shots(b, "triage")
        b.js(key % "Escape")
        b.wait("document.querySelector('#tg-card .tg-confirm') === null", 5)
        b.js(key % "k")
        b.wait("document.querySelector('#tg-count').textContent.startsWith('2 of')", 10)
        assert b.js("document.querySelector('#tg-card .tg-card').dataset.sender") != first
        b.js("document.querySelector('#tg-undo').click()")
        b.wait(f"document.querySelector('#tg-card .tg-card').dataset.sender === {json.dumps(first)}", 10)
        # the command bar: "/" opens it; the parsed command shows its explanation and a Preview
        b.js("document.querySelector('.tabs button[data-tab=wins]').click()")
        b.js(key % "/")
        b.wait("document.querySelector('#cmd-dlg').open", 5)
        b.js("{ const i = document.querySelector('#cmd-input'); i.value = 'archive emails from deals@megastore.com older than 30 days'; } 'ok'")
        b.js("document.querySelector('#cmd-input').dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); 'ok'")
        b.wait("document.querySelector('#cmd-go') !== null", 20)
        assert "Archive" in b.js("document.querySelector('#cmd-res .cmd-k').textContent")
        assert b.js("document.querySelector('#cmd-res .cmd-expl').textContent")
        _shots(b, "command", full=False)
        b.js("document.querySelector('#cmd-go').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        # Ctrl+K too; a sentence it can't use is answered kindly
        b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'k', ctrlKey: true, bubbles: true})); 'ok'")
        b.wait("document.querySelector('#cmd-dlg').open", 5)
        b.js("document.querySelector('#cmd-dlg').close()")
        # Filter: Describe it fills the builder
        b.js("document.querySelector('.tabs button[data-tab=filter]').click()")
        b.js("{ const i = document.querySelector('#fl-describe'); i.value = 'emails from megastore.com older than a year'; } 'ok'")
        b.js("document.querySelector('#fl-describe-go').click()")
        b.wait("document.querySelector('#fl-domain').value === 'megastore.com' && document.querySelector('#fl-older').value === '365'", 20)
        # Keep it tidy: the dialog shows the status; the demo can't be scheduled
        b.js("document.querySelector('#auto-btn').click()")
        b.wait("document.querySelector('#auto-dlg').open && document.querySelector('#auto-status dt') !== null", 10)
        assert b.js("document.querySelector('#auto-on').disabled") is True
        b.js("document.querySelector('#auto-dlg').close()")
        # History: Undo all from today asks first
        b.js("document.querySelector('.tabs button[data-tab=history]').click()")
        b.js("document.querySelector('#h-undo-today').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        b.js("document.querySelector('#dlg-cancel').click()")
        assert b.errors() == []
    finally:
        proc.terminate()
        shutil.rmtree(prof, ignore_errors=True)
        c.ok("/api/triage/reset", {})
        c.job("/api/undo", {"action_id": moved["action_id"]})
        _delete_folders(c, "Browse")


# ---------- details, Triage's new folder, commands that do things, the cloud flow; security ----------

EVIL = "evil@xss.example"
EVIL_NAME = '<img src=x onerror="window.__xss=1">'
EVIL_SUBJECT = "<script>window.__xss=2</script><img src=x onerror=window.__xss=3>"


def _add_evil(acc):
    """A sender whose name, subject and unsubscribe links are attacks: they must only ever show as text."""
    now = int(time.time())
    with acc.store.db() as db:
        for i in range(3):
            db.execute(
                "INSERT OR REPLACE INTO messages (id, thread_id, from_addr, from_name, domain, subject, snippet, date, size, labels,"
                " unsub_url, unsub_mailto, one_click) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"evilmsg{i}",
                    f"evilthr{i}",
                    EVIL,
                    EVIL_NAME,
                    "xss.example",
                    EVIL_SUBJECT,
                    EVIL_SUBJECT,
                    now - i * 86400,
                    1000,
                    " INBOX UNREAD ",
                    "javascript:window.__xss=4",
                    "data:text/html,<script>alert(1)</script>",
                    0,
                ),
            )


def _remove_evil(acc):
    with acc.store.db() as db:
        db.execute("DELETE FROM messages WHERE from_addr=?", (EVIL,))


def test_win_detail(app):
    c, acc, _ = app
    w = next(w for w in c.ok("/api/wins")["wins"] if w.get("senders") and w.get("action"))
    d = c.ok("/api/wins/detail?id=" + w["id"])
    assert d["senders"] and d["totals"]["emails"] >= 1 and d["totals"]["senders"] >= 1
    for s in d["senders"]:
        assert {"from_addr", "count", "unread", "opened_pct", "bytes", "first", "last", "unsubscribe", "sample_subjects", "in_folders"} <= set(s)
        assert s["gmail_url"].startswith("https://mail.google.com/")
        u = s["unsubscribe"]
        assert u is None or ((u["url"] is None or u["url"].startswith("https://")) and (u["mailto"] is None or u["mailto"].startswith("mailto:")))
    assert d["samples"] and all(m["gmail_url"].startswith("https://mail.google.com/") and m["thread_id"] for m in d["samples"])
    assert c.call("/api/wins/detail?id=no-such-win")[0] == 404
    assert c.call("/api/wins/detail")[0] == 400


def test_sender_detail_and_safe_links(app):
    c, acc, _ = app
    d = c.ok("/api/senders/detail?addr=news@techweekly.io")
    assert d["from_addr"] == "news@techweekly.io" and d["count"] >= 1 and d["samples"] and 0 <= d["opened_pct"] <= 100
    assert d["unsubscribe"]["mailto"].startswith("mailto:") and d["protected"] is False
    assert c.call("/api/senders/detail?addr=nobody@nowhere.example")[0] == 404
    assert c.call("/api/senders/detail")[0] == 400
    _add_evil(acc)
    try:
        e = c.ok("/api/senders/detail?addr=" + EVIL)
        assert e["unsubscribe"] is None  # javascript: and data: links never leave the server
        assert e["name"] == EVIL_NAME  # the text itself is untouched: the page shows it as text
        assert e["gmail_url"].startswith("https://mail.google.com/")
    finally:
        _remove_evil(acc)


def test_triage_new_folder(app):
    c, acc, _ = app
    rules_before = {r["id"] for r in c.ok("/api/rules")["rules"]}
    q = c.ok("/api/triage/queue?limit=40")["queue"]
    s = next(x for x in q if x["count_in_inbox"] >= 1)["sender"]
    n_inbox = len(_rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %' AND labels NOT LIKE '% STARRED %'", s))
    r = None
    try:
        assert c.call("/api/triage/new_folder", {"sender": s})[0] == 400
        assert c.call("/api/triage/new_folder", {"name": "X"})[0] == 400
        r = c.job("/api/triage/new_folder", {"sender": s, "name": "TriageTest/Box", "rule": True})
        assert r["folder"] == "TriageTest/Box" and r["changed"] >= 1 and r["changed"] <= n_inbox
        box = lid(acc, "TriageTest/Box")
        moved = _rows(acc, "SELECT labels FROM messages WHERE from_addr=? AND labels LIKE ?", s, f"% {box} %")
        assert len(moved) == r["changed"] and all(" INBOX " not in m["labels"] for m in moved)
        assert any(x["pattern"] == s for x in c.ok("/api/rules")["rules"])  # future mail is filed there too
        assert s not in [x["sender"] for x in c.ok("/api/triage/queue?limit=40")["queue"]]  # decided
    finally:
        if r and r.get("action_id"):
            c.job("/api/undo", {"action_id": r["action_id"]})
        _cleanup_rules(c, rules_before)
        _delete_folders(c, "TriageTest")
        c.ok("/api/triage/reset", {})


def _fake_steps(monkeypatch, nl):
    """nl.preview / nl.execute stand-ins: what the web layer does with them is under test here."""
    ran = []

    def preview(g, store, me, cmd, labels):
        return [
            {"kind": "create_folder", "summary": "Create the folder Zz/Test", "count": 0, "bytes": 0, "samples": [], "left_alone": {}},
            {
                "kind": "archive",
                "summary": "Archive mail from deals@megastore.com",
                "count": 12,
                "bytes": 3000,
                "samples": [{"id": "m1", "subject": "Deal"}],
                "left_alone": {"starred": 1},
            },
            {"kind": "unsubscribe", "summary": "Unsubscribe from news@techweekly.io", "senders": ["news@techweekly.io"], "count": None},
        ]

    def execute(g, store, me, cmd, labels, confirm=True):
        ran.append(cmd)
        return {
            "results": [
                {"kind": "create_folder", "ok": True, "summary": "Created Zz/Test"},
                {"kind": "archive", "ok": True, "summary": "Archived 12"},
            ],
            "undo_ids": [],
        }

    monkeypatch.setattr(nl, "preview", preview, raising=False)
    monkeypatch.setattr(nl, "execute", execute, raising=False)
    return ran


def test_nl_commands_run_only_by_server_side_id(app, monkeypatch):
    c, acc, srv = app
    nl = web.engine("nl")
    ran = _fake_steps(monkeypatch, nl)
    r = c.ok("/api/nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})
    assert r["cmd_id"] and r["text"] == "archive all from deals@megastore.com"
    # a page can't hand in a command of its own: only ids the server gave out work, and only after a preview
    assert c.call("/api/nl/execute", {"command": {"kind": "trash", "target": {"query": "in:anywhere"}}})[0] == 410
    assert c.call("/api/nl/execute", {"cmd_id": "0" * 16})[0] == 410
    assert c.call("/api/nl/preview", {"cmd_id": "nope"})[0] == 410
    assert c.call("/api/nl/execute", {"cmd_id": r["cmd_id"]})[0] == 400  # preview first
    pv = c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"], "command": {"kind": "trash"}})
    assert [s["kind"] for s in pv["steps"]] == ["create_folder", "archive", "unsubscribe"] and pv["total"] == 12
    links = pv["steps"][2]["links"]
    assert links[0]["sender"] == "news@techweekly.io" and links[0]["mailto"].startswith("mailto:")  # shown to click, never sent
    res = c.job("/api/nl/execute", {"cmd_id": r["cmd_id"]})
    assert [x["ok"] for x in res["results"]] == [True, True]
    assert ran[0]["kind"] == "archive" and ran[0]["target"] == r["target"]  # exactly what was parsed, not what was posted
    assert not any(k.startswith("_") for k in ran[0])
    assert c.call("/api/nl/execute", {"cmd_id": r["cmd_id"]})[0] == 410  # used up
    # expired ids are refused too
    r2 = c.ok("/api/nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})
    t, cmd = srv.app.cmds[r2["cmd_id"]]
    srv.app.cmds[r2["cmd_id"]] = (t - web.PLAN_TTL - 1, cmd)
    assert c.call("/api/nl/preview", {"cmd_id": r2["cmd_id"]})[0] == 410


def test_nl_steps_flag_dangerous_ones(app, monkeypatch):
    c, _, _ = app
    nl = web.engine("nl")
    monkeypatch.setattr(nl, "preview", lambda *a, **k: [{"kind": "delete_folder", "summary": "Delete Old", "count": 0}], raising=False)
    r = c.ok("/api/nl/command", {"text": "archive all from deals@megastore.com", "backend": "offline"})
    pv = c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"]})
    assert pv["danger"] is True and pv["steps"][0]["danger"] is True
    monkeypatch.setattr(nl, "preview", lambda *a, **k: [{"kind": "archive", "summary": "Archive lots", "count": web.BIG_STEP}], raising=False)
    assert c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"]})["danger"] is True


def test_new_endpoints_need_the_token_and_limits(app):
    c, _, _ = app
    for path, body in [
        ("/api/nl/preview", {"cmd_id": "x"}),
        ("/api/nl/execute", {"cmd_id": "x"}),
        ("/api/nl/command", {"text": "archive all"}),
        ("/api/triage/new_folder", {"sender": "a@b.c", "name": "X"}),
        ("/api/wins/detail?id=old-promotions", None),
        ("/api/senders/detail?addr=news@techweekly.io", None),
    ]:
        assert c.call(path, body, token=False)[0] == 403, path
        assert c.call(path, body, token="f" * 32)[0] == 403, path
        assert c.call(path, body, host="evil.example.com")[0] == 403, path
    code, j, _ = c.call("/api/nl/command", {"text": "archive " + "x" * (web.MAX_COMMAND + 1)})
    assert code == 413
    # a negative or nonsense Content-Length is refused, never read to the end of the stream
    for n in ("-1", "abc"):
        s = socket.create_connection(urlsplit_host(c.url))
        try:
            s.sendall(
                (
                    f"POST /api/nl/command HTTP/1.1\r\nHost: 127.0.0.1\r\nX-GC-Token: {c.token}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {n}\r\nConnection: close\r\n\r\n"
                ).encode()
            )
            s.settimeout(10)
            assert b" 400 " in s.recv(4096).split(b"\r\n")[0]
        finally:
            s.close()


def urlsplit_host(url):
    from urllib.parse import urlsplit

    u = urlsplit(url)
    return u.hostname, u.port


def test_ai_settings_show_what_the_server_fixes(app, tmp_path, monkeypatch):
    c, _, _ = app
    from gmail_cleaner import auth as gauth

    monkeypatch.setattr(gauth, "CONFIG_DIR", str(tmp_path))
    for k in ("LLM_CLOUD_KEY", "LLM_CLOUD_KEY_FILE", "LLM_CLOUD_URL", "LLM_CLOUD_MODEL", "LLM_BACKEND", "LLM_DEFAULT_BACKEND", "LLM_CLOUD_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    s = c.ok("/api/ai/settings")
    assert s["default_backend"] == "local" and s["locked_by_env"] == []
    c.ok("/api/ai/key", {"key": "gsk_testkey_abcd"})
    assert c.ok("/api/ai/settings")["default_backend"] == "local"  # saving a key never makes cloud the default
    monkeypatch.setenv("LLM_DEFAULT_BACKEND", "cloud")
    s = c.ok("/api/ai/settings")
    assert s["default_backend"] == "cloud" and "default_backend" in s["locked_by_env"]
    assert "gsk_testkey_abcd" not in json.dumps(s)


class FakeAI:
    """An OpenAI-compatible model on localhost: "OK" to a test, a command reading to anything with a JSON schema."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.seen = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send({"data": [{"id": "fake-cloud"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.seen.append({"auth": self.headers.get("Authorization"), "body": body})
                if "response_format" in body:
                    answer = {"kind": "archive", "senders": ["deals@megastore.com"], "explanation": "Archive the MegaStore deals.", "unsure": []}
                    return self._send({"choices": [{"message": {"content": json.dumps(answer)}}]})
                self._send({"choices": [{"message": {"content": "OK"}}]})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.mark.skipif(not BROWSER, reason="no Chromium-family browser found")
def test_details_triage_folder_steps_and_cloud_in_a_browser(app, tmp_path, monkeypatch):
    c, acc, _ = app
    from gmail_cleaner import auth as gauth

    monkeypatch.setattr(gauth, "CONFIG_DIR", str(tmp_path))  # never the user's own AI settings
    for k in ("LLM_CLOUD_KEY", "LLM_CLOUD_KEY_FILE", "LLM_CLOUD_URL", "LLM_CLOUD_MODEL", "LLM_BACKEND", "LLM_DEFAULT_BACKEND", "LLM_CLOUD_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    nl = web.engine("nl")
    _fake_steps(monkeypatch, nl)
    real_parse = nl.parse_command

    def parse(text, labels, backend=None, **kw):
        if text.startswith("Make a Shopping folder"):
            return {
                "kind": "plan",
                "steps": [
                    {"kind": "create_folder", "label": "Shopping"},
                    {"kind": "move", "target": {"senders": ["deals@megastore.com"]}, "label": "Shopping"},
                ],
                "target": None,
                "label": None,
                "source": None,
                "rule": None,
                "explanation": "Make Shopping, then move MegaStore there.",
                "unsure": [],
                "via": "offline",
            }
        return real_parse(text, labels, backend, **kw)

    monkeypatch.setattr(nl, "parse_command", parse)
    fake = FakeAI()
    rules_before = {r["id"] for r in c.ok("/api/rules")["rules"]}
    key = "gsk_browser_secret_9876"
    _add_evil(acc)
    proc, prof, b = _start_browser()
    try:
        b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=c.url + "/")
        b.wait("document.querySelectorAll('#wins .win .win-details').length > 0")
        # Quick wins: Details opens the drawer with every sender, unsubscribe links, a sample and what's left alone
        b.js("[...document.querySelectorAll('#wins .win')].find(w => w.querySelector('.win-toggle'))?.querySelector('.win-details').click(); 'ok'")
        b.wait("document.querySelector('#wd-dlg').open && document.querySelectorAll('#wd-body .wd-row').length > 0", 20)
        assert b.js("document.querySelectorAll('#wd-body .fp-cards .card').length") == 4
        assert "All" in b.js("document.querySelector('#wd-sel').textContent")
        b.js("document.querySelector('#wd-body .wd-row input[type=checkbox]').click(); 'ok'")
        assert " of " in b.js("document.querySelector('#wd-sel').textContent")
        b.js("document.querySelector('#wd-body .wd-more').click(); 'ok'")
        b.wait("document.querySelector('#wd-body tr.detail .sd') !== null", 20)
        assert all(
            href.startswith(("https://", "http://", "mailto:"))
            for href in b.js("[...document.querySelectorAll('#wd-body a')].map(a => a.getAttribute('href'))")
        )
        assert b.js("[...document.querySelectorAll('#wd-body a[target=_blank]')].every(a => a.rel === 'noopener noreferrer')")
        _shots(b, "win-detail", full=False)
        b.js("document.querySelector('#wd-go').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        # Senders: the caret opens the sender's whole story
        b.js("document.querySelector('.tabs button[data-tab=senders]').click()")
        b.wait("document.querySelectorAll('#senders-table .row-caret').length > 2", 20)
        b.js("document.querySelector('#senders-table tr[data-addr=\"news@techweekly.io\"] .row-caret').click(); 'ok'")
        b.wait("document.querySelector('#senders-table tr.detail .sd .sd-kpis') !== null", 20)
        _shots(b, "sender-detail", full=False)
        # Triage: N makes a folder (any name, nested), with "file future mail here too"
        b.js("document.querySelector('.tabs button[data-tab=triage]').click()")
        b.wait("document.querySelector('#tg-card .tg-card') !== null", 20)
        assert b.js("!!document.querySelector('#tg-card .tg-btn[data-key=new]')")
        b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'n', bubbles: true})); 'ok'")
        b.wait("document.querySelector('#tg-folder') !== null && document.querySelector('#tg-rule').checked", 10)
        sender = b.js("document.querySelector('#tg-card .tg-card').dataset.sender")
        b.js("{ const i = document.querySelector('#tg-folder'); i.value = 'TriageUI/Box'; } 'ok'")
        b.js("document.querySelector('#tg-form-go').click()")
        b.wait("document.querySelector('#tg-ok') !== null && document.querySelector('#tg-ok').textContent.includes('Create')", 10)
        _shots(b, "triage-new-folder", full=False)
        b.js("document.querySelector('#tg-ok').click()")
        b.wait("document.querySelector('#tg-count').textContent.startsWith('2 of')", 10)
        b.wait(
            "[...document.querySelectorAll('#folder-list option')].some(o => o.value === 'TriageUI/Box')",
            20,
        )
        assert any(r["pattern"] == sender and r["folder"] == "TriageUI/Box" for r in c.ok("/api/rules")["rules"])
        # Move: the confirm lets you pick any folder, not only the suggested one
        b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'm', bubbles: true})); 'ok'")
        b.wait("document.querySelector('#tg-ok, #tg-folder') !== null", 10)
        if b.js("!!document.querySelector('#tg-change')"):
            b.js("document.querySelector('#tg-change').click()")
        b.wait("document.querySelector('#tg-folder') !== null && document.querySelector('#tg-folder').getAttribute('list') === 'folder-list'", 10)
        b.js("document.querySelector('#tg-folder').dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); 'ok'")
        # the command bar: several steps previewed with numbers, one Do it, results
        b.js("document.querySelector('.tabs button[data-tab=wins]').click()")
        b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: '/', bubbles: true})); 'ok'")
        b.wait("document.querySelector('#cmd-dlg').open && document.querySelectorAll('#cmd-res .cmd-chip').length === 4", 5)
        b.js("[...document.querySelectorAll('#cmd-res .cmd-chip')].find(x => x.textContent.startsWith('Make a Shopping')).click()")
        b.wait("document.querySelectorAll('#cmd-res .cmd-step').length === 3 && document.querySelector('#cmd-do') !== null", 20)
        assert "12 emails" in b.js("document.querySelector('#cmd-res').textContent")
        assert b.js("!!document.querySelector('#cmd-res .cmd-unsub a[href^=\"mailto:\"]')")
        _shots(b, "command-steps", full=False)
        b.js("document.querySelector('#cmd-do').click()")
        b.wait("document.querySelector('#cmd-res .cmd-done') !== null", 20)
        assert "Done: 2 of 2 steps" in b.js("document.querySelector('#cmd-res .cmd-k').textContent")
        _shots(b, "command-results", full=False)
        b.js("document.querySelector('#cmd-dlg').close()")
        # XSS: names, subjects, snippets and links from mail are only ever text, in every new panel
        b.js(
            f"document.body.append(senderDetailBox({json.dumps(EVIL)}));"
            f"document.body.append(stepCard({{kind: 'unsubscribe', summary: {json.dumps(EVIL_NAME)}, samples: [{json.dumps(EVIL_SUBJECT)}],"
            f" links: [{{sender: {json.dumps(EVIL)}, url: 'javascript:window.__xss=5', mailto: 'data:text/html,x'}}]}}, 0)); 'ok'"
        )
        b.wait(f"document.querySelector('[data-sd={json.dumps(EVIL)}] .sd-kpis') !== null", 20)
        b.js("document.querySelector('.tabs button[data-tab=senders]').click()")
        b.js("{ const i = document.querySelector('#f-search'); i.value = 'xss.example'; i.dispatchEvent(new Event('input', {bubbles: true})); } 'ok'")
        b.wait(f"document.querySelector('#senders-table tr[data-addr={json.dumps(EVIL)}]') !== null", 20)
        b.js(f"document.querySelector('#senders-table tr[data-addr={json.dumps(EVIL)}] .row-caret').click(); 'ok'")
        b.wait("document.querySelector('#senders-table tr.detail .sd') !== null", 20)
        time.sleep(0.5)
        assert b.js("window.__xss === undefined")
        assert b.js("document.querySelectorAll('img[src=x], script:not([src])').length") == 0
        assert b.js("[...document.querySelectorAll('a')].every(a => !/^\\s*(javascript|data|vbscript):/i.test(a.getAttribute('href') || ''))")
        assert EVIL_NAME in b.js("document.body.textContent")
        # Cloud AI: Local is the default; cloud is chosen explicitly: Cloud, key, Test, Make default, Save
        b.js("document.querySelector('#ai-settings-btn').click()")
        b.wait("document.querySelector('#ai-dlg').open && document.querySelector('#ai-default button.on') !== null", 10)
        assert b.js("document.querySelector('#ai-default button.on').dataset.b") == "local"
        b.js("{ const p = document.querySelector('#ai-c-provider'); p.value = 'custom'; p.dispatchEvent(new Event('change')); } 'ok'")
        b.js(f"document.querySelector('#ai-c-url').value = {json.dumps(fake.url)}; document.querySelector('#ai-c-model').value = 'fake-cloud'; 'ok'")
        b.js(f"document.querySelector('#ai-c-key').value = {json.dumps(key)}; 'ok'")
        b.js("document.querySelector('#ai-c-key').dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true, cancelable: true})); 'ok'")
        b.wait("document.querySelector('#ai-c-keybox code') !== null", 10)  # saved: only the hint shows
        assert b.js("document.querySelector('#ai-dlg').open")  # Enter saved the key; it didn't close the dialog
        s = c.ok("/api/ai/settings")
        assert s["cloud"]["key_set"] and s["default_backend"] == "local"  # a key alone never makes cloud the default
        b.js("document.querySelector('#ai-c-test').click()")
        b.wait("document.querySelector('#ai-c-res').classList.contains('res-ok')", 20)
        assert c.ok("/api/ai/settings")["default_backend"] == "local"  # testing doesn't either
        assert fake.seen and fake.seen[-1]["auth"] == "Bearer " + key
        assert b.js("!!document.querySelector('#ai-make-default')")
        _shots(b, "ai-cloud", full=False)
        assert key not in b.js("document.documentElement.outerHTML")  # write-only
        b.js("document.querySelector('#ai-dlg').close()")
        # cloud for one tab, without making it the default
        b.wait("document.querySelector('#ai-backend button[data-b=cloud]').getAttribute('aria-disabled') === 'false'", 10)
        b.js("document.querySelector('#ai-backend button[data-b=cloud]').click()")
        assert b.js("document.querySelector('#ai-backend button[data-b=cloud]').classList.contains('on')")
        assert c.ok("/api/ai/settings")["default_backend"] == "local"
        n = len(fake.seen)
        b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'k', ctrlKey: true, bubbles: true})); 'ok'")
        b.wait("document.querySelector('#cmd-dlg').open", 5)
        b.js("{ const i = document.querySelector('#cmd-input'); i.value = 'archive the megastore deals'; } 'ok'")
        b.js("document.querySelector('#cmd-input').dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true})); 'ok'")
        b.wait("document.querySelector('#dlg').open", 10)  # sending to the cloud is asked first
        b.js("document.querySelector('#dlg-ok').click()")
        b.wait("document.querySelector('#cmd-go') !== null", 20)
        assert len(fake.seen) > n and fake.seen[-1]["auth"] == "Bearer " + key and "response_format" in fake.seen[-1]["body"]
        b.js("document.querySelector('#cmd-dlg').close()")
        assert c.ok("/api/ai/settings")["default_backend"] == "local"
        # Make cloud the default: only when asked, and kept with Save
        b.js("document.querySelector('#ai-settings-btn').click()")
        b.wait("document.querySelector('#ai-dlg').open", 10)
        b.js("document.querySelector('#ai-c-test').click()")
        b.wait("document.querySelector('#ai-make-default') !== null", 20)
        b.js("document.querySelector('#ai-make-default').click()")
        assert b.js("document.querySelector('#ai-default button.on').dataset.b") == "cloud"
        b.js("document.querySelector('#ai-save').click()")
        b.wait("!document.querySelector('#ai-dlg').open", 10)
        assert c.ok("/api/ai/settings")["default_backend"] == "cloud"
        # a hosted copy fixes the default: shown read-only, "set by the server"
        monkeypatch.setenv("LLM_DEFAULT_BACKEND", "cloud")
        b.js("document.querySelector('#ai-settings-btn').click()")
        b.wait("document.querySelector('#ai-dlg').open && document.querySelector('#ai-default button').disabled", 10)
        assert "Set by the server" in b.js("document.querySelector('#ai-default-note').textContent")
        b.js("document.querySelector('#ai-dlg').close()")
        assert b.errors() == []
    finally:
        proc.terminate()
        shutil.rmtree(prof, ignore_errors=True)
        fake.close()
        _remove_evil(acc)
        for a in c.ok("/api/history")["actions"]:
            if a["kind"] == "move" and "TriageUI" in (a.get("detail") or "") and a.get("undoable"):
                c.job("/api/undo", {"action_id": a["id"]})
        _cleanup_rules(c, rules_before)
        _delete_folders(c, "TriageUI")
        c.ok("/api/triage/reset", {})


def test_nl_commands_with_the_real_engine(app):
    """Plain-English commands that do things, end to end with nl's own parser, preview and execute (no AI model)."""
    c, acc, _ = app
    nl = web.engine("nl")
    if not hasattr(nl, "execute"):
        pytest.skip("nl.execute isn't in this version")
    try:
        r = c.ok("/api/nl/command", {"text": "create folder ZzReal", "backend": "offline"})
        assert r["kind"] == "create_folder" and r["cmd_id"]
        pv = c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"]})
        assert pv["steps"][0]["kind"] == "create_folder" and pv["danger"] is False
        res = c.job("/api/nl/execute", {"cmd_id": r["cmd_id"]})
        assert res["results"][0]["ok"] is True
        assert any(f["name"] == "ZzReal" for f in c.ok("/api/folders/manage")["folders"])
        # a mail change: counted in the preview, done once, and undoable
        r = c.ok("/api/nl/command", {"text": "star mail from news@techweekly.io", "backend": "offline"})
        pv = c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"]})
        n = pv["steps"][0]["count"]
        assert n >= 1 and pv["total"] == n
        res = c.job("/api/nl/execute", {"cmd_id": r["cmd_id"]})
        assert res["results"][0]["ok"] and res["undo_ids"]
        starred = _rows(acc, "SELECT id FROM messages WHERE from_addr='news@techweekly.io' AND labels LIKE '% STARRED %'")
        assert len(starred) >= n
        for aid in reversed(res["undo_ids"]):
            c.job("/api/undo", {"action_id": aid})
        assert len(_rows(acc, "SELECT id FROM messages WHERE from_addr='news@techweekly.io' AND labels LIKE '% STARRED %'")) < len(starred)
        assert c.call("/api/nl/execute", {"cmd_id": r["cmd_id"]})[0] == 410  # single use
        # unsubscribe only shows links: nothing is sent
        r = c.ok("/api/nl/command", {"text": "unsubscribe from news@techweekly.io", "backend": "offline"})
        pv = c.ok("/api/nl/preview", {"cmd_id": r["cmd_id"]})
        links = pv["steps"][0]["links"]
        assert links and all((x["url"] or "").startswith("https://") or (x["mailto"] or "").startswith("mailto:") for x in links)
    finally:
        _delete_folders(c, "ZzReal")


# ---------- Triage: several actions at once; starred / important brought in; star, importance and labels everywhere ----------


def test_triage_combo_api(app):
    c, acc, _ = app
    s = "deals@megastore.com"
    inbox = _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %'", s)
    assert inbox
    try:
        assert c.call("/api/triage/preview", {"sender": s, "actions": ["trash", {"kind": "move", "label": "X"}]})[0] == 400
        assert c.call("/api/triage/preview", {"sender": s, "actions": []})[0] == 400
        assert c.call("/api/triage/preview", {"actions": ["read"]})[0] == 400
        assert c.call("/api/triage/combo", {"sender": s, "actions": ["read", "unread"]})[0] == 400
        pv = c.ok("/api/triage/preview", {"sender": s, "actions": ["trash", "unsubscribe", "read"]})
        assert [x["kind"] for x in pv["steps"]] == ["unsubscribe", "read", "trash"] and pv["unsubscribe"]["one_click"]
        assert pv["steps"][2]["count"] == len(inbox)
        r = c.job("/api/triage/combo", {"sender": s, "actions": ["trash", "unsubscribe", "read"]})
        assert r["ok"] and r["unsubscribe"]["method"] == "one-click" and len(r["action_ids"]) == 2
        assert not _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %'", s)
        assert s not in [x["sender"] for x in c.ok("/api/triage/queue?limit=40")["queue"]]
        assert c.call("/api/triage/combo_undo", {"action_ids": ["x"]})[0] == 400
        u = c.job("/api/triage/combo_undo", {"action_ids": r["action_ids"], "sender": s})
        assert sorted(u["undone"]) == sorted(r["action_ids"])
        assert len(_rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %'", s)) == len(inbox)
    finally:
        c.ok("/api/triage/reset", {})


def test_triage_includes_starred_on_request_and_new_endpoints_need_the_token(app):
    c, acc, _ = app
    friend = "alex.morgan@gmail.com"
    starred = _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %' AND labels LIKE '% STARRED %'", friend)
    total = _rows(acc, "SELECT id FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %'", friend)
    assert starred
    q = {x["sender"]: x for x in c.ok("/api/triage/queue?limit=40")["queue"]}
    if friend in q:
        assert q[friend]["held"]["starred_in_inbox"] == len(starred)
    move = [{"kind": "move", "label": "TriageStar"}]
    assert c.ok("/api/triage/preview", {"sender": friend, "actions": move})["left_alone"]["starred"] == len(starred)
    assert c.ok("/api/triage/preview", {"sender": friend, "actions": move, "include": ["starred"]})["steps"][0]["count"] == len(total)
    assert c.call("/api/triage/preview", {"sender": friend, "actions": move, "include": ["everything"]})[0] == 400
    for path, body in [
        ("/api/triage/preview", {"sender": friend, "actions": ["read"]}),
        ("/api/triage/combo", {"sender": friend, "actions": ["read"]}),
        ("/api/triage/combo_undo", {"action_ids": [1]}),
    ]:
        assert c.call(path, body, token=False)[0] == 403, path
        assert c.call(path, body, token="f" * 32)[0] == 403, path
        assert c.call(path, body, host="evil.example.com")[0] == 403, path


def test_important_and_label_actions_through_plan(app):
    c, acc, srv = app
    s = "orders@shopfast.com"
    ids = [r["id"] for r in _rows(acc, "SELECT id FROM messages WHERE from_addr=? LIMIT 4", s)]
    done = []
    try:
        p = c.ok("/api/plan", {"kind": "important", "target": {"ids": ids}})
        assert p["count"] == len(ids)
        done.append(c.job("/api/apply", {"plan_id": p["plan_id"]})["action_id"])
        assert all(" IMPORTANT " in r["labels"] for r in _rows(acc, f"SELECT labels FROM messages WHERE id IN ({','.join('?' * len(ids))})", *ids))
        p = c.ok("/api/plan", {"kind": "label", "target": {"ids": ids}, "label": "WebTagged"})
        done.append(c.job("/api/apply", {"plan_id": p["plan_id"]})["action_id"])
        assert c.call("/api/plan", {"kind": "unlabel", "target": {"ids": ids}, "label": "Nope Nope"})[0] == 400
        assert c.call("/api/plan", {"kind": "unlabel", "target": {"ids": ids}, "label": "inbox"})[0] == 400
        p = c.ok("/api/plan", {"kind": "unlabel", "target": {"ids": ids[:2]}, "label": "WebTagged"})
        assert p["count"] == 2
        done.append(c.job("/api/apply", {"plan_id": p["plan_id"]})["action_id"])
        tagged = lid(acc, "WebTagged")
        assert len(_rows(acc, "SELECT id FROM messages WHERE labels LIKE ?", f"% {tagged} %")) == len(ids) - 2
        p = c.ok("/api/plan", {"kind": "unimportant", "target": {"ids": ids}})
        done.append(c.job("/api/apply", {"plan_id": p["plan_id"]})["action_id"])
        assert any(h["kind"] == "unlabel" for h in c.ok("/api/history")["actions"])
    finally:
        for aid in reversed(done):
            c.job("/api/undo", {"action_id": aid})
        _delete_folders(c, "WebTagged")


def test_triage_combo_and_filter_star_in_a_browser(app):
    c, acc, _ = app
    proc, prof, b = _start_browser()
    try:
        b.send("Emulation.setDeviceMetricsOverride", width=1400, height=900, deviceScaleFactor=1, mobile=False)
        b.send("Page.navigate", url=c.url + "/")
        b.wait("document.querySelectorAll('#wins .win').length > 2")
        b.js("document.querySelector('.tabs button[data-tab=triage]').click()")
        b.wait("document.querySelector('#tg-card .tg-card') !== null && document.querySelectorAll('#tg-combo .tg-chip').length > 4", 20)
        key = "document.dispatchEvent(new KeyboardEvent('keydown', {key: '%s', shiftKey: %s, bubbles: true})); 'ok'"
        # Shift+R and Shift+T: mark read + trash, both chips on; Shift+M turns trash off (they contradict)
        b.js(key % ("R", "true"))
        b.js(key % ("T", "true"))
        assert b.js("[...document.querySelectorAll('#tg-combo .tg-chip.on')].map(x => x.dataset.combo).join(',')") == "read,trash"
        b.js(key % ("M", "true"))
        on = b.js("[...document.querySelectorAll('#tg-combo .tg-chip.on')].map(x => x.dataset.combo).sort().join(',')")
        assert on == "move,read", on
        b.js("{ const i = document.querySelector('#tg-cl-move'); i.value = 'TriageCombo/Box'; i.dispatchEvent(new Event('input')); } 'ok'")
        b.js("document.querySelector('#tg-do-all').click()")
        b.wait("document.querySelector('#tg-card .tg-combo-confirm') !== null", 15)
        assert "2 steps" in b.js("document.querySelector('#tg-card .tg-combo-confirm').textContent")
        _shots(b, "triage-combo")
        b.js(key % ("Escape", "false"))
        b.wait("document.querySelector('#tg-card .tg-combo-confirm') === null", 5)
        # the include toggles show when the sender has starred or important mail
        assert b.js("document.querySelector('#tg-combo') !== null")
        # Filter: pick two emails, then Star from the bulk bar's menu: the usual preview
        b.js("document.querySelector('.tabs button[data-tab=filter]').click()")
        b.js("const i = document.querySelector('#fl-domain'); i.value = 'megastore.com'; i.dispatchEvent(new Event('input')); 'ok'")
        b.wait("document.querySelectorAll('#filter-table tbody tr').length > 1", 10)
        b.js("document.querySelectorAll('#filter-table tbody input[type=checkbox]')[0].click()")
        b.js("document.querySelectorAll('#filter-table tbody input[type=checkbox]')[1].click()")
        b.js("document.querySelector('#bulk-more').click()")
        b.wait("document.querySelector('#bulk-more-wrap .tag-menu') !== null", 5)
        _shots(b, "bulk-tags-menu", full=False)
        b.js("[...document.querySelectorAll('#bulk-more-wrap .tag-menu button')].find(x => x.textContent === 'Star').click()")
        b.wait("document.querySelector('#dlg').open && document.querySelector('#dlg .plan-count') !== null", 10)
        assert "star" in b.js("document.querySelector('#dlg .plan-desc').textContent")
        b.js("document.querySelector('#dlg-cancel').click()")
        b.wait("!document.querySelector('#dlg').open", 5)
        # Senders rows have the same menu
        b.js("document.querySelector('.tabs button[data-tab=senders]').click()")
        b.wait("document.querySelectorAll('#senders-table .row-actions .more-btn').length > 2", 10)
        assert b.errors() == []
    finally:
        proc.terminate()
        shutil.rmtree(prof, ignore_errors=True)
        c.ok("/api/triage/reset", {})
