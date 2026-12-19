"""Filters over the local cache: every criterion, combinations, paging, safety, the Gmail-search form, saved views."""

import time

import pytest

from gmail_cleaner import actions, fake, filters
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)

ME = fake.ME
DAY = 86400


def rows(store, spec, **kw):
    return filters.run(store, ME, spec, limit=500, **kw)


def all_rows(store, spec, sort="date_desc"):
    out, offset = [], 0
    while True:
        page = filters.run(store, ME, spec, sort=sort, limit=500, offset=offset)
        out += page["rows"]
        offset += 500
        if offset >= page["total"]:
            return out


def db(store, sql, *args):
    with store.db() as c:
        return c.execute(sql, args).fetchall()


# ---------- criteria ----------


def test_no_criteria_is_everything_but_your_own_sent_mail(env):  # noqa: F811
    _, _, store = env
    r = filters.run(store, ME, {})
    n, size = db(store, "SELECT COUNT(*), SUM(size) FROM messages WHERE from_addr != ?", ME)[0]
    assert r["total"] == n and r["total_bytes"] == size and len(r["rows"]) == 100
    assert all(x["from_addr"] != ME for x in all_rows(store, {}))
    mine = filters.run(store, ME, {"from": ME})
    assert mine["total"] == len(store.message_ids(ME)) > 0  # unless you ask for it


def test_row_shape(env):  # noqa: F811
    _, _, store = env
    row = filters.run(store, ME, {"from": "deals@megastore.com"}, limit=1)["rows"][0]
    assert set(row) == {
        "id",
        "thread_id",
        "from_addr",
        "from_name",
        "subject",
        "snippet",
        "date",
        "size",
        "labels",
        "unread",
        "starred",
        "important",
        "category",
        "gmail_url",
    }
    assert row["category"] == "promotions" and isinstance(row["labels"], list)
    assert row["gmail_url"] == f"https://mail.google.com/mail/?authuser=you%40example.com#all/{row['thread_id']}"


def test_from_matches_address_or_name(env):  # noqa: F811
    _, _, store = env
    by_addr = rows(store, {"from": "MEGASTORE.com"})
    by_name = rows(store, {"from": "megastore"})
    assert by_addr["total"] == 260 and by_name["total"] == 260
    assert rows(store, {"from": "Tech Weekly"})["total"] == 160  # display name only


def test_domain_includes_subdomains_only(env):  # noqa: F811
    mb, g, store = env
    from gmail_cleaner import sync

    mb.add("news@mail.github.com", "Subdomain sender")
    mb.add("x@notgithub.com", "Look-alike domain")
    sync.sync(g, store)
    r = all_rows(store, {"domain": "@GitHub.com."})
    addrs = {x["from_addr"] for x in r}
    assert addrs == {"notifications@github.com", "news@mail.github.com"}


def test_subject(env):  # noqa: F811
    _, _, store = env
    r = all_rows(store, {"subject": "monthly STATEMENT"})
    assert len(r) == 60 and all("statement" in x["subject"].lower() for x in r)


def test_dates(env):  # noqa: F811
    _, _, store = env
    now = time.time()
    old = all_rows(store, {"older_than_days": 365})
    assert old and all(x["date"] < now - 365 * DAY + 5 for x in old)
    new = all_rows(store, {"newer_than_days": 30})
    assert new and all(x["date"] >= now - 30 * DAY - 5 for x in new)
    total = rows(store, {})["total"]
    assert rows(store, {"older_than_days": 365})["total"] + rows(store, {"newer_than_days": 365})["total"] == total
    day = time.strftime("%Y-%m-%d", time.gmtime(now - 200 * DAY))
    before, after = rows(store, {"before": day})["total"], rows(store, {"after": day})["total"]
    assert before + after == total and before > 0 and after > 0  # after is inclusive, before exclusive


def test_sizes_in_decimal_mb(env):  # noqa: F811
    _, _, store = env
    big = all_rows(store, {"larger_mb": 10})
    assert big and all(x["size"] > 10_000_000 for x in big)
    assert {x["size"] for x in big} >= {24_000_000, 18_000_000}
    small = all_rows(store, {"smaller_mb": 0.01})
    assert small and all(x["size"] < 10_000 for x in small)
    assert rows(store, {"larger_mb": 0.5, "smaller_mb": 0.1})["total"] == 0


