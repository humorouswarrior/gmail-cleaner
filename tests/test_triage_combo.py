"""Several actions at once in Triage (unsubscribe + trash, move + mark read, …), starred and important mail brought in
on request, and the star / importance / label actions everywhere."""

import pytest

from gmail_cleaner import actions, fake, nl, triage
from tests.test_engine import env, template  # noqa: F401  (fixtures)

SHOP = "deals@megastore.com"  # has a one-click unsubscribe; some mail in the inbox
FRIEND = "alex.morgan@gmail.com"  # some of their inbox mail is starred
BANK = "statements@securebank.com"  # all of it is marked important


def labels_of(mb, sender):
    return [m["labelIds"] for m in mb.messages.values() if fake_from(m) == sender]


def fake_from(m):
    for hd in m["payload"]["headers"]:
        if hd["name"].lower() == "from":
            return hd["value"].split("<")[-1].rstrip(">").strip().lower()
    return ""


def lid(g, name):
    return next(x["id"] for x in g.labels(fresh=True) if x["name"] == name)


def cached(store, sender, where=""):
    with store.db() as c:
        return c.execute(f"SELECT id, labels FROM messages WHERE from_addr=? {where}", (sender,)).fetchall()


# ---------- validation ----------


def test_combo_order_and_validation():
    steps = triage.normalize_combo(["trash", "unsubscribe", "read"])
    assert [s["kind"] for s in steps] == ["unsubscribe", "read", "trash"]  # unsubscribe first, trash last
    steps = triage.normalize_combo([{"kind": "archive"}, {"kind": "move", "label": "Shop"}, "read"])
    assert [s["kind"] for s in steps] == ["read", "move"]  # a move from the inbox already archives
    for bad, why in [
        (["trash", {"kind": "move", "label": "X"}], "not both"),
        (["read", "unread"], "cancel"),
        (["star", "unstar"], "cancel"),
        (["important", "unimportant"], "cancel"),
        (["trash", "star"], "trash goes with"),
        (["explode"], "unknown"),
        ([{"kind": "label"}], "needs a folder"),
        ([], "at least one"),
        ([{"kind": "move", "label": "A"}, {"kind": "move", "label": "B"}], "one folder"),
    ]:
        with pytest.raises(triage.TriageError, match=why):
            triage.normalize_combo(bad)
    assert len(triage.normalize_combo(["read", "read"])) == 1  # duplicates collapse


# ---------- unsubscribe + trash, in order, undone as one ----------


def test_unsubscribe_then_trash_and_undo_all(env):  # noqa: F811
    mb, g, store = env
    inbox = cached(store, SHOP, "AND labels LIKE '% INBOX %'")
    assert inbox
    pv = triage.preview_combo(g, store, SHOP, ["trash", "unsubscribe"])
    assert [s["kind"] for s in pv["steps"]] == ["unsubscribe", "trash"]
    assert pv["unsubscribe"]["one_click"] is True and pv["steps"][1]["count"] == len(inbox)
    assert len(cached(store, SHOP)) > len(inbox)  # scope inbox: their archived mail isn't counted
    calls = []

    def unsub(s):
        calls.append(("unsub", s, len(cached(store, SHOP, "AND labels LIKE '% INBOX %'"))))
        return actions.unsubscribe(store, s)

    r = triage.run_combo(g, store, SHOP, ["trash", "unsubscribe"], unsubscribe=unsub)
    assert r["ok"] and [s["kind"] for s in r["steps"]] == ["unsubscribe", "trash"]
    assert calls[0][2] == len(inbox)  # unsubscribed while the mail was still there
    assert r["unsubscribe"]["method"] == "one-click" and r["unsubscribe"]["ok"]
    assert SHOP in mb.unsubscribed
    assert not cached(store, SHOP, "AND labels LIKE '% INBOX %'")
    assert len(r["action_ids"]) == 1 and triage.decisions(store)[SHOP]["decision"] == "combo"
    u = triage.undo_combo(g, store, r["action_ids"], sender=SHOP)
    assert u["undone"] == r["action_ids"] and not u["errors"]
    assert len(cached(store, SHOP, "AND labels LIKE '% INBOX %'")) == len(inbox)  # all back from the Trash
    assert SHOP not in triage.decisions(store)  # and back in the queue


