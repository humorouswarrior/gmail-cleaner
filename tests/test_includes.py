"""Every category a plan leaves alone can be included: starred, important, protected, people you write to, sent."""

import pytest

from gmail_cleaner import actions, fake, sync
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def _starred(mb, g, store, sender="deals@megastore.com"):
    mid = mb.add(sender, "starred one", labels=["INBOX", "STARRED"])
    sync.sync(g, store)
    return mid


def test_starred_can_be_included(env):  # noqa: F811
    mb, g, store = env
    star = _starred(mb, g, store)
    p = actions.plan(store, "archive", ["deals@megastore.com"])
    assert star not in p.ids and p.skipped["starred"] == 1 and "starred" in p.as_dict()["includable"]
    p = actions.plan(store, "archive", ["deals@megastore.com"], include={"starred"})
    assert star in p.ids and not p.skipped.get("starred")
    r = actions.apply(g, store, p)
    assert "INBOX" not in mb.messages[star]["labelIds"]
    actions.undo(g, store, r["action_id"])
    assert "INBOX" in mb.messages[star]["labelIds"]


def test_force_never_includes_starred(env):  # noqa: F811
    mb, g, store = env
    star = _starred(mb, g, store)
    assert star not in actions.plan(store, "trash", ["deals@megastore.com"], force=True).ids


def test_important_include_and_the_old_spelling(env):  # noqa: F811
    _, _, store = env
    a = actions.plan(store, "archive", ["statements@securebank.com"], include={"important"})
    b = actions.plan(store, "archive", ["statements@securebank.com"], include_important=True)
    assert sorted(a.ids) == sorted(b.ids) and len(a.ids) == 60


def test_protected_sender_can_be_included(env):  # noqa: F811
    _, _, store = env
    store.protect("offers@travelnow.com")
    p = actions.plan(store, "archive", ["offers@travelnow.com"])
    assert p.ids == [] and "protected" in p.as_dict()["includable"]
    assert actions.plan(store, "archive", ["offers@travelnow.com"], include={"protected"}).ids
    assert actions.plan(store, "archive", ["offers@travelnow.com"], force=True).ids  # old spelling


def test_people_you_write_to_can_be_included(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")
    _, _, store = env
    p = actions.plan(store, "archive", ["alex.morgan@gmail.com"])
    d = p.as_dict()
    assert p.ids == [] and "people you write to" in d["includable"] and d["include_keys"]["people you write to"] == "people"
    assert actions.plan(store, "archive", ["alex.morgan@gmail.com"], include={"people"}).ids


def test_sent_mail_can_be_included(env):  # noqa: F811
    _, g, store = env
    sent = store.message_ids(fake.ME)
    p = actions.plan_ids(store, "label", sent[:3], label="Kept")
    assert p.ids == [] and p.skipped["your own sent mail"] == 3 and "your own sent mail" in p.as_dict()["includable"]
    assert len(actions.plan_ids(store, "label", sent[:3], label="Kept", include={"sent"}).ids) == 3


def test_includes_on_searches_and_filters(env):  # noqa: F811
    mb, g, store = env
    star = _starred(mb, g, store, "promo@fashionhub.com")
    q = actions.plan_query(g, store, "archive", "from:fashionhub.com")
    assert star not in q.ids
    assert star in actions.plan_query(g, store, "archive", "from:fashionhub.com", include={"starred"}).ids
    f = actions.plan_filter(store, fake.ME, "archive", {"from": "fashionhub"}, include={"starred"})
    assert star in f.ids


def test_includable_order_and_validation(env):  # noqa: F811
    mb, g, store = env
    _starred(mb, g, store, "statements@securebank.com")
    p = actions.plan(store, "archive", ["statements@securebank.com"])
    assert p.as_dict()["includable"] == ["starred", "important"]
    with pytest.raises(actions.ActionError, match="can't include"):
        actions.plan(store, "archive", ["statements@securebank.com"], include={"everything"})
