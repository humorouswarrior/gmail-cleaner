"""Archive and Trash clean-up: summaries, the Trash read live (paged, cached), restoring with undo."""

import time

from gmail_cleaner import actions, cleanup, fake
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def test_archive_summary(env):  # noqa: F811
    _, _, store = env
    s = cleanup.archive_summary(store, fake.ME)
    with store.db() as c:
        expected = c.execute(
            "SELECT COUNT(*) FROM messages WHERE labels NOT LIKE '% INBOX %' AND labels NOT LIKE '% SENT %' AND from_addr != ?",
            (fake.ME,),
        ).fetchone()[0]
    assert s["total"] == expected > 0
    assert sum(b["count"] for b in s["by_age"]) == s["total"]
    assert [b["bucket"] for b in s["by_age"]] == ["<1 month", "1–6 months", "6–12 months", "1–2 years", "2+ years"]
    assert s["only_archived"]["count"] == s["total"]  # nothing is in a folder yet
    assert s["by_sender"][0]["count"] >= s["by_sender"][-1]["count"]


def test_only_archived_excludes_foldered_mail(env):  # noqa: F811
    mb, g, store = env
    before = cleanup.archive_summary(store, fake.ME)
    p = actions.plan(store, "move", ["deals@megastore.com"], label="Shopping")
    actions.apply(g, store, p)
    after = cleanup.archive_summary(store, fake.ME)
    assert after["total"] == before["total"] + len(p.ids)  # moved out of the inbox: archived now
    assert after["only_archived"]["count"] < after["total"]
    assert after["by_folder"] and after["by_folder"][0]["count"] >= len(p.ids) // 2


def test_label_info_and_trash_summary(env):  # noqa: F811
    mb, g, store = env
    assert g.label_info("TRASH")["messagesTotal"] == 0
    p = actions.plan(store, "trash", ["promo@fashionhub.com"])
    actions.apply(g, store, p)
    info = g.label_info("TRASH")
    assert info["messagesTotal"] == len(p.ids) and info["messagesUnread"] > 0
    s = cleanup.trash_summary(g, fake.ME)
    assert s["count"] == len(p.ids) and s["auto_delete_days"] == 30 and s["gmail_url"].endswith("#trash")
    # an inbox count doesn't include what's in the Trash
    assert g.label_info("INBOX")["messagesTotal"] == sum(1 for m in mb.messages.values() if "INBOX" in m["labelIds"] and "TRASH" not in m["labelIds"])


def test_include_spam_trash(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "trash", ["offers@travelnow.com"]))
    trashed = {m["id"] for m in mb.messages.values() if "TRASH" in m["labelIds"]}
    assert not trashed & set(g.list_ids())  # normal listings leave the Trash out
    assert trashed <= set(g.list_ids(include_spam_trash=True))
    assert set(g.list_ids(label="TRASH", include_spam_trash=True)) == trashed


def test_trash_pages_and_cache(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "trash", ["promo@fashionhub.com"]))
    n = cleanup.trash_summary(g, fake.ME)["count"]
    first = cleanup.trash_page(g, fake.ME, limit=40, store=store)
    assert len(first["rows"]) == 40 and first["next_page_token"] and first["total_estimate"] == n
    dates = [r["date"] for r in first["rows"]]
    assert dates == sorted(dates, reverse=True)  # newest first
    row = first["rows"][0]
    assert row["from_addr"] == "promo@fashionhub.com" and row["subject"] and "#trash/" in row["gmail_url"]
    rest = cleanup.trash_page(g, fake.ME, page_token=first["next_page_token"], limit=100, store=store)
    assert {r["id"] for r in first["rows"]}.isdisjoint(r["id"] for r in rest["rows"])
    # reopening the first page reads only its ids from Gmail: the metadata comes from the cache
    calls = []
    orig = g._call
    g._call = lambda method, path, **kw: (calls.append(path), orig(method, path, **kw))[1]
    again = cleanup.trash_page(g, fake.ME, limit=40, store=store)
    assert [r["id"] for r in again["rows"]] == [r["id"] for r in first["rows"]]
    assert calls == ["/messages"]
    # without a store it still works (no cache)
    assert len(cleanup.trash_page(g, fake.ME, limit=5)["rows"]) == 5
    assert cleanup.trash_page(g, fake.ME, limit=1000)["rows"]  # limit capped at 100


def test_trash_cache_expires(env):  # noqa: F811
    _, g, store = env
    actions.apply(g, store, actions.plan(store, "trash", ["offers@travelnow.com"]))
    cleanup.trash_page(g, fake.ME, limit=10, store=store)
    with store.db() as c:
        c.execute("UPDATE trash_cache SET fetched = ?", (time.time() - 2 * 86400,))
    cleanup._ensure_cache(store)
    with store.db() as c:
        assert c.execute("SELECT COUNT(*) FROM trash_cache").fetchone()[0] == 0


def test_restore_and_undo(env):  # noqa: F811
    mb, g, store = env
    p = actions.plan(store, "trash", ["offers@travelnow.com"])
    actions.apply(g, store, p)
    page = cleanup.trash_page(g, fake.ME, limit=5, store=store)
    ids = [r["id"] for r in page["rows"]]
    r = cleanup.restore(g, store, ids)
    assert r["restored"] == 5 and all("TRASH" not in mb.messages[i]["labelIds"] for i in ids)
    assert set(ids) <= store.known_ids()  # back in the cache
    assert store.actions()[0]["kind"] == "restore" and store.actions()[0]["undoable"]
    actions.undo(g, store, r["action_id"])
    assert all("TRASH" in mb.messages[i]["labelIds"] for i in ids)  # undo: back in the Trash
    assert not set(ids) & store.known_ids()


def test_trash_senders(env):  # noqa: F811
    _, g, store = env
    actions.apply(g, store, actions.plan(store, "trash", ["offers@travelnow.com"]))
    actions.apply(g, store, actions.plan(store, "trash", ["promo@fashionhub.com"]))
    top = cleanup.trash_senders(g, fake.ME, max_messages=500, store=store)
    assert [x["from_addr"] for x in top[:2]] == ["promo@fashionhub.com", "offers@travelnow.com"]
