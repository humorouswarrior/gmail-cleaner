"""Folder-merge suggestions ("too many folders") and merging several folders at once."""

import pytest

from gmail_cleaner import actions, fake, organize
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def file_into(g, store, sender, folder, kind="label"):
    actions.apply(g, store, actions.plan(store, kind, [sender], label=folder, include_important=True))


def label_map(g):
    return {lab["id"]: lab["name"] for lab in g.labels(fresh=True)}


def lid(g, name):
    return next(i for i, n in label_map(g).items() if n == name)


def kinds(suggestions):
    return {s["kind"] for s in suggestions}


def test_similar_names(env):  # noqa: F811
    _, g, store = env
    file_into(g, store, "orders@shopfast.com", "Receipts")  # 45 emails
    file_into(g, store, "billing@utilityco.com", "Old receipts")  # 30
    organize.create_folder(g, "Receipts 2023")  # empty
    s = [x for x in organize.suggest_merges(store, fake.ME, label_map(g)) if x["kind"] == "similar-names"]
    assert len(s) == 1
    assert s[0]["into"]["name"] == "Receipts"  # the one with the most mail
    assert {m["name"] for m in s[0]["merge"]} == {"Old receipts", "Receipts 2023"}
    assert "look like 'Receipts'" in s[0]["reason"]
    assert organize._norm_name("Old Receipts (2023)") == organize._norm_name("receipt") == "receipt"


def test_same_senders(env):  # noqa: F811
    _, g, store = env
    file_into(g, store, "news@techweekly.io", "Reading")
    file_into(g, store, "news@techweekly.io", "Tech news")
    file_into(g, store, "digest@medium-like.com", "Tech news")
    file_into(g, store, "digest@medium-like.com", "Reading")
    s = [x for x in organize.suggest_merges(store, fake.ME, label_map(g)) if x["kind"] == "same-senders"]
    assert len(s) == 1
    assert {s[0]["into"]["name"], s[0]["merge"][0]["name"]} == {"Reading", "Tech news"}
    assert "same senders" in s[0]["reason"] and "techweekly.io" in s[0]["reason"]


def test_nested_singleton(env):  # noqa: F811
    _, g, store = env
    organize.create_folder(g, "Work/2024")  # creates Work too, which holds no mail itself
    file_into(g, store, "notifications@github.com", "Work/2024")
    s = [x for x in organize.suggest_merges(store, fake.ME, label_map(g)) if x["kind"] == "nested-singletons"]
    assert len(s) == 1 and s[0]["into"]["name"] == "Work" and s[0]["merge"][0]["name"] == "Work/2024"
    assert s[0]["reason"] == "'Work' holds only 'Work/2024'"


def test_small_folders_only_when_there_are_many(env):  # noqa: F811
    mb, g, store = env
    organize.create_folder(g, "Projects/Alpha")
    file_into(g, store, "deals@megastore.com", "Projects")
    file_into(g, store, "promo@fashionhub.com", "Projects/Alpha")
    organize.create_folder(g, "Projects/Beta")  # empty
    one = next(m["id"] for m in mb.messages.values() if "github.com" in str(m["payload"]))
    tiny = organize.create_folder(g, "Projects/Tiny")  # one email from a sender found nowhere else
    g.batch_modify([one], add=[tiny])
    store.set_labels([one], add=[tiny])
    assert "small" not in kinds(organize.suggest_merges(store, fake.ME, label_map(g)))  # few folders: small ones are fine
    for i in range(10):
        organize.create_folder(g, f"Filler {chr(65 + i)} {i}x")
    small = [x for x in organize.suggest_merges(store, fake.ME, label_map(g)) if x["kind"] == "small" and x["into"]["name"] == "Projects"]
    assert len(small) == 1
    assert {m["name"] for m in small[0]["merge"]} == {"Projects/Beta", "Projects/Tiny"}  # both go to their parent, in one suggestion
    assert small[0]["reason"] == "'Projects/Beta' and 'Projects/Tiny' each have 3 emails or fewer"


def test_each_label_once_and_system_labels_ignored(env):  # noqa: F811
    _, g, store = env
    file_into(g, store, "orders@shopfast.com", "Receipts")
    file_into(g, store, "orders@shopfast.com", "receipt")  # similar name AND same senders: one suggestion only
    out = organize.suggest_merges(store, fake.ME, label_map(g))
    seen = [out_s["into"]["id"] for out_s in out] + [m["id"] for s in out for m in s["merge"]]
    assert len(seen) == len(set(seen))
    assert all(x.startswith("Label_") for x in seen)
    assert len(out) == 1 and out[0]["kind"] == "similar-names"
    scores = [s["score"] for s in out]
    assert scores == sorted(scores, reverse=True)


def test_merge_many(env):  # noqa: F811
    mb, g, store = env
    file_into(g, store, "orders@shopfast.com", "Receipts")
    file_into(g, store, "billing@utilityco.com", "Old receipts")
    file_into(g, store, "offers@travelnow.com", "Receipts 2023")
    into, a, b = lid(g, "Receipts"), lid(g, "Old receipts"), lid(g, "Receipts 2023")
    store.add_rule("sender", "billing@utilityco.com", "Old receipts", True, False, None, None, None)
    before = len(store.actions())
    r = organize.merge_many(g, store, into, [a, b])
    assert r["moved"] == 30 + 90 and set(r["deleted"]) == {"Old receipts", "Receipts 2023"}
    assert a not in mb.labels and b not in mb.labels
    assert sum(into in m["labelIds"] for m in mb.messages.values()) == 45 + 30 + 90
    assert store.rules()[0]["folder"] == "Receipts"  # rules follow the merge
    assert len(store.actions()) == before + 1  # one combined history entry
    assert "Old receipts" in store.actions()[0]["detail"]


def test_merge_many_refusals(env):  # noqa: F811
    _, g, store = env
    file_into(g, store, "orders@shopfast.com", "Receipts")
    into = lid(g, "Receipts")
    with pytest.raises(organize.OrganizeError, match="into itself"):
        organize.merge_many(g, store, into, [into])
    with pytest.raises(organize.OrganizeError, match="no such folder"):
        organize.merge_many(g, store, into, ["INBOX"])
    with pytest.raises(organize.OrganizeError, match="no such folder"):
        organize.merge_many(g, store, into, ["Label_999"])
    with pytest.raises(organize.OrganizeError, match="at least one"):
        organize.merge_many(g, store, into, [])


def test_folder_overview(env):  # noqa: F811
    mb, g, store = env
    file_into(g, store, "orders@shopfast.com", "Receipts")
    organize.create_folder(g, "Empty one")
    one = next(iter(mb.messages))
    tiny = organize.create_folder(g, "Tiny")
    g.batch_modify([one], add=[tiny])
    store.set_labels([one], add=[tiny])
    o = organize.folder_overview(store, label_map(g))
    assert o["count"] == 3
    assert [x["name"] for x in o["empty"]] == ["Empty one"]
    assert [x["name"] for x in o["small"]] == ["Tiny"]
    assert o["largest"][0] == {"id": lid(g, "Receipts"), "name": "Receipts", "count": 45}
