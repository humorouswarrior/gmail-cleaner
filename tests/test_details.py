"""Quick-win and sender details for the preview panels, Triage's "New folder…", and AI settings that stay local
unless the user (or the hosting's environment) picks cloud."""

import pytest

from gmail_cleaner import auth, fake, insights, llm, organize, triage
from tests.test_engine import env, template  # noqa: F401  (fixtures)

SENDER_KEYS = {
    "from_addr", "name", "domain", "count", "unread", "opened_pct", "bytes", "first", "last", "category", "ai",
    "unsubscribe", "sample_subjects", "in_folders",
}  # fmt: skip


def labels_of(g):
    return {lab["id"]: lab["name"] for lab in g.labels(fresh=True)}


def test_every_quick_win_has_details(env):  # noqa: F811
    mb, g, store = env
    labels = labels_of(g)
    wins = insights.quick_wins(store, fake.ME, labels)
    assert wins
    for w in wins:
        d = insights.win_detail(store, fake.ME, w["id"], labels)
        assert d["win"]["id"] == w["id"]
        assert set(d) >= {"senders", "totals", "samples", "left_alone"}
        assert set(d["totals"]) == {"emails", "senders", "bytes", "unread", "oldest", "newest"}
        assert len(d["samples"]) <= 20 and all({"id", "from_addr", "subject", "date", "size"} <= set(m) for m in d["samples"])
        dates = [m["date"] for m in d["samples"]]
        assert dates == sorted(dates, reverse=True)
        for s in d["senders"]:
            assert SENDER_KEYS <= set(s) and len(s["sample_subjects"]) <= 5 and 0 <= s["opened_pct"] <= 100
        if w.get("action"):
            assert d["totals"]["emails"] <= max(w["messages"], d["totals"]["emails"])
    with pytest.raises(insights.InsightError):
        insights.win_detail(store, fake.ME, "no-such-win", labels)


def test_win_details_show_unsubscribe_and_what_is_left_alone(env):  # noqa: F811
    _, g, store = env
    labels = labels_of(g)
    ids = {w["id"] for w in insights.quick_wins(store, fake.ME, labels)}
    lists = next(i for i in ("ignored-lists", "dead-lists") if i in ids)
    d = insights.win_detail(store, fake.ME, lists, labels)
    assert any(s["unsubscribe"] for s in d["senders"])
    for s in d["senders"]:
        u = s["unsubscribe"]
        if u:
            assert (u["url"] or "").startswith(("https://", "")) and (u["mailto"] or "mailto:").startswith("mailto:")
    # a starred old promotion is counted as left alone, not touched
    d = insights.win_detail(store, fake.ME, "old-promotions", labels)
    mid = d["samples"][0]["id"]
    with store.db() as db:
        db.execute("UPDATE messages SET labels = labels || 'STARRED ' WHERE id=?", (mid,))
    d2 = insights.win_detail(store, fake.ME, "old-promotions", labels)
    assert d2["left_alone"].get("starred", 0) >= 1 and mid not in {m["id"] for m in d2["samples"]}
    assert d2["totals"]["emails"] == d["totals"]["emails"] - 1


def test_sender_detail(env):  # noqa: F811
    _, g, store = env
    d = insights.sender_detail(store, fake.ME, "Deals@MegaStore.com", labels_of(g))
    assert SENDER_KEYS <= set(d) and d["from_addr"] == "deals@megastore.com" and d["name"] == "MegaStore"
    assert d["count"] > 0 and 1 <= len(d["samples"]) <= 20 and d["sample_subjects"]
    assert d["unsubscribe"] and d["unsubscribe"]["mailto"].startswith("mailto:")
    assert d["unsubscribe"]["url"] is None  # the demo's links are plain http: never offered
    with store.db() as db:
        db.execute("UPDATE messages SET unsub_url='javascript:alert(1)', unsub_mailto='data:x' WHERE from_addr='deals@megastore.com'")
    assert insights.sender_detail(store, fake.ME, "deals@megastore.com", {})["unsubscribe"] is None
    with pytest.raises(insights.InsightError):
        insights.sender_detail(store, fake.ME, "nobody@nowhere.example", {})


# ---------- Triage: a new folder ----------


