"""Organising against the fake Gmail: folders, suggested structure, rules (with filters), retention."""

import time

import pytest

from gmail_cleaner import actions, fake, organize, sync
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def labels_of(mb, mid):
    return mb.messages[mid]["labelIds"]


def lid_of(mb, name):
    return next(lab["id"] for lab in mb.labels.values() if lab["name"] == name)


def test_suggested_structure(env):  # noqa: F811
    _, _, store = env
    s = {f["folder"]: {x["address"] for x in f["senders"]} for f in organize.suggest_structure(store, fake.ME)}
    assert "statements@securebank.com" in s["Finance"]
    assert "offers@travelnow.com" in s["Travel"]
    assert {"orders@shopfast.com", "billing@utilityco.com"} <= s["Receipts"]
    assert "deals@megastore.com" in s["Shopping"]
    assert "news@techweekly.io" in s["Newsletters"]
    assert "notifications@github.com" in s["Notifications/GitHub"]
    assert "noreply@social.app" in s["Social"]
    assert not any("alex.morgan@gmail.com" in v for v in s.values())  # people stay put


def test_move_to_folder_and_undo(env):  # noqa: F811
    mb, g, store = env
    p = actions.plan(store, "move", ["deals@megastore.com"], label="Shopping/MegaStore")
    was_inbox = {i for i in p.ids if "INBOX" in labels_of(mb, i)}
    r = actions.apply(g, store, p)
    sub, parent = lid_of(mb, "Shopping/MegaStore"), None
    assert all(sub in labels_of(mb, i) and "INBOX" not in labels_of(mb, i) for i in p.ids)
    actions.undo(g, store, r["action_id"])
    assert all(sub not in labels_of(mb, i) for i in p.ids)
    assert {i for i in p.ids if "INBOX" in labels_of(mb, i)} == was_inbox  # only what was in the inbox goes back
    assert parent is None


