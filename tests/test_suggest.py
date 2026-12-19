"""Suggestions with one-click set-up: rules from activity (and an AI model), the folder panel, senders, largest."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gmail_cleaner import actions, fake, organize, suggest
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)

DAY = 86400
RULE_KEYS = {"match", "pattern", "folder", "skip_inbox", "mark_read", "retention_days", "retention_action"}


def names(mb):
    return {lab["id"]: lab["name"] for lab in mb.labels.values()}


def lid_of(mb, name):
    return next(lab["id"] for lab in mb.labels.values() if lab["name"] == name)


def file_some(g, store, sender, folder, n):
    ids = store.message_ids(sender)[:n]
    actions.apply(g, store, actions.Plan("label", [sender], ids, {"starred": 0, "important": 0}, {}, folder))
    return ids


def by_sender(sugg):
    out = {}
    for s in sugg:
        out[s["rule"]["pattern"]] = s
    return out


def plan_of(store, action):
    """What the web app's plan endpoint does with a suggestion's action."""
    t, kw = action["target"], {"label": action.get("label"), "source": action.get("source") or "INBOX"}
    if "filter" in t:
        return actions.plan_filter(store, fake.ME, action["kind"], t["filter"], **kw)
    if "ids" in t:
        return actions.plan_ids(store, action["kind"], t["ids"], **kw)
    return actions.plan(store, action["kind"], t["senders"], **kw)


# ---------- rule suggestions from activity ----------


def test_shape_ranking_and_one_per_sender(env):  # noqa: F811
    mb, g, store = env
    sugg = suggest.rule_suggestions(store, fake.ME, names(mb))
    assert sugg and len(sugg) <= 20
    for s in sugg:
        assert {"id", "title", "why", "source", "confidence", "affects", "rule"} <= set(s)
        assert set(s["rule"]) == RULE_KEYS and s["source"] in ("activity", "ai", "rules-of-thumb")
        assert set(s["affects"]) == {"existing", "bytes"}
    order = [suggest.CONF[s["confidence"]] for s in sugg]
    assert order == sorted(order)
    patterns = [s["rule"]["pattern"] for s in sugg]
    assert len(patterns) == len(set(patterns))
    assert [s["id"] for s in suggest.rule_suggestions(store, fake.ME, names(mb))] == [s["id"] for s in sugg]  # stable ids


def test_category_signals(env):  # noqa: F811
    mb, g, store = env
    s = by_sender(suggest.rule_suggestions(store, fake.ME, names(mb), limit=50))
    # mail you never open: skip the inbox, mark read, trash promotions after 30 days
    shop = s["deals@megastore.com"]
    assert shop["source"] == "activity" and shop["confidence"] == "high"
    r = shop["rule"]
    assert (r["folder"], r["skip_inbox"], r["mark_read"], r["retention_days"], r["retention_action"]) == ("Shopping", True, True, 30, "trash")
    assert "opened" in shop["why"]
    # notifications: their own folder, out of the inbox, archived after 90 days
    gh = s["notifications@github.com"]["rule"]
    assert (gh["folder"], gh["skip_inbox"], gh["retention_days"], gh["retention_action"]) == ("Notifications/GitHub", True, 90, "archive")
    # receipts and finance: filed, never cleaned on a schedule
    assert s["orders@shopfast.com"]["rule"]["folder"] == "Receipts"
    for addr in ("statements@securebank.com", "ecas@cdslstatement.com"):  # cdsl is unread and a list: still finance
        assert s[addr]["rule"]["folder"] == "Finance" and s[addr]["rule"]["retention_days"] is None
    # a newsletter you read: labelled, stays in the inbox
    news = s["hello@designletter.co"]["rule"]
    assert news["folder"] == "Newsletters" and news["skip_inbox"] is False
    # people, starred and security senders get no rule
    for addr in ("alex.morgan@gmail.com", "priya.sharma@example.org", "no-reply@accounts.google.com", "no-reply@accounts.cloud.com"):
        assert addr not in s


def test_past_filing_becomes_a_rule(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "promo@fashionhub.com", "Deals", 12)
    s = by_sender(suggest.rule_suggestions(store, fake.ME, names(mb), limit=50))["promo@fashionhub.com"]
    assert s["source"] == "activity" and s["rule"]["folder"] == "Deals"
    assert s["title"].startswith("Keep filing") and "12 of their 180" in s["why"]
    assert s["affects"]["existing"] == 180 - 12


def test_past_archiving_becomes_a_rule(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "archive", ["orders@shopfast.com"]))
    s = by_sender(suggest.rule_suggestions(store, fake.ME, names(mb), limit=50))["orders@shopfast.com"]
    assert s["source"] == "activity" and s["rule"]["folder"] is None and s["rule"]["skip_inbox"] is True
    assert "archived 45" in s["why"]


def test_one_domain_rule_for_several_addresses(env):  # noqa: F811
    mb, g, store = env
    with store.db() as c:  # a second MegaStore address that behaves the same
        c.execute(
            "INSERT INTO messages SELECT id || 'b', thread_id, 'sale@megastore.com', from_name, domain, subject, snippet, date, size, labels, "
            "unsub_url, unsub_mailto, one_click FROM messages WHERE from_addr = 'deals@megastore.com'"
        )
    sugg = suggest.rule_suggestions(store, fake.ME, names(mb), limit=50)
    dom = [s for s in sugg if s["rule"]["match"] == "domain"]
    assert len(dom) == 1 and dom[0]["rule"]["pattern"] == "megastore.com" and dom[0]["rule"]["folder"] == "Shopping"
    assert sorted(dom[0]["senders"]) == ["deals@megastore.com", "sale@megastore.com"]
    assert dom[0]["affects"]["existing"] == 2 * 260
    assert not any(s["rule"]["pattern"] in ("deals@megastore.com", "sale@megastore.com") for s in sugg)


def test_exclusions(env):  # noqa: F811
    mb, g, store = env
    organize.add_rule(g, store, "sender", "deals@megastore.com", "Shopping", apply_now=False)
    organize.add_rule(g, store, "domain", "github.com", "Dev", apply_now=False)
    store.protect("promo@fashionhub.com")
    s = by_sender(suggest.rule_suggestions(store, fake.ME, names(mb), limit=50))
    assert not {"deals@megastore.com", "notifications@github.com", "promo@fashionhub.com"} & set(s)
    assert "offers@travelnow.com" in s


def test_rule_dicts_are_accepted_by_add_rule(env):  # noqa: F811
    mb, g, store = env
    sugg = suggest.rule_suggestions(store, fake.ME, names(mb), limit=50)
    for s in sugg:
        r = organize.add_rule(g, store, **s["rule"], apply_now=False)
        assert r["rule_id"] and r["filter_id"]
    assert len(store.rules()) == len(sugg)
    assert suggest.rule_suggestions(store, fake.ME, names(mb)) == []  # everyone has a rule now


def test_apply_rule_suggestion_creates_the_rule_and_a_filter(env):  # noqa: F811
    mb, g, store = env
    s = by_sender(suggest.rule_suggestions(store, fake.ME, names(mb), limit=50))["notifications@github.com"]
    before = len(mb.filters)
    r = suggest.apply_rule_suggestion(g, store, s)
    assert r["rule_id"] and len(mb.filters) == before + 1
    f = mb.filters[r["filter_id"]]
    assert f["criteria"]["from"] == "notifications@github.com" and "INBOX" in f["action"]["removeLabelIds"]
    rule = store.rules()[-1]
    assert (rule["pattern"], rule["folder"], rule["retention_days"]) == ("notifications@github.com", "Notifications/GitHub", 90)
    assert r["applied"]["changed"] == 300
    with pytest.raises(suggest.SuggestError, match="already has a rule"):  # checked again: a second click does nothing
        suggest.apply_rule_suggestion(g, store, s)


def test_apply_rechecks_the_suggestion(env):  # noqa: F811
    mb, g, store = env
    bad = [
        {"match": "sender", "pattern": "statements@securebank.com", "folder": "Finance", "retention_days": 30, "retention_action": "trash"},
        {"match": "sender", "pattern": "nobody@nowhere.example", "folder": "X"},
        {"match": "sender", "pattern": "alex.morgan@gmail.com", "folder": "Friends"},
        {"match": "sender", "pattern": "deals@megastore.com", "folder": "INBOX"},
        {"match": "domain", "pattern": "gmail.com", "folder": "Friends"},
        {"match": "query", "pattern": "from:x", "folder": "X"},
    ]
    for rule in bad:
        with pytest.raises(organize.OrganizeError):
            suggest.apply_rule_suggestion(g, store, {"rule": rule})
    assert store.rules() == [] and mb.filters == {}


# ---------- the AI's proposals ----------


class FakeRulesAI:
    """An OpenAI-compatible server answering every chat request with `answer` (a list of proposed rules)."""

    def __init__(self, answer):
        self.answer, self.seen = answer, []
        ai = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                ai.seen.append(body)
                data = json.dumps({"choices": [{"message": {"content": json.dumps({"rules": ai.answer})}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def proposal(pattern, folder, match="sender", skip=True, read=False, days=0, action="none"):
    return {
        "match": match,
        "pattern": pattern,
        "folder": folder,
        "skip_inbox": skip,
        "mark_read": read,
        "retention_days": days,
        "retention_action": action,
        "why": f"proposed for {pattern}",
    }


def test_ai_proposals_validated_and_merged(env, monkeypatch):  # noqa: F811
    mb, g, store = env
    ai = FakeRulesAI(
        [
            proposal("github.com", "Dev/GitHub", match="domain", read=True),  # valid: replaces a rule of thumb
            proposal("deals@megastore.com", "Promos"),  # clashes with what you do (activity): dropped
            proposal("nobody@unknown.example", "Junk"),  # unknown sender
            proposal("statements@securebank.com", "Bank", days=30, action="trash"),  # retention on finance
            proposal("alex.morgan@gmail.com", "Friends"),  # a person
            proposal("noreply@social.app", "INBOX/x"),  # not a folder
            proposal("noreply@social.app", "Social stuff/" + "x" * 80),  # not sensible
        ]
    )
    monkeypatch.setenv("LLM_BASE_URL", ai.url)
    monkeypatch.setenv("LLM_MODEL", "tiny")
    try:
        sugg = suggest.rule_suggestions(store, fake.ME, names(mb), use_ai=True, backend="local", limit=50)
    finally:
        ai.close()
    assert sugg.note is None and sugg.model == "local:tiny"
    ai_rows = [s for s in sugg if s["source"] == "ai"]
    assert [s["rule"]["pattern"] for s in ai_rows] == ["github.com"]
    assert ai_rows[0]["rule"] == {
        "match": "domain",
        "pattern": "github.com",
        "folder": "Dev/GitHub",
        "skip_inbox": True,
        "mark_read": True,
        "retention_days": None,
        "retention_action": None,
    }
    s = by_sender(sugg)
    assert "notifications@github.com" not in s  # one suggestion per sender
    assert s["deals@megastore.com"]["source"] == "activity"
    assert s["statements@securebank.com"]["rule"]["folder"] == "Finance"
    assert "nobody@unknown.example" not in s and "alex.morgan@gmail.com" not in s
    # what the model saw: statistics and folders, never bodies or previews; strict JSON schema
    req = ai.seen[0]
    assert req["response_format"]["type"] == "json_schema"
    payload = json.loads(req["messages"][1]["content"])
    assert {"address", "name", "emails", "opened_percent", "category", "ai_label", "folders"} == set(payload["senders"][0])
    text = req["messages"][1]["content"]
    assert "read the full issue online" not in text and "Don't miss out" not in text
    assert "alex.morgan@gmail.com" not in text  # people aren't described to the model
    # the AI's rule sets up in one click
    r = suggest.apply_rule_suggestion(g, store, ai_rows[0])
    assert mb.filters[r["filter_id"]]["criteria"]["from"] == "@github.com"


def test_ai_failure_keeps_the_activity_suggestions(env, monkeypatch):  # noqa: F811
    mb, g, store = env
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_MODEL", "tiny")
    sugg = suggest.rule_suggestions(store, fake.ME, names(mb), use_ai=True, backend="local")
    assert sugg and all(s["source"] != "ai" for s in sugg)
    assert "didn't answer" in sugg.note


# ---------- the folder panel ----------


def shopping(mb, g, store):
    file_some(g, store, "deals@megastore.com", "Shopping", 1000)
    file_some(g, store, "promo@fashionhub.com", "Shopping", 1000)
    return lid_of(mb, "Shopping")


def kinds(panel):
    return {s["kind"]: s for s in panel["suggestions"]}


def test_folder_panel_numbers(env):  # noqa: F811
    mb, g, store = env
    lid = shopping(mb, g, store)
    p = suggest.folder_panel(store, fake.ME, lid, names(mb))
    f = p["folder"]
    assert (f["id"], f["name"], f["count"]) == (lid, "Shopping", 440)
    assert 0 < f["unread"] <= 440 and f["bytes"] > 0 and f["oldest"] < f["newest"]
    assert [s["from_addr"] for s in p["top_senders"]] == ["deals@megastore.com", "promo@fashionhub.com"]
    assert set(p["top_senders"][0]) == {"from_addr", "name", "count", "bytes", "unread"}
    assert sum(b["count"] for b in p["by_age"]) == 440
    assert p["subfolders"] == [] and p["rules"] == []
    for s in p["suggestions"]:
        assert {"id", "title", "why", "source", "confidence", "affects", "kind"} <= set(s)
        assert any(k in s for k in ("action", "actions", "rule", "merge"))


def test_folder_panel_split_read_archive_actions_plan(env):  # noqa: F811
    mb, g, store = env
    lid = shopping(mb, g, store)
    k = kinds(suggest.folder_panel(store, fake.ME, lid, names(mb)))
    split = k["split"]
    assert split["title"] == "Split Shopping into Shopping/Megastore (260) and Shopping/Fashionhub (180)"
    assert [a["label"] for a in split["actions"]] == ["Shopping/Megastore", "Shopping/Fashionhub"]
    assert {r["folder"] for r in split["rules"]} == {"Shopping/Megastore", "Shopping/Fashionhub"}
    unread = k["read"]
    p = plan_of(store, unread["action"])
    assert p.kind == "read" and len(p.ids) == unread["affects"]["existing"]
    arch = k["archive"]
    p = plan_of(store, arch["action"])
    assert p.kind == "archive" and len(p.ids) == arch["affects"]["existing"] > 0
    # the split moves each sender's mail into its sub-folder, out of the parent
    p = plan_of(store, split["actions"][0])
    assert len(p.ids) == 260
    actions.apply(g, store, p)
    sub = lid_of(mb, "Shopping/Megastore")
    msg = mb.messages[p.ids[0]]
    assert sub in msg["labelIds"] and lid not in msg["labelIds"]
    assert "split" not in kinds(suggest.folder_panel(store, fake.ME, lid, names(mb)))  # under 100 left: no more split


def test_folder_panel_retention_rule(env):  # noqa: F811
    mb, g, store = env
    lid = shopping(mb, g, store)
    ret = kinds(suggest.folder_panel(store, fake.ME, lid, names(mb)))["retention"]
    assert ret["rule"] == {
        "match": "folder",
        "pattern": "Shopping",
        "folder": "Shopping",
        "skip_inbox": False,
        "mark_read": False,
        "retention_days": 90,
        "retention_action": "trash",
    }
    assert ret["affects"]["existing"] > 0
    r = suggest.apply_rule_suggestion(g, store, ret)
    assert r["rule_id"] and r["filter_id"] is None and mb.filters == {}
    dry = organize.run_retention(g, store, dry_run=True)
    assert dry[0]["folder"] == "Shopping" and dry[0]["count"] == ret["affects"]["existing"]
    p = suggest.folder_panel(store, fake.ME, lid, names(mb))
    assert "retention" not in kinds(p) and p["rules"][0]["retention_days"] == 90


def test_folder_panel_no_retention_for_finance(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "statements@securebank.com", "Bank", 1000)
    k = kinds(suggest.folder_panel(store, fake.ME, lid_of(mb, "Bank"), names(mb)))
    assert "retention" not in k and "split" not in k
    assert k["auto-file"]["rule"]["pattern"] == "statements@securebank.com"


def test_folder_panel_merge_and_auto_file(env):  # noqa: F811
    mb, g, store = env
    lid = shopping(mb, g, store)
    file_some(g, store, "offers@travelnow.com", "Shoppings", 3)
    k = kinds(suggest.folder_panel(store, fake.ME, lid, names(mb)))
    assert k["merge"]["merge"] == {"into": lid, "from": [lid_of(mb, "Shoppings")]}
    autos = [s for s in suggest.folder_panel(store, fake.ME, lid, names(mb))["suggestions"] if s["kind"] == "auto-file"]
    assert {s["rule"]["pattern"] for s in autos} == {"deals@megastore.com", "promo@fashionhub.com"}
    suggest.apply_rule_suggestion(g, store, autos[0])
    autos2 = [s for s in suggest.folder_panel(store, fake.ME, lid, names(mb))["suggestions"] if s["kind"] == "auto-file"]
    assert len(autos2) == 1


# ---------- one sender ----------


def test_sender_suggestion(env):  # noqa: F811
    mb, g, store = env
    s = suggest.sender_suggestion(store, fake.ME, "deals@megastore.com", names(mb))
    assert s["title"] == "Unsubscribe from MegaStore" and s["action"] == {"kind": "unsubscribe", "target": {"senders": ["deals@megastore.com"]}}
    old = suggest.sender_suggestion(store, fake.ME, "updates@oldforum.net", names(mb))
    assert old["action"]["kind"] == "trash" and len(plan_of(store, old["action"]).ids) == 30
    r = suggest.sender_suggestion(store, fake.ME, "orders@shopfast.com", names(mb))
    assert r["title"] == "Move to Receipts" and r["rule"]["folder"] == "Receipts"
    suggest.apply_rule_suggestion(g, store, r)
    assert suggest.sender_suggestion(store, fake.ME, "statements@securebank.com", names(mb))["rule"]["folder"] == "Finance"
    store.set_ai("noreply@social.app", "social", "keep", "Social network activity.", "local:test")
    ai = suggest.sender_suggestion(store, fake.ME, "noreply@social.app", names(mb))
    assert ai["title"] == "AI: Move to Social" and ai["source"] == "ai"
    for addr in ("alex.morgan@gmail.com", "no-reply@accounts.google.com", "nobody@nowhere.example"):
        assert suggest.sender_suggestion(store, fake.ME, addr, names(mb)) is None


# ---------- the largest emails ----------


def test_largest_suggestions(env):  # noqa: F811
    mb, g, store = env
    old = int(time.time()) - 400 * DAY
    with store.db() as c:
        c.execute(
            "INSERT INTO messages SELECT 'bigpromo', thread_id, from_addr, from_name, domain, 'Lookbook (attached)', snippet, ?, 30000000, "
            "' CATEGORY_PROMOTIONS UNREAD ', unsub_url, unsub_mailto, one_click FROM messages WHERE from_addr = 'deals@megastore.com' LIMIT 1",
            (old,),
        )
    hints = {h["id"]: h for h in suggest.largest_suggestions(store, fake.ME, limit=20)}
    big = hints["bigpromo"]
    assert big["hint"] == "trash" and big["reason"].startswith("likely safe to trash: an unread promotion")
    assert big["action"] == {"kind": "trash", "target": {"ids": ["bigpromo"]}}
    assert plan_of(store, big["action"]).ids == ["bigpromo"]
    wedding = next(h for h in hints.values() if h["subject"] == "Wedding photos (large)")
    assert wedding["hint"] == "keep" and wedding["reason"] == "you starred it" and wedding["action"] is None
    assert all(h["hint"] in ("keep", "trash") and h["reason"] for h in hints.values())