def test_move_and_mark_read_and_label_in_one_go(env):  # noqa: F811
    mb, g, store = env
    sender = "notifications@github.com"
    n_inbox = len(cached(store, sender, "AND labels LIKE '% INBOX %'"))
    steps = [{"kind": "move", "label": "Combo/Dev"}, "read", {"kind": "label", "label": "Combo/Tagged"}, "important"]
    r = triage.run_combo(g, store, sender, steps)
    assert r["ok"], r
    assert [s["kind"] for s in r["steps"]] == ["read", "important", "label", "move"]
    dev = lid(g, "Combo/Dev")
    tagged = lid(g, "Combo/Tagged")
    moved = cached(store, sender, f"AND labels LIKE '% {dev} %'")
    assert len(moved) == n_inbox
    for row in moved:
        assert " INBOX " not in row["labels"] and " UNREAD " not in row["labels"]
        assert " IMPORTANT " in row["labels"] and f" {tagged} " in row["labels"]
    assert len(r["action_ids"]) >= 3
    triage.undo_combo(g, store, r["action_ids"])
    back = cached(store, sender, "AND labels LIKE '% INBOX %'")
    assert len(back) == n_inbox and not any(f" {dev} " in b["labels"] or " IMPORTANT " in b["labels"] for b in back)


def test_a_failed_step_stops_the_rest(env):  # noqa: F811
    _, g, store = env
    r = triage.run_combo(g, store, SHOP, ["read", {"kind": "unlabel", "label": "No Such Label"}])
    assert not r["ok"]
    assert r["steps"][0]["ok"] and not r["steps"][1]["ok"] and "No Such Label" in r["steps"][1]["error"]


# ---------- starred and important mail: left alone unless included ----------


def test_starred_and_important_are_left_alone_unless_included(env):  # noqa: F811
    _, g, store = env
    starred = cached(store, FRIEND, "AND labels LIKE '% INBOX %' AND labels LIKE '% STARRED %'")
    total = cached(store, FRIEND, "AND labels LIKE '% INBOX %'")
    assert starred and len(total) > len(starred)
    q = {e["sender"]: e for e in triage.queue(store, fake.ME, {}, limit=100)}
    assert q[FRIEND]["held"]["starred_in_inbox"] == len(starred) and "trash" in q[FRIEND]["combo_actions"]
    pv = triage.preview_combo(g, store, FRIEND, [{"kind": "move", "label": "Friends"}])
    assert pv["steps"][0]["count"] == len(total) - len(starred) and pv["left_alone"]["starred"] == len(starred)
    pv = triage.preview_combo(g, store, FRIEND, [{"kind": "move", "label": "Friends"}], include={"starred"})
    assert pv["steps"][0]["count"] == len(total) and "starred" not in pv["left_alone"] and pv["included"] == ["starred"]
    r = triage.run_combo(g, store, FRIEND, [{"kind": "move", "label": "Friends"}], include={"starred"})
    fid = lid(g, "Friends")
    assert len(cached(store, FRIEND, f"AND labels LIKE '% {fid} %' AND labels LIKE '% STARRED %'")) == len(starred)  # starred moved too
    assert r["ok"]
    # important mail: same, with the bank's statements
    imp = cached(store, BANK, "AND labels LIKE '% INBOX %'")
    assert triage.preview_combo(g, store, BANK, ["archive"])["steps"][0]["count"] == 0
    assert triage.preview_combo(g, store, BANK, ["archive"], include={"important"})["steps"][0]["count"] == len(imp)


def test_new_folder_can_include_starred(env):  # noqa: F811
    _, g, store = env
    total = cached(store, FRIEND, "AND labels LIKE '% INBOX %'")
    r = triage.move_to_new_folder(g, store, FRIEND, "Friends/Alex", include={"starred", "important"})
    assert r["changed"] == len(total)


# ---------- the new actions: important, not important, remove a label ----------