def test_move_a_whole_domain_and_a_search(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    mb, g, store = env
    who = actions.senders_in_domain(store, "github.com")
    assert who == ["notifications@github.com"]
    p = actions.plan_query(g, store, "move", "from:securebank.com", label="Finance/Bank", include_important=True)
    assert len(p.ids) == 60
    actions.apply(g, store, p)
    assert all(lid_of(mb, "Finance/Bank") in labels_of(mb, i) for i in p.ids)
    p = actions.plan_query(g, store, "trash", "from:alex.morgan@gmail.com")
    assert p.ids == [] and p.skipped["people you write to"] > 0  # the guardrails apply to searches too


def test_rule_files_existing_and_future_mail(env):  # noqa: F811
    mb, g, store = env
    r = organize.add_rule(g, store, "domain", "megastore.com", "Shopping", retention_days=30, retention_action="trash")
    f = mb.filters[r["filter_id"]]
    shop = lid_of(mb, "Shopping")
    assert f["criteria"] == {"from": "@megastore.com"} and f["action"]["addLabelIds"] == [shop]
    assert "INBOX" in f["action"]["removeLabelIds"]
    assert r["applied"]["changed"] > 0
    assert store.rules()[0]["folder"] == "Shopping"
    organize.delete_rule(g, store, r["rule_id"])
    assert r["filter_id"] not in mb.filters and store.rules() == []


def test_rule_with_a_search_and_label_only(env):  # noqa: F811
    mb, g, store = env
    r = organize.add_rule(g, store, "query", "from:github.com", "Dev", skip_inbox=False)
    assert mb.filters[r["filter_id"]]["criteria"] == {"query": "from:github.com"}
    dev = lid_of(mb, "Dev")
    ids = [m["id"] for m in mb.messages.values() if "github.com" in str(m["payload"])]
    assert all(dev in labels_of(mb, i) for i in ids)
    assert any("INBOX" in labels_of(mb, i) for i in ids)  # label only: the inbox is left alone


def test_rule_validation(env):  # noqa: F811
    _, g, store = env
    for bad in [
        dict(match="who", pattern="x", folder="A"),
        dict(match="sender", pattern=" ", folder="A"),
        dict(match="sender", pattern="a@b.c", folder="INBOX"),
        dict(match="sender", pattern="a@b.c", folder=None, skip_inbox=False),
        dict(match="sender", pattern="a@b.c", folder="A", retention_days=0, retention_action="trash"),
    ]:
        with pytest.raises(organize.OrganizeError):
            organize.add_rule(g, store, **bad)


def test_retention(env):  # noqa: F811
    mb, g, store = env
    organize.add_rule(
        g,
        store,
        "sender",
        "notifications@github.com",
        "Notifications/GitHub",
        skip_inbox=False,
        retention_days=90,
        retention_action="trash",
    )
    lid = lid_of(mb, "Notifications/GitHub")
    old = [m["id"] for m in mb.messages.values() if lid in m["labelIds"] and int(m["internalDate"]) / 1000 < time.time() - 90 * 86400]
    dry = organize.run_retention(g, store, dry_run=True)
    assert dry[0]["count"] == len(old) > 0 and "action_id" not in dry[0]
    res = organize.run_retention(g, store)
    assert all("TRASH" in labels_of(mb, i) for i in old)
    assert res[0]["action_id"]  # logged, so it can be undone
    assert organize.run_retention(g, store)[0]["count"] == 0


def test_folder_management(env):  # noqa: F811
    mb, g, store = env
    organize.create_folder(g, "Projects/2026/Alpha")
    names = {lab["name"] for lab in mb.labels.values()}
    assert {"Projects", "Projects/2026", "Projects/2026/Alpha"} <= names  # parents are created too
    actions.apply(g, store, actions.plan(store, "label", ["orders@shopfast.com"], label="Old receipts"))
    actions.apply(g, store, actions.plan(store, "label", ["billing@utilityco.com"], label="Receipts"))
    tree = {f["name"]: f for f in organize.folders(g, store)}
    assert tree["Projects/2026/Alpha"]["depth"] == 2 and tree["Old receipts"]["total"] == 45

    organize.rename_folder(g, store, lid_of(mb, "Projects"), "Work")
    assert {"Work", "Work/2026", "Work/2026/Alpha"} <= {lab["name"] for lab in mb.labels.values()}
    with pytest.raises(organize.OrganizeError, match="already exists"):
        organize.rename_folder(g, store, lid_of(mb, "Work"), "Receipts")

    old, rec = lid_of(mb, "Old receipts"), lid_of(mb, "Receipts")
    r = organize.merge_folders(g, store, old, rec)
    assert r["moved"] == 45 and old not in mb.labels
    assert sum(rec in m["labelIds"] for m in mb.messages.values()) == 75

    with pytest.raises(organize.OrganizeError, match="holds 75 messages"):
        organize.delete_folder(g, store, rec)
    n = len(mb.messages)
    organize.delete_folder(g, store, rec, force=True)
    assert rec not in mb.labels and len(mb.messages) == n  # messages are kept
    organize.delete_folder(g, store, lid_of(mb, "Work/2026/Alpha"))  # empty: no force needed


def test_sync_after_organising_elsewhere(env):  # noqa: F811
    mb, g, store = env
    lid = organize.create_folder(g, "Elsewhere")
    some = next(iter(mb.messages))
    mb.modify([some], add=[lid])
    sync.sync(g, store)
    assert store.label_counts()[lid]["total"] == 1


def test_move_from_one_folder_to_another(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "label", ["orders@shopfast.com"], label="Inbox stuff"))
    src = lid_of(mb, "Inbox stuff")
    p = actions.plan(store, "move", ["orders@shopfast.com"], label="Receipts/Shop", source=src)
    assert len(p.ids) == 45 and "from folder" in p.describe()
    before = {i: list(labels_of(mb, i)) for i in p.ids}
    r = actions.apply(g, store, p)
    dst = lid_of(mb, "Receipts/Shop")
    for i in p.ids:
        assert dst in labels_of(mb, i) and src not in labels_of(mb, i)
        assert ("INBOX" in labels_of(mb, i)) == ("INBOX" in before[i])  # the inbox is left as it was
    actions.undo(g, store, r["action_id"])
    assert all(sorted(labels_of(mb, i)) == sorted(before[i]) for i in p.ids)


def test_move_from_all_mail_leaves_every_other_folder(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "label", ["deals@megastore.com"], label="A"))
    actions.apply(g, store, actions.plan(store, "label", ["deals@megastore.com"], label="B"))
    p = actions.plan(store, "move", ["deals@megastore.com"], label="Shopping", source=organize.resolve_folder(g, "all mail"))
    everyone = [m["id"] for m in mb.messages.values() if "deals@megastore.com" in str(m["payload"])]
    assert sorted(p.ids) == sorted(everyone)  # inbox or not
    before = {i: list(labels_of(mb, i)) for i in p.ids}
    r = actions.apply(g, store, p)
    a, b, shop = lid_of(mb, "A"), lid_of(mb, "B"), lid_of(mb, "Shopping")
    for i in p.ids:
        labs = labels_of(mb, i)
        assert shop in labs and a not in labs and b not in labs and "INBOX" not in labs
        assert ("UNREAD" in labs) == ("UNREAD" in before[i])  # read state and Gmail's categories are kept
        assert ("CATEGORY_PROMOTIONS" in labs) == ("CATEGORY_PROMOTIONS" in before[i])
    actions.undo(g, store, r["action_id"])
    assert all(sorted(labels_of(mb, i)) == sorted(before[i]) for i in p.ids)


def test_resolve_folder(env):  # noqa: F811
    _, g, _ = env
    assert organize.resolve_folder(g, "Inbox") == "INBOX" and organize.resolve_folder(g, "All Mail") == "ALL"
    lid = organize.create_folder(g, "Travel/2026")
    assert organize.resolve_folder(g, "travel/2026") == lid
    with pytest.raises(organize.OrganizeError):
        organize.resolve_folder(g, "No such folder")