def test_status_flags(env):  # noqa: F811
    _, _, store = env
    for key, label in (("unread", "UNREAD"), ("starred", "STARRED"), ("important", "IMPORTANT"), ("in_inbox", "INBOX")):
        yes, no = all_rows(store, {key: True}), all_rows(store, {key: False})
        assert yes and no, key
        assert all(label in x["labels"] for x in yes) and all(label not in x["labels"] for x in no)
        assert len(yes) + len(no) == rows(store, {})["total"]
    assert all(x["starred"] for x in all_rows(store, {"starred": True}))


def test_has_unsubscribe_and_wrote_to(env):  # noqa: F811
    _, _, store = env
    subs = {x["from_addr"] for x in all_rows(store, {"has_unsubscribe": True})}
    assert "news@techweekly.io" in subs and "alex.morgan@gmail.com" not in subs
    nosubs = {x["from_addr"] for x in all_rows(store, {"has_unsubscribe": False})}
    assert "notifications@github.com" in nosubs and "news@techweekly.io" not in nosubs
    people = {x["from_addr"] for x in all_rows(store, {"wrote_to": True})}
    assert people == {"alex.morgan@gmail.com", "priya.sharma@example.org"}
    others = {x["from_addr"] for x in all_rows(store, {"wrote_to": False})}
    assert not people & others and "deals@megastore.com" in others


def test_category(env):  # noqa: F811
    _, _, store = env
    promos = all_rows(store, {"category": "promotions"})
    assert promos and all(x["category"] == "promotions" for x in promos)
    social = all_rows(store, {"category": "Social"})
    assert {x["from_addr"] for x in social} == {"noreply@social.app"}
    primary = all_rows(store, {"category": "primary"})
    assert primary and all(not any(lab.startswith("CATEGORY_") for lab in x["labels"]) for x in primary)
    assert rows(store, {"category": "forums"})["total"] == 0


def test_label_ids(env):  # noqa: F811
    mb, g, store = env
    actions.apply(g, store, actions.plan(store, "label", ["orders@shopfast.com"], label="Receipts"))
    lid = next(lab["id"] for lab in mb.labels.values() if lab["name"] == "Receipts")
    r = all_rows(store, {"label_ids": [lid]})
    assert len(r) == 45 and {x["from_addr"] for x in r} == {"orders@shopfast.com"}
    assert rows(store, {"label_ids": [lid, "STARRED"]})["total"] == 0  # every label must match
    assert rows(store, {"label_ids": lid})["total"] == 45  # a single id is accepted too


def test_suggestion_and_ai_category(env):  # noqa: F811
    _, _, store = env
    unsub = {x["from_addr"] for x in all_rows(store, {"suggestion": "unsubscribe"})}
    assert "news@techweekly.io" in unsub and "alex.morgan@gmail.com" not in unsub
    assert rows(store, {"ai_category": "marketing"})["total"] == 0  # nothing classified yet
    store.set_ai("deals@megastore.com", "marketing", "unsubscribe", "Sales and offers.", "test")
    store.set_ai("promo@fashionhub.com", "marketing", "unsubscribe", "Fashion promotions.", "test")
    r = all_rows(store, {"ai_category": "Marketing"})
    assert {x["from_addr"] for x in r} == {"deals@megastore.com", "promo@fashionhub.com"}
    both = all_rows(store, {"ai_category": "marketing", "suggestion": "unsubscribe"})
    assert {x["from_addr"] for x in both} <= {"deals@megastore.com", "promo@fashionhub.com"}


# ---------- combinations, sorting, paging ----------


def test_combined_criteria(env):  # noqa: F811
    _, _, store = env
    r = all_rows(store, {"domain": "megastore.com", "unread": True, "older_than_days": 180, "category": "promotions"})
    assert r
    now = time.time()
    for x in r:
        assert x["from_addr"] == "deals@megastore.com" and x["unread"] and x["date"] < now - 180 * DAY + 5
    assert len(r) < rows(store, {"domain": "megastore.com"})["total"]