def test_important_unimportant_and_unlabel(env):  # noqa: F811
    mb, g, store = env
    p = actions.plan(store, "important", [SHOP])
    assert p.ids and p.kind == "important"
    a = actions.apply(g, store, p)
    assert all(" IMPORTANT " in r["labels"] for r in cached(store, SHOP))
    assert all("IMPORTANT" in lab for lab in labels_of(mb, SHOP))
    # unimportant applies to important mail (it isn't held back from its own action)
    p2 = actions.plan(store, "unimportant", [BANK])
    assert len(p2.ids) == len(cached(store, BANK)) and not p2.skipped.get("important")
    actions.apply(g, store, p2)
    assert not any("IMPORTANT" in lab for lab in labels_of(mb, BANK))
    actions.undo(g, store, a["action_id"])
    assert not any(" IMPORTANT " in r["labels"] for r in cached(store, SHOP))
    # a label added, then removed from some emails: the label itself stays
    lab = actions.apply(g, store, actions.plan(store, "label", [SHOP], label="KeepMe"))
    keep = lid(g, "KeepMe")
    ids = [r["id"] for r in cached(store, SHOP)][:5]
    p3 = actions.plan_ids(store, "unlabel", ids, label="KeepMe", label_id=keep)
    assert sorted(p3.ids) == sorted(ids)
    u = actions.apply(g, store, p3)
    assert len(cached(store, SHOP, f"AND labels LIKE '% {keep} %'")) == len(cached(store, SHOP)) - 5
    assert any(x["id"] == keep for x in g.labels(fresh=True))  # not deleted
    actions.undo(g, store, u["action_id"])
    assert len(cached(store, SHOP, f"AND labels LIKE '% {keep} %'")) == len(cached(store, SHOP))
    assert lab["action_id"]


def test_unlabel_refuses_system_labels_and_missing_ids(env):  # noqa: F811
    _, _, store = env
    with pytest.raises(actions.ActionError, match="isn't one of your labels"):
        actions.plan(store, "unlabel", [SHOP], label="Inbox", label_id="INBOX")
    with pytest.raises(actions.ActionError, match="no label"):
        actions.plan(store, "unlabel", [SHOP], label="Ghost")


def test_protected_senders_still_held_back(env):  # noqa: F811
    _, g, store = env
    store.protect(SHOP)
    p = actions.plan(store, "important", [SHOP])
    assert not p.ids and SHOP in p.refused
    r = triage.preview_combo(g, store, SHOP, ["read", "archive"])
    assert all(s["count"] == 0 for s in r["steps"]) and r["left_alone"]["protected"] > 0


# ---------- the command bar ----------


@pytest.mark.parametrize(
    "text,kind,label",
    [
        ("star all emails from deals@megastore.com", "star", None),
        ("mark deals@megastore.com as important", "important", None),
        ("mark deals@megastore.com as not important", "unimportant", None),
        ("remove the important mark from deals@megastore.com", "unimportant", None),
        ("remove label KeepMe from deals@megastore.com", "unlabel", "KeepMe"),
        ("add label Receipts to orders@shopfast.com", "label", "Receipts"),
        ("unstar everything older than a year", "unstar", None),
    ],
)
def test_offline_command_bar(env, text, kind, label):  # noqa: F811
    _, g, store = env
    labels = {"Label_x": "KeepMe", "Label_y": "Receipts"}
    r = nl.parse_command(text, labels, backend="offline", store=store, me=fake.ME)
    assert r["kind"] == kind and r["label"] == label
    if kind == "unstar":
        assert r["target"] == {"filter": {"older_than_days": 365}}


def test_command_bar_star_by_domain_and_unlabel_plan(env):  # noqa: F811
    _, g, store = env
    r = nl.parse_command("star all emails from megastore.com", {}, backend="offline", store=store, me=fake.ME)
    assert r["kind"] == "star"
    p = nl.to_plan(g, store, fake.ME, r, {})
    assert p.kind == "star" and p.ids
    actions.apply(g, store, actions.plan(store, "label", [SHOP], label="KeepMe"))
    labels = {x["id"]: x["name"] for x in g.labels(fresh=True)}
    r = nl.parse_command("remove label KeepMe from deals@megastore.com", labels, backend="offline", store=store, me=fake.ME)
    p = nl.to_plan(g, store, fake.ME, r, labels)
    assert p.kind == "unlabel" and p.label_id == lid(g, "KeepMe") and p.ids
