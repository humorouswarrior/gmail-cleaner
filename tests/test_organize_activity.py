"""Folder suggestions learnt from activity: past filing (sender and domain), rules, reading and replies."""

from gmail_cleaner import actions, fake, organize
from tests.test_engine import env, template  # noqa: F401  (shared fixtures)


def lid_of(mb, name):
    return next(lab["id"] for lab in mb.labels.values() if lab["name"] == name)


def names(mb):
    return {lab["id"]: lab["name"] for lab in mb.labels.values()}


def by_sender(structure):
    return {s["address"]: (f["folder"], s) for f in structure for s in f["senders"]}


def file_some(g, store, sender, folder, n):
    """Simulate the user filing `n` of a sender's emails into `folder` in the past."""
    ids = store.message_ids(sender)[:n]
    p = actions.Plan("label", [sender], ids, {"starred": 0, "important": 0}, {}, folder)
    actions.apply(g, store, p)
    return ids


def test_past_filing_wins_and_counts_only_unfiled_mail(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "promo@fashionhub.com", "Bills", 12)
    s = by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))
    folder, entry = s["promo@fashionhub.com"]
    assert folder == "Bills" and entry["source"] == "history" and entry["confidence"] == "high"
    assert entry["reason"] == "you filed 12 of their 180 emails under Bills"
    assert entry["count"] == 180 - 12  # only what's left to file


def test_fully_filed_senders_need_no_suggestion(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "orders@shopfast.com", "Orders", 1000)
    assert "orders@shopfast.com" not in by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))


def test_most_used_folder_wins_ties_by_recency(env):  # noqa: F811
    mb, g, store = env
    ids = store.message_ids("deals@megastore.com")
    with store.db() as c:
        dated = sorted(ids, key=lambda i: c.execute("SELECT date FROM messages WHERE id=?", (i,)).fetchone()[0])
    old, new = dated[:3], dated[-3:]
    actions.apply(g, store, actions.Plan("label", ["x"], old, {}, {}, "Old shop"))
    actions.apply(g, store, actions.Plan("label", ["x"], new, {}, {}, "New shop"))
    assert by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))["deals@megastore.com"][0] == "New shop"


def test_domain_history(env):  # noqa: F811
    mb, g, store = env
    mb.add("receipts@megastore.com", "Your receipt", labels=["INBOX"], record=True)
    mb.add("receipts@megastore.com", "Your receipt", labels=["INBOX"], record=True)
    mb.add("receipts@megastore.com", "Your receipt", labels=["INBOX"], record=True)
    from gmail_cleaner import sync

    sync.sync(g, store)
    file_some(g, store, "deals@megastore.com", "Shopping/MegaStore", 1000)
    folder, entry = by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))["receipts@megastore.com"]
    assert folder == "Shopping/MegaStore" and entry["source"] == "history"
    assert entry["reason"] == "you file megastore.com mail under Shopping/MegaStore"


def test_rules_suggest_their_folder(env):  # noqa: F811
    mb, g, store = env
    store.add_rule("domain", "travelnow.com", "Trips", True, False, None, None, None)  # a rule whose mail isn't filed yet
    folder, entry = by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))["offers@travelnow.com"]
    assert folder == "Trips" and entry["source"] == "rule" and entry["reason"] == "your rule files this under Trips"


def test_people_you_write_to_and_mail_you_read_stay(env):  # noqa: F811
    mb, g, store = env
    s = by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))
    assert "alex.morgan@gmail.com" not in s  # you write to them
    # a newsletter read almost fully stays in the inbox
    ids = store.message_ids("hello@designletter.co")
    actions.apply(g, store, actions.Plan("read", ["hello@designletter.co"], ids, {}, {}))
    assert "hello@designletter.co" not in by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))
    # ...unless you filed some of it before
    file_some(g, store, "hello@designletter.co", "Reading", 5)
    assert by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))["hello@designletter.co"][0] == "Reading"


def test_system_labels_are_not_history(env):  # noqa: F811
    mb, g, store = env
    s = by_sender(organize.suggest_structure(store, fake.ME, labels=names(mb)))
    assert all(e["source"] != "history" for _, e in s.values())  # only CATEGORY_/INBOX/UNREAD labels so far
    assert not any(f.startswith(("CATEGORY_", "INBOX", "IMPORTANT")) for f, _ in s.values())


def test_history_folders_come_first_and_sources_are_counted(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "billing@utilityco.com", "Utilities", 5)
    st = organize.suggest_structure(store, fake.ME, labels=names(mb))
    assert st[0]["folder"] == "Utilities" and st[0]["source_counts"] == {"history": 1}
    rest = [f["count"] for f in st if not f["source_counts"].get("history")]
    assert rest == sorted(rest, reverse=True)
    assert all({"source", "confidence"} <= set(s) for f in st for s in f["senders"])


def test_without_label_names_ids_are_used(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "promo@fashionhub.com", "Bills", 12)
    assert by_sender(organize.suggest_structure(store, fake.ME))["promo@fashionhub.com"][0] == lid_of(mb, "Bills")


def test_recommend_for_sender(env):  # noqa: F811
    mb, g, store = env
    file_some(g, store, "promo@fashionhub.com", "Bills", 12)
    rec = organize.recommend_for_sender(store, fake.ME, "Promo@FashionHub.com", labels=names(mb))
    assert rec == {"folder": "Bills", "reason": "you filed 12 of their 180 emails under Bills", "source": "history", "confidence": "high"}
    assert organize.recommend_for_sender(store, fake.ME, "alex.morgan@gmail.com") is None
    assert organize.recommend_for_sender(store, fake.ME, "nobody@nowhere.example") is None
    assert organize.recommend_for_sender(store, fake.ME, "notifications@github.com")["source"] == "rules-of-thumb"