def test_triage_offers_a_new_folder(env):  # noqa: F811
    _, g, store = env
    labels = labels_of(g)
    q = {e["sender"]: e for e in triage.queue(store, fake.ME, labels, limit=50)}
    n = next(o for o in q["notifications@github.com"]["options"] if o["key"] == "n")
    assert n["new_folder"] is True and n["decision"] == "move" and n["label"] == "New folder…"
    assert n["suggested_name"] == "Notifications/GitHub" and organize.valid_folder(n["suggested_name"]) == n["suggested_name"]
    assert n["action"] == {"kind": "move", "target": {"senders": ["notifications@github.com"]}, "source": "inbox"}
    g.ensure_label("Notifications/GitHub")  # taken: a variant is suggested
    q = {e["sender"]: e for e in triage.queue(store, fake.ME, labels_of(g), limit=50)}
    n = next(o for o in q["notifications@github.com"]["options"] if o["key"] == "n")
    assert n["suggested_name"] == "Notifications/GitHub 2"


def test_move_to_new_folder(env):  # noqa: F811
    _, g, store = env
    sender = "deals@megastore.com"
    with store.db() as db:
        inbox = db.execute("SELECT COUNT(*) FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %'", (sender,)).fetchone()[0]
    r = triage.move_to_new_folder(g, store, sender, "Shopping/MegaStore", also_rule=True)
    assert r["folder"] == "Shopping/MegaStore" and r["action_id"] and 0 < r["changed"] <= inbox
    names = set(labels_of(g).values())
    assert {"Shopping", "Shopping/MegaStore"} <= names  # parents too
    assert r["rule"]["filter_id"] and any(x["pattern"] == sender and x["folder"] == "Shopping/MegaStore" for x in store.rules())
    assert triage.decisions(store)[sender]["decision"] == "move"
    assert sender not in {e["sender"] for e in triage.queue(store, fake.ME, labels_of(g), limit=100)}
    with store.db() as db:  # starred and important mail stays in the inbox
        left = db.execute(
            "SELECT COUNT(*) FROM messages WHERE from_addr=? AND labels LIKE '% INBOX %' "
            "AND labels NOT LIKE '% STARRED %' AND labels NOT LIKE '% IMPORTANT %'",
            (sender,),
        ).fetchone()[0]
    assert left == 0
    with pytest.raises(triage.TriageError):
        triage.move_to_new_folder(g, store, sender, "  /  ")


# ---------- AI settings: local unless chosen ----------


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG_DIR", str(tmp_path / "config"))
    for var in llm.ENV_LOCKS:
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def test_fresh_settings_are_local(cfg):
    s = llm.settings()
    assert s["default_backend"] == "local" and llm.default_backend() == "local" and s["locked_by_env"] == []


def test_saving_a_cloud_key_keeps_local_as_the_default(cfg):
    llm.set_cloud_key("gsk_test_key_123")
    assert llm.settings()["cloud"]["key_set"] and llm.default_backend() == "local"
    llm.save_settings({"cloud": {"provider": "openai"}})  # changing the cloud provider doesn't switch either
    assert llm.default_backend() == "local"


def test_cloud_only_when_chosen(cfg):
    llm.set_cloud_key("gsk_test_key_123")
    llm.save_settings({"default_backend": "cloud"})
    assert llm.default_backend() == "cloud"
    llm.save_settings({"default_backend": "local"})
    assert llm.default_backend() == "local"


def test_hosting_env_picks_cloud_and_locks_it(cfg, monkeypatch):
    monkeypatch.setenv("LLM_DEFAULT_BACKEND", "cloud")
    monkeypatch.setenv("LLM_CLOUD_PROVIDER", "openai")
    key = cfg / "key"
    key.write_text("sk-test\n")
    monkeypatch.setenv("LLM_CLOUD_KEY_FILE", str(key))
    s = llm.settings()
    assert s["default_backend"] == "cloud" and s["cloud"]["provider"] == "openai"
    assert s["cloud"]["base_url"] == llm.CLOUD_PRESETS["openai"]["base_url"] and s["cloud"]["model"] == llm.CLOUD_PRESETS["openai"]["model"]
    assert {"default_backend", "cloud.provider", "cloud.base_url", "cloud.model", "cloud.key"} <= set(s["locked_by_env"])
    assert "sk-test" not in str(s)  # the key itself is never returned
    llm.save_settings({"default_backend": "local"})  # the environment wins over the form
    assert llm.default_backend() == "cloud"
    monkeypatch.setenv("LLM_CLOUD_MODEL", "my-model")
    assert llm.settings()["cloud"]["model"] == "my-model"
