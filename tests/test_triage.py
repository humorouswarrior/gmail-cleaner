"""Inbox triage: one sender at a time, biggest inbox first; decisions remembered until reset."""

import json

import pytest

from gmail_cleaner import cli, fake, triage
from tests.test_engine import env, template  # noqa: F401  (fixtures)


def test_queue_order_and_contents(env):  # noqa: F811
    mb, g, store = env
    q = triage.queue(store, fake.ME, {}, limit=50)
    counts = [e["count_in_inbox"] for e in q]
    assert q and counts == sorted(counts, reverse=True) and all(c > 0 for c in counts)
    assert fake.ME not in {e["sender"] for e in q}
    e = next(x for x in q if x["sender"] == "deals@megastore.com")
    assert e["name"] == "MegaStore" and e["domain"] == "megastore.com"
    assert 1 <= len(e["subjects"]) <= 3 and e["newest"] > 0 and 0 <= e["unread"] <= e["count_in_inbox"]
    assert e["suggestion"]["title"] and ("action" in e["suggestion"] or "rule" in e["suggestion"])
    assert len(triage.queue(store, fake.ME, {}, limit=3)) == 3


def test_options(env):  # noqa: F811
    _, _, store = env
    q = {e["sender"]: e for e in triage.queue(store, fake.ME, {}, limit=50)}
    keys = [o["key"] for o in q["deals@megastore.com"]["options"]]
    assert keys == ["k", "a", "u", "m", "n", "t"]  # MegaStore has an unsubscribe link; n = new folder
    gh = {o["key"]: o for o in q["notifications@github.com"]["options"]}
    assert "u" not in gh  # no unsubscribe link: no unsubscribe option
    assert gh["a"]["action"] == {"kind": "archive", "target": {"senders": ["notifications@github.com"]}}
    assert gh["t"]["action"]["kind"] == "trash" and gh["k"]["action"] is None
    assert gh["m"]["action"]["kind"] == "move" and gh["m"]["label"].startswith("Move to")


def test_decide_skip_and_reset(env):  # noqa: F811
    _, _, store = env
    first = triage.queue(store, fake.ME, {}, limit=1)[0]["sender"]
    triage.decide(store, first, "keep")
    assert first not in {e["sender"] for e in triage.queue(store, fake.ME, {}, limit=100)}
    assert triage.decisions(store)[first]["decision"] == "keep"
    store.protect("deals@megastore.com")
    assert "deals@megastore.com" not in {e["sender"] for e in triage.queue(store, fake.ME, {}, limit=100)}
    with pytest.raises(triage.TriageError):
        triage.decide(store, first, "explode")
    assert triage.reset(store) == 1
    assert triage.queue(store, fake.ME, {}, limit=1)[0]["sender"] == first


def test_cli_triage_lists_without_a_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DEMO_DIR", str(tmp_path / "demo"))
    monkeypatch.setattr(cli, "_DEMO", {})
    monkeypatch.setenv("NO_COLOR", "1")
    try:
        assert cli.main(["--demo", "triage", "--json", "--limit", "2"]) == 0
        assert len(json.loads(capsys.readouterr().out)) == 2
        assert cli.main(["--demo", "triage", "--reset"]) == 0
        assert "Forgot 0 decisions" in capsys.readouterr().out
    finally:
        if "server" in cli._DEMO:
            cli._DEMO["server"].shutdown()
            cli._DEMO["server"].server_close()
