"""Plans: what they leave alone (skipped_ids), message-level targets (ids, filters), wording; unsubscribe links; last sync."""

import importlib.util
import time

import pytest

from gmail_cleaner import actions, analyze, fake, insights, sync
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def test_skipped_ids_are_kept_per_reason(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    mb, g, store = env
    star = mb.add("deals@megastore.com", "starred deal", labels=["INBOX", "STARRED"])
    sync.sync(g, store)
    p = actions.plan(store, "archive", ["statements@securebank.com", "deals@megastore.com", "alex.morgan@gmail.com"])
    assert len(p.skipped_ids["important"]) == p.skipped["important"] == 60
    assert p.skipped_ids["starred"] == [star]
    assert set(p.skipped_ids["people you write to"]) == set(store.message_ids("alex.morgan@gmail.com"))
    assert not set(p.ids) & {star} and "skipped_ids" not in p.as_dict()  # kept out of the default output


def test_search_plans_describe_the_search(env):  # noqa: F811
    _, g, store = env
    p = actions.plan_query(g, store, "trash", "category:promotions older_than:1y")
    assert "matching the search 'category:promotions older_than:1y'" in p.describe()
    assert "sender" not in p.describe().split(":")[0]


def test_plans_for_chosen_emails_keep_the_guardrails(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    mb, g, store = env
    bank = store.message_ids("statements@securebank.com")[:3]  # important
    friend = store.message_ids("alex.morgan@gmail.com")[:2]  # someone you write to
    shop = store.message_ids("deals@megastore.com")[:5]
    p = actions.plan_ids(store, "trash", bank + friend + shop)
    assert set(p.ids) <= set(shop) and p.skipped["important"] == 3 and p.skipped["people you write to"] == 2
    assert "selected" in p.describe()
    r = actions.apply(g, store, p)
    assert all("TRASH" in mb.messages[i]["labelIds"] for i in p.ids)
    actions.undo(g, store, r["action_id"])
    assert all("TRASH" not in mb.messages[i]["labelIds"] for i in p.ids)
    with pytest.raises(actions.ActionError):
        actions.plan_ids(store, "trash", [])


@pytest.mark.skipif(importlib.util.find_spec("gmail_cleaner.filters") is None, reason="filters.py not there yet")
def test_plan_from_a_filter(env):  # noqa: F811
    _, _, store = env
    p = actions.plan_filter(store, fake.ME, "archive", {"from": "megastore"})
    assert p.ids and "matching the filter" in p.describe()


def test_unsubscribe_links_are_https_or_mailto_only():
    assert analyze.safe_unsubscribe("https://x.com/u?a=1", "mailto:u@x.com") == ("https://x.com/u?a=1", "mailto:u@x.com")
    assert analyze.safe_unsubscribe("http://x.com/u", None) == (None, None)
    assert analyze.safe_unsubscribe("javascript:alert(1)", "javascript:x") == (None, None)
    assert analyze.safe_unsubscribe('https://x.com/"><script>', None) == (None, None)


def test_rows_carry_unsubscribe_links(env):  # noqa: F811
    _, _, store = env
    rows = {r["from_addr"]: r for r in analyze.senders(store, fake.ME)}
    assert rows["news@techweekly.io"]["unsub_mailto"].startswith("mailto:")
    assert rows["news@techweekly.io"]["unsub_url"] is None  # the fake serves plain http: never shown
    d = {x["domain"]: x for x in insights.domains(store, fake.ME)}
    assert d["techweekly.io"]["unsubscribe"][0]["sender"] == "news@techweekly.io"
    assert "unsubscribe" not in d["gmail.com"]


def test_last_sync_is_recorded(env):  # noqa: F811
    _, g, store = env
    sync.sync(g, store)
    assert time.time() - int(store.get_meta("last_sync")) < 60


def test_quick_wins_shrink_as_mail_is_filed(env):  # noqa: F811
    """Mail Organize labelled Finance but left in the inbox isn't proposed again; a tidy win comes from merge suggestions."""
    mb, g, store = env
    before = next(x for x in insights.quick_wins(store, fake.ME) if x["id"] == "finance-to-folder")
    p = actions.plan(store, "label", ["ecas@cdslstatement.com"], label="Finance")
    actions.apply(g, store, p)
    fin = next(lab["id"] for lab in mb.labels.values() if lab["name"] == "Finance")
    wins = {w["id"]: w for w in insights.quick_wins(store, fake.ME, labels={fin: "Finance"})}
    after = wins.get("finance-to-folder")
    assert after is None or ("ecas@cdslstatement.com" not in after["senders"] and after["messages"] < before["messages"])
    merges = [
        {
            "into": {"id": "L1", "name": "Shopping"},
            "merge": [{"id": "L2", "name": "Shop", "count": 4}, {"id": "L3", "name": "Shops", "count": 2}],
            "reason": "similar names",
            "kind": "similar-names",
            "score": 0.9,
        }
    ]
    tidy = next(w for w in insights.quick_wins(store, fake.ME, merges=merges) if w["id"] == "tidy-folders")
    assert tidy["title"] == "Tidy 3 folders into 1" and tidy["messages"] == 6 and tidy["tidy"] and tidy["action"] is None
    assert "tidy-folders" not in {w["id"] for w in insights.quick_wins(store, fake.ME)}