def test_sorts(env):  # noqa: F811
    _, _, store = env
    spec = {"category": "promotions"}
    d = [x["date"] for x in rows(store, spec, sort="date_desc")["rows"]]
    assert d == sorted(d, reverse=True)
    a = [x["date"] for x in rows(store, spec, sort="date_asc")["rows"]]
    assert a == sorted(a)
    s = [x["size"] for x in rows(store, spec, sort="size_desc")["rows"]]
    assert s == sorted(s, reverse=True)
    s = [x["size"] for x in rows(store, spec, sort="size_asc")["rows"]]
    assert s == sorted(s)
    f = [x["from_addr"] for x in rows(store, spec, sort="sender")["rows"]]
    assert f == sorted(f)
    with pytest.raises(filters.FilterError, match="sort"):
        filters.run(store, ME, spec, sort="random")


def test_paging_and_totals(env):  # noqa: F811
    _, _, store = env
    spec = {"has_unsubscribe": True}
    first = filters.run(store, ME, spec, limit=50)
    second = filters.run(store, ME, spec, limit=50, offset=50)
    assert len(first["rows"]) == 50 and len(second["rows"]) == 50
    assert not {x["id"] for x in first["rows"]} & {x["id"] for x in second["rows"]}
    assert first["total"] == second["total"]
    everything = all_rows(store, spec)
    assert len(everything) == first["total"] and sum(x["size"] for x in everything) == first["total_bytes"]
    assert len(filters.run(store, ME, spec, limit=10_000)["rows"]) == 500  # capped
    assert filters.run(store, ME, spec, limit=10, offset=10**6)["rows"] == []


def test_ids_match_run(env):  # noqa: F811
    _, _, store = env
    for spec in ({}, {"category": "promotions"}, {"wrote_to": False, "unread": True}, {"suggestion": "archive"}):
        got = filters.ids(store, ME, spec)
        assert len(got) == len(set(got)) == filters.run(store, ME, spec)["total"]
        assert set(got) == {x["id"] for x in all_rows(store, spec)}


