"""The engine against the fake Gmail server: sync, analysis, actions, guardrails, undo, unsubscribe."""

import os
import shutil
import time

import pytest
import requests

from gmail_cleaner import actions, analyze, fake, sync
from gmail_cleaner.gmail import Gmail, HistoryExpired
from gmail_cleaner.store import Store, parse_list_unsubscribe, split_address


@pytest.fixture(scope="session")
def template(tmp_path_factory):
    """Sync the synthetic mailbox once; every test gets a fresh copy of the mailbox and of the cache."""
    mb = fake.Mailbox()
    srv, base = fake.serve(mb)
    fake.synthetic_mailbox(mb, unsub_base=base.split("/gmail/")[0])
    path = str(tmp_path_factory.mktemp("tpl") / "t.sqlite3")
    tpl = Store(path)
    sync.sync(Gmail(requests.Session(), base, per_second=1000, workers=16), tpl)
    tpl.checkpoint()
    srv.shutdown()
    srv.server_close()
    return mb, path, base.split("/gmail/")[0]


@pytest.fixture
def env(template, tmp_path, monkeypatch):
    tpl_mb, tpl_path, tpl_origin = template
    mb = tpl_mb.clone()
    srv, base = fake.serve(mb, port=int(tpl_origin.rsplit(":", 1)[1]))  # same port: the stored unsubscribe links stay valid
    monkeypatch.setenv("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", "1")
    g = Gmail(requests.Session(), base, per_second=1000)
    path = str(tmp_path / "t.sqlite3")
    shutil.copy(tpl_path, path)
    yield mb, g, Store(path)
    srv.shutdown()
    srv.server_close()


def sender(store, addr):
    return next(r for r in analyze.senders(store, fake.ME, limit=1000) if r["from_addr"] == addr)


# ---------- parsing ----------


def test_parsing_headers():
    assert split_address('"Tech Weekly" <News@TechWeekly.io>') == ("Tech Weekly", "news@techweekly.io", "techweekly.io")
    assert parse_list_unsubscribe("<mailto:u@x.com>, <https://x.com/u?a=1>") == ("https://x.com/u?a=1", "mailto:u@x.com")
    assert parse_list_unsubscribe("<http://insecure.example/u>") == ("http://insecure.example/u", None)


# ---------- sync ----------


def test_full_sync_mirrors_the_mailbox(env):
    mb, g, store = env
    visible = [m for m in mb.messages.values() if "TRASH" not in m["labelIds"]]
    assert store.count() == len(visible) > 1500
    assert db_mode(store.path) == 0o600
    assert "alex.morgan@gmail.com" in store.sent_to()  # people you wrote to


def db_mode(path):
    return os.stat(path).st_mode & 0o777


def test_incremental_sync_picks_up_changes_made_elsewhere(env):
    mb, g, store = env
    new = mb.add("news@techweekly.io", "Breaking: new issue", name="Tech Weekly")
    some = next(m for m in mb.messages.values() if "UNREAD" in m["labelIds"] and m["id"] != new)
    mb.modify([some["id"]], remove=["UNREAD"])  # read in the Gmail app
    gone = next(m for m in mb.messages.values() if m["id"] not in (new, some["id"]))
    mb.modify([gone["id"]], add=["TRASH"])  # deleted in the Gmail app
    r = sync.sync(g, store)
    assert r == {"added": 1, "removed": 1, "relabelled": 1}
    assert new in store.known_ids() and gone["id"] not in store.known_ids()
    with store.db() as c:
        assert " UNREAD " not in c.execute("SELECT labels FROM messages WHERE id=?", (some["id"],)).fetchone()[0]


def test_expired_history_falls_back_to_a_full_sync(env):
    mb, g, store = env
    mb.min_history = mb.history_id + 10
    with pytest.raises(HistoryExpired):
        g.history(store.get_meta("history_id"))
    assert "listed" in sync.sync(g, store)


# ---------- analysis ----------


def test_suggestions(env):
    _, _, store = env
    assert sender(store, "news@techweekly.io")["suggestion"] == "unsubscribe"  # rarely opened newsletter
    assert sender(store, "updates@oldforum.net")["suggestion"] == "trash"  # nothing for over a year
    assert sender(store, "alex.morgan@gmail.com")["suggestion"] == "keep"  # you write to them
    assert sender(store, "orders@shopfast.com")["category"] == "receipts"
    assert sender(store, "notifications@github.com")["category"] == "notifications"
    ov = analyze.overview(store, fake.ME)
    assert ov["n"] > 1500 and ov["senders"] >= 15 and ov["subscriptions"] > 0


def test_filters_and_sorting(env):
    _, _, store = env
    subs = analyze.senders(store, fake.ME, subscriptions_only=True)
    assert subs and all(r["has_unsubscribe"] for r in subs)
    by_size = analyze.senders(store, fake.ME, sort="size")
    assert by_size[0]["size"] >= by_size[1]["size"]
    assert [r["from_addr"] for r in analyze.senders(store, fake.ME, search="github")] == ["notifications@github.com"]
    assert analyze.largest(store, fake.ME, 1)[0]["size"] == 24_000_000


# ---------- actions and guardrails ----------


def test_archive_and_undo(env):
    mb, g, store = env
    p = actions.plan(store, "archive", ["deals@megastore.com"])
    assert p.ids and all("INBOX" in mb.messages[i]["labelIds"] for i in p.ids)
    r = actions.apply(g, store, p)
    assert all("INBOX" not in mb.messages[i]["labelIds"] for i in p.ids)
    assert sender(store, "deals@megastore.com")["inbox"] == 0
    actions.undo(g, store, r["action_id"])
    assert all("INBOX" in mb.messages[i]["labelIds"] for i in p.ids)
    with pytest.raises(actions.ActionError, match="already undone"):
        actions.undo(g, store, r["action_id"])


