"""Quick wins, storage, domains, links, export; and the fake Gmail's search, which they rely on."""

import csv
import io
import json

import pytest

from gmail_cleaner import actions, fake, insights
from gmail_cleaner.gmail import GmailError, explain
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def test_quick_wins(env):  # noqa: F811
    mb, g, store = env
    wins = {w["id"]: w for w in insights.quick_wins(store, fake.ME)}
    assert set(wins) >= {"ignored-lists", "dead-lists", "old-promotions", "inbox-notifications", "big-old"}
    assert "news@techweekly.io" in wins["ignored-lists"]["senders"] and wins["ignored-lists"]["unsubscribe"]
    assert "hello@designletter.co" not in wins["ignored-lists"]["senders"]  # a list you read
    assert wins["dead-lists"]["senders"] == ["updates@oldforum.net"]
    assert "notifications@github.com" in wins["inbox-notifications"]["senders"]
    assert wins["big-old"]["action"] is None  # big attachments are reviewed, never bulk-trashed
    for w in wins.values():  # nobody you write to, nothing protected
        assert "alex.morgan@gmail.com" not in w.get("senders", [])
    sizes = [w["bytes"] for w in insights.quick_wins(store, fake.ME)]
    assert sizes == sorted(sizes, reverse=True)


def test_quick_win_queries_match_what_they_promise(env):  # noqa: F811
    mb, g, store = env
    w = next(x for x in insights.quick_wins(store, fake.ME) if x["id"] == "old-promotions")
    p = actions.plan_query(g, store, w["action"]["kind"], w["action"]["query"])
    assert len(p.ids) + p.skipped["starred"] + p.skipped["important"] == w["messages"]
    assert all("CATEGORY_PROMOTIONS" in mb.messages[i]["labelIds"] for i in p.ids)


def test_fake_gmail_refuses_unknown_search_terms(env):  # noqa: F811
    _, g, _ = env
    with pytest.raises(GmailError, match="Invalid search term"):
        list(g.list_ids(query="has:attachment"))
    assert list(g.list_ids(query="in:inbox -is:unread older_than:6m"))  # supported terms work


def test_storage_and_domains(env):  # noqa: F811
    _, _, store = env
    s = insights.storage(store, fake.ME)
    assert s["total_bytes"] > 0 and s["by_year"] and s["by_category"][0]["bytes"] >= s["by_category"][-1]["bytes"]
    assert sum(y["messages"] for y in s["by_year"]) == store.count() - len(store.message_ids(fake.ME))
    d = {x["domain"]: x for x in insights.domains(store, fake.ME)}
    assert d["github.com"]["n"] == 300 and d["cloud.com"]["addresses"] == ["no-reply@accounts.cloud.com"]
    assert insights.base_domain("mail.news.shop.com") == "shop.com"
    assert insights.base_domain("mail.shop.co.uk") == "shop.co.uk"


def test_gmail_link_and_export(env):  # noqa: F811
    _, _, store = env
    link = insights.gmail_link("me@example.com", "from:a@b.com")
    assert link == "https://mail.google.com/mail/?authuser=me%40example.com#search/from%3Aa%40b.com"
    rows = list(csv.DictReader(io.StringIO(insights.export_csv(store, fake.ME))))
    assert len(rows) >= 15 and rows[0]["sender"] and rows[0]["suggestion"]


def test_errors_say_what_to_do():
    assert "gmail-cleaner auth" in explain(403, "Request had insufficient authentication scopes.")
    assert "step 2" in explain(403, "Gmail API has not been used in project 123 before or it is disabled.")
    assert "gmail-cleaner auth" in explain(401, "Invalid Credentials")
    assert explain(400, "Bad thing") == "Bad thing"


# ---------- Gmail's rate limits (found on a real account: a new project's per-minute quota) ----------


class _Resp:
    def __init__(self, status, text="", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}
        self.content = text.encode()

    def json(self):
        return json.loads(self.text)


class _FlakySession:
    """Answers with Gmail's real quota error `fail` times, then succeeds."""

    QUOTA = json.dumps(
        {
            "error": {
                "code": 403,
                "message": "Quota exceeded for quota metric 'Total Query Cost' and limit "
                "'Units per minute per user' of service 'gmail.googleapis.com'",
                "errors": [{"reason": "rateLimitExceeded"}],
            }
        }
    )

    def __init__(self, fail):
        self.fail, self.calls = fail, 0

    def request(self, method, url, **kw):
        self.calls += 1
        if self.calls <= self.fail:
            return _Resp(403, self.QUOTA, {"Retry-After": "0"})
        return _Resp(200, '{"emailAddress": "me@example.com"}')


