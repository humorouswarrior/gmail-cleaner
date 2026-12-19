"""Plain-English commands and filters: the model's answer is validated strictly; the offline reader handles the
common phrasings; the model never sees subjects, previews or bodies."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gmail_cleaner import auth, cli, fake, nl
from tests.test_engine import env, template  # noqa: F401  (fixtures)


class ScriptedAI:
    """An OpenAI-compatible server whose chat answer is whatever the test sets (a dict, or raw text)."""

    def __init__(self):
        self.answer = {}
        self.seen = []
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send(200, {"data": [{"id": "tiny", "status": {"value": "loaded"}}]})

            def do_POST(self):
                me.seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                content = me.answer if isinstance(me.answer, str) else json.dumps(me.answer)
                self._send(200, {"choices": [{"message": {"content": content}}]})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def ai(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG_DIR", str(tmp_path / "config"))
    s = ScriptedAI()
    monkeypatch.setenv("LLM_BASE_URL", s.url)
    yield s
    s.close()


@pytest.fixture
def box(env):  # noqa: F811
    mb, g, store = env
    g.ensure_label("Dev")
    labels = {lab["id"]: lab["name"] for lab in g.labels()}
    return g, store, labels


def cmd(ai, answer, text, box):
    g, store, labels = box
    ai.answer = answer
    return nl.parse_command(text, labels, "local", store=store, me=fake.ME)


# ---------- through the model ----------


def test_filter_from_the_model_is_validated(ai, box):
    g, store, labels = box
    ai.answer = {"filter": {"older_than_days": 365, "topic": "finance", "starred": True}, "explanation": "Bank mail over a year old."}
    r = nl.parse_filter("emails from banks older than a year", labels, "local", store=store, me=fake.ME)
    assert r["spec"] == {"older_than_days": 365, "ai_category": "receipts"}  # starred never implied; finance mapped
    assert any("finance" in u for u in r["unsure"]) and r["via"] == "local:tiny"
    body = ai.seen[-1]
    assert body["response_format"]["type"] == "json_schema"
    payload = json.loads(body["messages"][1]["content"])
    assert set(payload) == {"instruction", "folders", "top_senders", "top_domains"}
    assert "Dev" in payload["folders"] and all(set(s) == {"address", "name"} for s in payload["top_senders"])
    sent = json.dumps(body)
    assert "read the full issue online" not in sent and "This week in AI" not in sent  # no previews, no subjects


def test_command_from_the_model(ai, box):
    r = cmd(
        ai,
        {"kind": "move", "senders": ["notifications@github.com"], "folder": "dev", "source": "all", "explanation": "Move it."},
        "move github to dev",
        box,
    )
    assert r["kind"] == "move" and r["target"] == {"senders": ["notifications@github.com"]}
    assert r["label"] == "Dev" and r["source"] == "all" and r["rule"] is None
    r = cmd(ai, {"kind": "archive", "domain": "megastore.com", "filter": {"older_than_days": 30}, "explanation": "x"}, "archive megastore", box)
    assert r["target"] == {"filter": {"domain": "megastore.com", "older_than_days": 30}}


@pytest.mark.parametrize(
    "answer",
    [
        "this is not json",
        {"kind": "explode", "senders": ["deals@megastore.com"], "explanation": "x"},
        {"kind": "move", "senders": ["deals@megastore.com"], "folder": "INBOX", "explanation": "x"},
        {"kind": "move", "senders": ["deals@megastore.com"], "explanation": "no folder"},
        {"kind": "archive", "filter": {"older_than_days": "lots"}, "explanation": "x"},
        {"kind": "archive", "explanation": "no target at all"},
        {"kind": "move", "senders": ["deals@megastore.com"], "folder": "Dev", "source": "Nowhere", "explanation": "x"},
    ],
)
def test_invalid_model_output_is_rejected(ai, box, answer):
    with pytest.raises(nl.NLError):
        cmd(ai, answer, "do something", box)


def test_delete_means_trash(ai, box):
    r = cmd(ai, {"kind": "delete", "senders": ["deals@megastore.com"], "explanation": "Delete MegaStore mail."}, "delete megastore permanently", box)
    assert r["kind"] == "trash" and "nothing is deleted permanently" in r["explanation"]


def test_unknown_senders_are_unsure(ai, box):
    r = cmd(ai, {"kind": "archive", "senders": ["deals@megastore.com", "ghost@nowhere.example"], "explanation": "x"}, "archive those", box)
    assert r["target"] == {"senders": ["deals@megastore.com"]}
    assert any("ghost@nowhere.example" in u for u in r["unsure"])
    with pytest.raises(nl.NLError, match="couldn't find"):
        cmd(ai, {"kind": "archive", "senders": ["ghost@nowhere.example"], "explanation": "x"}, "archive ghost", box)


def test_always_makes_a_rule(ai, box):
    r = cmd(ai, {"kind": "move", "senders": ["notifications@github.com"], "folder": "Dev", "explanation": "x"}, "always move github mail to Dev", box)
    assert r["kind"] == "rule" and r["label"] == "Dev"
    assert r["rule"] == {
        "match": "sender",
        "pattern": "notifications@github.com",
        "folder": "Dev",
        "skip_inbox": True,
        "mark_read": False,
        "apply_now": True,
    }
    r = cmd(ai, {"kind": "rule", "rule_action": "read", "domain": "social.app", "explanation": "x"}, "from now on mark social.app as read", box)
    assert r["rule"]["match"] == "domain" and r["rule"]["mark_read"] and not r["rule"]["skip_inbox"] and r["rule"]["folder"] is None


# ---------- the offline reader ----------


@pytest.mark.parametrize(
    "text,kind,target,label",
    [
        ("archive all from deals@megastore.com", "archive", {"senders": ["deals@megastore.com"]}, None),
        ("Trash promotions older than 1 year", "trash", {"filter": {"category": "promotions", "older_than_days": 365}}, None),
        ("move github to Dev", "move", {"senders": ["notifications@github.com"]}, "Dev"),
        ("mark news@techweekly.io as read", "read", {"senders": ["news@techweekly.io"]}, None),
        ("move megastore.com to Shopping", "move", {"domain": "megastore.com"}, "Shopping"),
        (
            "archive everything from fashionhub older than 6 months",
            "archive",
            {"filter": {"from": "promo@fashionhub.com", "older_than_days": 180}},
            None,
        ),
        ("show unread newsletters", "filter", {"filter": {"unread": True, "has_unsubscribe": True}}, None),
    ],
)
def test_offline_reader(box, text, kind, target, label):
    g, store, labels = box
    r = nl.parse_command(text, labels, "offline", store=store, me=fake.ME)
    assert (r["kind"], r["target"], r["label"], r["via"]) == (kind, target, label, "offline")


def test_offline_reader_details(box):
    g, store, labels = box
    r = nl.parse_command("delete everything from megastore", labels, "offline", store=store, me=fake.ME)
    assert r["kind"] == "trash" and "Move to Trash" in r["explanation"]
    r = nl.parse_command("always move notifications@github.com to Dev", labels, "offline", store=store, me=fake.ME)
    assert r["kind"] == "rule" and r["rule"]["pattern"] == "notifications@github.com"
    r = nl.parse_command("move fashionhub from all mail to Shopping", labels, "offline", store=store, me=fake.ME)
    assert r["source"] == "all" and r["target"] == {"senders": ["promo@fashionhub.com"]}
    f = nl.parse_filter("emails from banks older than a year", labels, "offline", store=store, me=fake.ME)
    assert f["spec"] == {"older_than_days": 365, "ai_category": "receipts"} and f["unsure"]
    f = nl.parse_filter("github.com larger than 1 mb", labels, "offline")
    assert f["spec"] == {"domain": "github.com", "larger_mb": 1.0}
    with pytest.raises(nl.NLError, match="didn't understand"):
        nl.parse_command("sing me a song", labels, "offline", store=store, me=fake.ME)
    with pytest.raises(nl.NLError):
        nl.parse_command("   ", labels, "offline")


def test_falls_back_offline_when_no_model(box, tmp_path, monkeypatch):
    g, store, labels = box
    monkeypatch.setattr(auth, "CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # nothing listens there
    r = nl.parse_command("archive all from deals@megastore.com", labels, store=store, me=fake.ME)
    assert r["via"] == "offline" and any("no AI model" in u for u in r["unsure"])


def test_to_plan_keeps_the_guardrails(box):
    g, store, labels = box
    r = nl.parse_command("archive all from alex.morgan@gmail.com", labels, "offline", store=store, me=fake.ME)
    p = nl.to_plan(g, store, fake.ME, r, labels)
    assert p.kind == "archive" and p.skipped.get("starred")  # starred mail is never included implicitly
    r = nl.parse_command("trash promotions older than 1 year", labels, "offline", store=store, me=fake.ME)
    p = nl.to_plan(g, store, fake.ME, r, labels)
    assert p.ids and p.kind == "trash"
    with pytest.raises(nl.NLError):
        nl.to_plan(g, store, fake.ME, {"kind": "filter", "target": {"filter": {}}}, labels)


# ---------- the command line ----------


def test_cli_ask(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEMO_DIR", str(tmp_path / "demo"))
    monkeypatch.setattr(cli, "_DEMO", {})
    monkeypatch.setenv("NO_COLOR", "1")
    try:
        assert cli.main(["--demo", "ask", "--backend", "offline", "--dry-run", "--json", "archive", "all", "from", "deals@megastore.com"]) == 0
        assert json.loads(capsys.readouterr().out)["kind"] == "archive"
        assert cli.main(["--demo", "ask", "--backend", "offline", "-y", "archive all from deals@megastore.com"]) == 0
        assert "Done:" in capsys.readouterr().out
        assert cli.main(["--demo", "ask", "--backend", "offline", "show unread promotions"]) == 0
        assert "match" in capsys.readouterr().out
        assert cli.main(["--demo", "ask", "--backend", "offline", "sing a song"]) == 1
    finally:
        if "server" in cli._DEMO:
            cli._DEMO["server"].shutdown()
            cli._DEMO["server"].server_close()