def test_ids_feed_a_plan_with_the_usual_guardrails(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    mb, g, store = env
    spec = {"from": "alex.morgan@gmail.com"}
    ids = filters.ids(store, ME, spec)
    assert ids
    p = actions.plan(store, "archive", ["alex.morgan@gmail.com"])
    assert p.ids == [] and p.refused  # people you write to stay protected however they're reached


# ---------- validation and safety ----------


@pytest.mark.parametrize(
    "spec, msg",
    [
        ({"color": "red"}, "unknown"),
        ({"from": 5}, "text"),
        ({"older_than_days": -1}, "0 or more"),
        ({"older_than_days": 1.5}, "whole number"),
        ({"older_than_days": "soon"}, "whole number"),
        ({"larger_mb": -2}, "0 MB or more"),
        ({"larger_mb": "big"}, "number"),
        ({"unread": "maybe"}, "true or false"),
        ({"after": "2026-13-01"}, "date"),
        ({"before": "yesterday"}, "date"),
        ({"after": "2026-05-01", "before": "2026-04-01"}, "earlier"),
        ({"category": "spam"}, "category"),
        ({"suggestion": "delete"}, "suggestion"),
        ({"ai_category": "urgent"}, "ai_category"),
        ({"label_ids": ["INBOX; DROP TABLE messages"]}, "label ids"),
        ({"subject": "x" * 201}, "too long"),
        ("from:me", "object"),
    ],
)
def test_validate_errors(spec, msg):
    with pytest.raises(filters.FilterError, match=msg):
        filters.validate(spec)


def test_validate_normalises():
    assert filters.validate(None) == {}
    assert filters.validate(
        {
            "from": "  Shop ",
            "subject": "",
            "unread": None,
            "starred": "yes",
            "older_than_days": "30",
            "larger_mb": "2.5",
            "domain": "@Mail.Shop.com.",
            "category": "Promotions",
            "label_ids": ["B", "A", "B"],
        }
    ) == {
        "from": "Shop",
        "starred": True,
        "older_than_days": 30,
        "larger_mb": 2.5,
        "domain": "mail.shop.com",
        "category": "promotions",
        "label_ids": ["A", "B"],
    }


def test_text_is_matched_literally(env):  # noqa: F811
    mb, g, store = env
    from gmail_cleaner import sync

    mb.add("odd@example.com", "100% off_today 'quoted' \"double\" \\back")
    sync.sync(g, store)
    total = rows(store, {})["total"]
    for probe in ("' OR '1'='1", "%' --", "x' OR subject LIKE '%"):  # injection attempts match nothing
        assert rows(store, {"subject": probe})["total"] == 0, probe
    for text in ("%", "_", "'", '"', "\\", "100% off_today"):
        r = all_rows(store, {"subject": text})
        assert r and all(text.lower() in x["subject"].lower() for x in r), text  # matched literally, not as a wildcard
        assert "odd@example.com" in {x["from_addr"] for x in r}, text
    assert rows(store, {"subject": "100% off_today"})["total"] == 1
    assert rows(store, {"from": "' OR 1=1 --"})["total"] == 0
    assert rows(store, {})["total"] == total  # nothing was harmed
    assert rows(store, {"subject": "%%%"})["total"] == 0


# ---------- the Gmail-search form ----------


def test_to_gmail_query():
    q, missing = filters.to_gmail_query(
        {
            "from": "Tech Weekly",
            "domain": "megastore.com",
            "subject": "flash sale",
            "older_than_days": 30,
            "newer_than_days": 400,
            "after": "2025-01-01",
            "before": "2026-02-01",
            "larger_mb": 1.5,
            "smaller_mb": 20,
            "unread": True,
            "starred": False,
            "important": False,
            "in_inbox": True,
            "category": "promotions",
            "label_ids": ["Label_3", "STARRED"],
        },
        labels={"Label_3": "Shopping/Deals Old"},
    )
    assert q == (
        'from:"Tech Weekly" from:@megastore.com subject:"flash sale" older_than:30d newer_than:400d after:2025/01/01 '
        "before:2026/02/01 larger:1500000 smaller:20000000 is:unread -is:starred -is:important in:inbox "
        "category:promotions label:shopping-deals-old label:starred"
    )
    assert missing == []


def test_to_gmail_query_lists_what_it_cannot_express():
    q, missing = filters.to_gmail_query(
        {"from": "a@b.com", "has_unsubscribe": True, "wrote_to": False, "suggestion": "trash", "ai_category": "marketing", "label_ids": ["Label_99"]}
    )
    assert q == "from:a@b.com"
    assert missing == ["label_ids (Label_99)", "has_unsubscribe", "wrote_to", "suggestion", "ai_category"]
    assert filters.to_gmail_query({}) == ("", [])
    assert filters.to_gmail_query({"subject": 'say "hi" (now)'})[0] == 'subject:"say hi (now)"'


# ---------- saved views ----------


def test_views_round_trip(env):  # noqa: F811
    _, _, store = env
    assert filters.views(store) == []
    saved = filters.save_view(store, "  Old promos ", {"category": "promotions", "older_than_days": "365", "unread": None})
    assert saved == {"name": "Old promos", "spec": {"category": "promotions", "older_than_days": 365}}
    filters.save_view(store, "Big", {"larger_mb": 10})
    v = filters.views(store)
    assert [x["name"] for x in v] == ["Big", "Old promos"] and v[1]["spec"] == {"category": "promotions", "older_than_days": 365}
    assert v[0]["created"] > 0
    filters.save_view(store, "Big", {"larger_mb": 5})  # same name replaces
    assert next(x for x in filters.views(store) if x["name"] == "Big")["spec"] == {"larger_mb": 5.0}
    assert filters.delete_view(store, "Big") and not filters.delete_view(store, "Big")
    assert [x["name"] for x in filters.views(store)] == ["Old promos"]
    with pytest.raises(filters.FilterError):
        filters.save_view(store, " ", {})
    with pytest.raises(filters.FilterError):
        filters.save_view(store, "Bad", {"nope": 1})
    assert filters.run(store, ME, filters.views(store)[0]["spec"])["total"] > 0