def test_quota_errors_are_retried_and_slow_the_pace_down(monkeypatch):
    from gmail_cleaner import gmail as gm

    waits = []
    clock = [1000.0]
    monkeypatch.setattr(gm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gm.time, "sleep", lambda s: (waits.append(s), clock.__setitem__(0, clock[0] + s)))
    g = gm.Gmail(_FlakySession(fail=3), "https://gmail.test/gmail/v1/users/me", per_second=20)
    assert g.profile()["emailAddress"] == "me@example.com"
    assert g.gate.rate == 5  # 20 -> 10 -> 5: the third reply came within 10 s of the second (one burst)
    assert [w for w in waits if w >= 5] == [5.0, 10.0, 15.0]  # growing waits for a per-minute quota


def test_rate_recovers_after_successes():
    from gmail_cleaner.gmail import RateGate

    g = RateGate(20)
    g.slow_down()
    g.slow_down()  # same burst: counted once
    assert g.rate == 10
    g.last_slowdown -= 11  # a later burst
    g.slow_down()
    assert g.rate == 5
    for _ in range(100):
        g.success()
    assert g.rate == 6.25
    for _ in range(5000):
        g.success()
    assert g.rate == 20  # never above the starting rate


def test_rate_limit_detection():
    from gmail_cleaner.gmail import is_rate_limit

    assert is_rate_limit(429, "")
    assert is_rate_limit(403, _FlakySession.QUOTA)
    assert is_rate_limit(403, '{"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}')
    assert not is_rate_limit(403, "Request had insufficient authentication scopes.")


def test_statements_and_security_mail_are_never_offered_for_trash(env):  # noqa: F811
    """Found on a real mailbox: unread statements and alerts with unsubscribe links were in the "lists you don't open"."""
    _, _, store = env
    wins = {w["id"]: w for w in insights.quick_wins(store, fake.ME)}
    for wid in ("ignored-lists", "dead-lists"):
        for s in ("ecas@cdslstatement.com", "no-reply@accounts.google.com", "statements@securebank.com"):
            assert s not in wins.get(wid, {}).get("senders", []), (wid, s)
    assert "ecas@cdslstatement.com" in wins["finance-to-folder"]["senders"]
    assert wins["finance-to-folder"]["action"] == {"kind": "move", "senders": wins["finance-to-folder"]["senders"], "label": "Finance"}
    from gmail_cleaner import analyze

    rows = {r["from_addr"]: r for r in analyze.senders(store, fake.ME)}
    assert rows["ecas@cdslstatement.com"]["category"] == "finance" and rows["ecas@cdslstatement.com"]["suggestion"] == "archive"
    assert rows["no-reply@accounts.google.com"]["category"] == "security" and rows["no-reply@accounts.google.com"]["suggestion"] == "keep"
    assert rows["deals@megastore.com"]["suggestion"] == "unsubscribe"  # promotions still are


def test_finance_quick_win_moves_into_a_folder(env):  # noqa: F811
    mb, g, store = env
    w = next(x for x in insights.quick_wins(store, fake.ME) if x["id"] == "finance-to-folder")
    p = actions.plan(store, w["action"]["kind"], w["action"]["senders"], label=w["action"]["label"])
    r = actions.apply(g, store, p)
    fin = next(lab["id"] for lab in mb.labels.values() if lab["name"] == "Finance")
    assert all(fin in mb.messages[i]["labelIds"] and "INBOX" not in mb.messages[i]["labelIds"] for i in p.ids)
    actions.undo(g, store, r["action_id"])
    assert all("INBOX" in mb.messages[i]["labelIds"] for i in p.ids)


def test_trash_is_one_batch_request_and_undo_too(env):  # noqa: F811
    """504 one-by-one trash calls took over 2 minutes on a real account; batchModify does 1,000 per request."""
    mb, g, store = env
    calls = []
    orig = g._call
    g._call = lambda method, path, **kw: (calls.append((method, path)), orig(method, path, **kw))[1]
    p = actions.plan(store, "trash", ["promo@fashionhub.com"])
    r = actions.apply(g, store, p)
    assert len(p.ids) > 100 and [c for c in calls if "trash" in c[1] or "batchModify" in c[1]] == [("POST", "/messages/batchModify")]
    assert all("TRASH" in mb.messages[i]["labelIds"] for i in p.ids)
    calls.clear()
    actions.undo(g, store, r["action_id"])
    assert all("TRASH" not in mb.messages[i]["labelIds"] for i in p.ids)
    assert ("POST", "/messages/batchModify") in calls and not any(c[1].endswith("/untrash") for c in calls)


def test_labels_are_cached_but_refreshed_after_changes(env):  # noqa: F811
    _, g, _ = env
    calls = []
    orig = g._call
    g._call = lambda method, path, **kw: (calls.append(path), orig(method, path, **kw))[1]
    g.labels()
    g.labels()
    assert calls.count("/labels") == 1
    g.ensure_label("Brand new")
    assert any(lab["name"] == "Brand new" for lab in g.labels())