def test_trash_and_undo(env):
    mb, g, store = env
    p = actions.plan(store, "trash", ["promo@fashionhub.com"], older_than_days=365)
    assert p.ids
    r = actions.apply(g, store, p)
    assert all("TRASH" in mb.messages[i]["labelIds"] for i in p.ids)  # moved to Trash, not deleted
    assert not set(p.ids) & store.known_ids()
    actions.undo(g, store, r["action_id"])
    assert all("TRASH" not in mb.messages[i]["labelIds"] for i in p.ids)
    assert set(p.ids) <= store.known_ids()


def test_starred_and_important_are_left_alone(env):
    mb, g, store = env
    p = actions.plan(store, "archive", ["statements@securebank.com"])
    assert p.ids == [] and p.skipped["important"] == 60
    p = actions.plan(store, "archive", ["statements@securebank.com"], include_important=True)
    assert len(p.ids) == 60
    star = mb.add("deals@megastore.com", "starred deal", labels=["INBOX", "STARRED"])
    sync.sync(g, store)
    p = actions.plan(store, "trash", ["deals@megastore.com"], include_important=True)
    assert star not in p.ids and p.skipped["starred"] == 1


def test_people_you_write_to_and_protected_senders_need_force(env, monkeypatch):
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    _, _, store = env
    p = actions.plan(store, "trash", ["alex.morgan@gmail.com"])
    assert p.ids == [] and "written to" in p.refused["alex.morgan@gmail.com"]
    store.protect("offers@travelnow.com")
    assert "protected" in actions.plan(store, "archive", ["offers@travelnow.com"]).refused["offers@travelnow.com"]
    assert actions.plan(store, "archive", ["offers@travelnow.com"], force=True).ids


def test_mark_read_label_and_bulk(env):
    mb, g, store = env
    p = actions.plan(store, "read", ["noreply@social.app", "notifications@github.com"])
    assert p.ids and all("UNREAD" in mb.messages[i]["labelIds"] for i in p.ids)
    actions.apply(g, store, p)
    assert all("UNREAD" not in mb.messages[i]["labelIds"] for i in p.ids)
    p = actions.plan(store, "label", ["orders@shopfast.com"], label="Receipts")
    actions.apply(g, store, p)
    lid = next(lab["id"] for lab in mb.labels.values() if lab["name"] == "Receipts")
    assert all(lid in mb.messages[i]["labelIds"] for i in p.ids)


def test_batches_over_1000(env):
    mb, g, store = env
    for i in range(1200):
        mb.add("flood@spam.example", f"msg {i}", labels=["INBOX"], record=False)
    sync.sync(g, store, full=True)
    r = actions.apply(g, store, actions.plan(store, "archive", ["flood@spam.example"]))
    assert r["changed"] == 1200  # split into calls of at most 1000 ids


def test_filter_and_undo(env):
    mb, g, store = env
    r = actions.make_filter(g, store, "deals@megastore.com", label="Shopping")
    f = mb.filters[r["filter_id"]]
    assert f["criteria"] == {"from": "deals@megastore.com"} and "INBOX" in f["action"]["removeLabelIds"]
    actions.undo(g, store, r["action_id"])
    assert r["filter_id"] not in mb.filters


# ---------- unsubscribe ----------


def test_one_click_unsubscribe(env):
    mb, _, store = env
    r = actions.unsubscribe(store, "news@techweekly.io")
    assert r["method"] == "one-click" and r["ok"] is True
    assert mb.unsubscribed == ["news@techweekly.io"]


def test_unsubscribe_without_one_click_gives_the_link(env):
    _, _, store = env
    r = actions.unsubscribe(store, "hello@designletter.co")
    assert r["method"] == "link" and r["url"].endswith("/u/hello@designletter.co") and r["ok"] is None
    with pytest.raises(actions.ActionError, match="doesn't offer"):
        actions.unsubscribe(store, "alex.morgan@gmail.com")


def test_unsubscribe_never_posts_to_private_addresses(monkeypatch):
    monkeypatch.delenv("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", raising=False)
    for url in (
        "https://127.0.0.1/u",
        "https://192.168.1.1/u",
        "https://localhost/u",
        "https://[::1]/u",
        "https://169.254.169.254/latest",
        "https://10.0.0.5/u",
    ):
        assert actions.public_url(url) is False, url
    assert actions.public_url("https://example.invalid/u") is False  # doesn't resolve


def test_action_log(env):
    _, g, store = env
    actions.apply(g, store, actions.plan(store, "archive", ["offers@travelnow.com"]))
    log = store.actions()
    assert log[0]["kind"] == "archive" and log[0]["count"] > 0 and log[0]["undoable"]
    assert time.time() - log[0]["at"] < 60


def test_people_you_write_to_are_not_held_back_by_default(env, monkeypatch):
    """The user asked for this guardrail to go: by default, mail from people you've written to is cleaned like any
    other (starred and important mail, and protected senders, are still left alone)."""
    monkeypatch.delenv("GMAIL_CLEANER_PROTECT_PEOPLE", raising=False)
    _, _, store = env
    p = actions.plan(store, "archive", ["alex.morgan@gmail.com"])
    assert p.ids and not p.refused and "people you write to" not in p.skipped_ids
    assert p.skipped["starred"] > 0  # starred mail still is
    store.set_meta("protect_people", "1")
    assert "written to" in actions.plan(store, "archive", ["alex.morgan@gmail.com"]).refused["alex.morgan@gmail.com"]
