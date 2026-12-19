"""The command line, run against the demo mailbox (the fake Gmail server)."""

import json

import pytest

from gmail_cleaner import cli, fake


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """run(*args) -> (exit code, stdout, stderr), all calls in a test sharing one demo mailbox."""
    monkeypatch.setattr(cli, "DEMO_DIR", str(tmp_path / "demo"))
    monkeypatch.setattr(cli, "_DEMO", {})
    monkeypatch.setenv("NO_COLOR", "1")

    def _run(*args):
        code = cli.main(["--demo", *args])
        out, err = capsys.readouterr()
        return code, out, err

    yield _run
    if "server" in cli._DEMO:
        cli._DEMO["server"].shutdown()
        cli._DEMO["server"].server_close()


def mailbox():
    return cli._DEMO["account"].gmail, cli._DEMO["account"].store


def test_sync_and_overview(run):
    code, out, _ = run("sync")
    assert code == 0 and "messages in the cache" in out
    code, out, _ = run("overview")
    assert code == 0 and fake.ME in out and "from mailing lists" in out
    code, out, _ = run("overview", "--json")
    assert json.loads(out)["n"] > 1500


def test_senders_table_and_json(run):
    code, out, _ = run("senders", "--limit", "5")
    lines = out.splitlines()
    assert code == 0 and lines[0].split()[:3] == ["SENDER", "EMAILS", "UNREAD"] and len(lines) == 6
    code, out, _ = run("senders", "--subscriptions", "--json", "--sort", "size")
    rows = json.loads(out)
    assert rows and all(r["has_unsubscribe"] for r in rows)
    assert rows[0]["size"] >= rows[-1]["size"]
    code, out, _ = run("senders", "--search", "nobody-matches-this")
    assert "No senders match" in out


def test_show_and_largest(run):
    code, out, _ = run("show", "news@techweekly.io")
    assert code == 0 and "Tech Weekly" in out and "suggestion: unsubscribe" in out and "one-click unsubscribe" in out
    code, out, err = run("show", "nobody@nowhere.example")
    assert code == 1 and "no mail from nobody@nowhere.example" in err
    code, out, _ = run("largest", "--limit", "2")
    assert "24.0 MB" in out  # the 24,000,000-byte wedding photos (decimal units, like the web app)


def test_actions_preview_and_confirmation(run):
    code, out, _ = run("archive", "deals@megastore.com", "--dry-run")
    assert code == 0 and "Plan:" in out and "Dry run: nothing changed" in out
    code, out, err = run("archive", "deals@megastore.com")  # stdin isn't a terminal: needs --yes
    assert code == 1 and "--yes" in err
    _, store = mailbox()
    assert store.message_ids("deals@megastore.com", "AND labels LIKE '% INBOX %'")  # nothing changed
    code, out, _ = run("archive", "deals@megastore.com", "--yes")
    assert code == 0 and "Undo with: gmail-cleaner undo" in out
    assert not store.message_ids("deals@megastore.com", "AND labels LIKE '% INBOX %'")
    aid = out.rsplit("undo ", 1)[1].strip()
    code, out, _ = run("history")
    assert code == 0 and "archive" in out and "yes" in out
    code, out, _ = run("undo", aid)
    assert code == 0 and "Undone" in out
    assert store.message_ids("deals@megastore.com", "AND labels LIKE '% INBOX %'")
    code, out, err = run("undo", aid)
    assert code == 1 and "already undone" in err


def test_guardrails_show_in_the_plan(run, monkeypatch):
    monkeypatch.setenv("GMAIL_CLEANER_PROTECT_PEOPLE", "1")  # the preference (off by default) under test
    code, out, _ = run("trash", "alex.morgan@gmail.com", "--dry-run")
    assert "refused alex.morgan@gmail.com: you have written to this address" in out and "Nothing to do" in out
    code, out, _ = run("archive", "statements@securebank.com", "--dry-run")
    assert "60 important skipped" in out
    code, out, _ = run("protect", "offers@travelnow.com")
    code, out, _ = run("archive", "offers@travelnow.com", "--dry-run")
    assert "refused offers@travelnow.com: protected" in out
    run("unprotect", "offers@travelnow.com")
    code, out, _ = run("archive", "offers@travelnow.com", "--dry-run", "--json")
    assert json.loads(out)["count"] > 0


def test_move_from_all_mail_and_by_domain_and_query(run):
    code, out, _ = run("move", "--domain", "megastore.com", "--folder", "Shopping", "--from", "all", "--yes")
    assert code == 0 and "Done:" in out
    g, store = mailbox()
    shop = next(lab["id"] for lab in g.labels() if lab["name"] == "Shopping")
    assert len(store.message_ids("deals@megastore.com")) == len(store.message_ids("deals@megastore.com", "AND labels LIKE ?", (f"% {shop} %",)))
    code, out, _ = run("move", "--query", "from:github.com", "--folder", "Dev/GitHub", "--yes")
    assert code == 0 and "Done:" in out
    code, out, err = run("move", "deals@megastore.com")
    assert code == 1 and "--folder" in err
    code, out, err = run("archive")
    assert code == 1 and "say which mail" in err
    code, out, err = run("move", "deals@megastore.com", "--folder", "X", "--from", "No such folder")
    assert code == 1 and "no folder called" in err


def test_folders(run):
    assert run("folder", "create", "Projects/2026")[0] == 0
    code, out, _ = run("folders")
    assert "Projects" in out and "  2026" in out  # a tree: the sub-folder is indented
    assert run("folder", "rename", "Projects", "Work")[0] == 0
    code, out, _ = run("folders", "--json")
    assert {"Work", "Work/2026"} <= {f["name"] for f in json.loads(out)}
    run("label", "orders@shopfast.com", "--folder", "Old", "--yes")
    run("folder", "create", "Receipts")
    code, out, err = run("folder", "delete", "Old")
    assert code == 1 and "holds 45 messages" in err
    code, out, _ = run("folder", "merge", "Old", "Receipts", "--yes")
    assert code == 0 and "45 messages" in out
    code, out, err = run("folder", "delete", "Inbox")
    assert code == 1 and "not a folder you can change" in err


def test_organize(run):
    code, out, _ = run("organize")
    assert code == 0 and "Finance" in out and "Newsletters" in out and "organize --apply" in out
    code, out, _ = run("organize", "--json")
    assert any(f["folder"] == "Receipts" for f in json.loads(out))
    code, out, err = run("organize", "--apply")
    assert code == 1 and "--yes" in err
    code, out, _ = run("organize", "--apply", "--yes")
    assert code == 0 and "messages moved" in out
    code, out, _ = run("rules")
    assert "sender: statements@securebank.com" in out


def test_rules_and_retention(run):
    code, out, _ = run(
        "rule",
        "add",
        "--domain",
        "github.com",
        "--folder",
        "Notifications/GitHub",
        "--keep-inbox",
        "--retention",
        "90",
        "--retention-action",
        "trash",
    )
    assert code == 0 and "Rule 1 added" in out
    code, out, _ = run("rules")
    assert "domain: github.com" in out and "trash after 90d" in out and "keep" in out
    code, out, _ = run("retention", "--dry-run")
    assert "Notifications/GitHub: would trash" in out
    code, out, _ = run("retention", "--json")
    assert json.loads(out)[0]["action_id"]
    code, out, err = run("rule", "add", "--sender", "a@b.c", "--folder", "X", "--retention", "5")
    assert code == 1 and "--retention-action" in err
    code, out, _ = run("rule", "delete", "1")
    assert code == 0 and "stopped" in out
    code, out, err = run("rule", "delete", "1")
    assert code == 1 and "no rule 1" in err


def test_unsubscribe_and_filter(run):
    code, out, _ = run("unsubscribe", "news@techweekly.io")
    assert code == 0 and "one-click unsubscribe from news@techweekly.io: done" in out
    code, out, _ = run("unsubscribe", "hello@designletter.co")
    assert "Open this page" in out
    code, out, err = run("unsubscribe", "alex.morgan@gmail.com")
    assert code == 1 and "doesn't offer" in err
    code, out, _ = run("filter", "deals@megastore.com", "--folder", "Shopping")
    assert code == 0 and "Filter created" in out


def test_errors_and_cloud_privacy(run, monkeypatch, tmp_path):
    monkeypatch.delenv("LLM_CLOUD_KEY_FILE", raising=False)
    monkeypatch.delenv("LLM_CLOUD_KEY", raising=False)
    code, out, err = run("classify", "--backend", "cloud")
    assert code == 1 and "LLM_CLOUD_KEY_FILE" in err
    key = tmp_path / "k"
    key.write_text("not-a-real-key")
    monkeypatch.setenv("LLM_CLOUD_KEY_FILE", str(key))
    code, out, err = run("classify", "--backend", "cloud", "--limit", "3")
    assert code == 1 and "Privacy:" in out and "--yes" in err  # nothing is sent without confirmation
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # nothing listens there
    code, out, err = run("classify", "--limit", "3")
    assert code == 1 and "no local model server" in err


def test_not_signed_in_points_to_setup(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GMAIL_CLEANER_CONFIG", str(tmp_path))
    from gmail_cleaner import auth

    monkeypatch.setattr(auth, "CONFIG_DIR", str(tmp_path))
    code = cli.main(["senders"])
    err = capsys.readouterr().err
    assert code == 1 and "not signed in" in err and "SETUP-GOOGLE.md" in err


def test_helpers():
    assert cli.human_size(500) == "500 B" and cli.human_size(2000) == "2.0 KB" and cli.human_size(24_000_000) == "24.0 MB"
    assert cli.day(None) == "-" and len(cli.day(0 or 1_700_000_000)) == 10


def test_wins_storage_domains_export(run, tmp_path):
    code, out, _ = run("wins")
    assert code == 0 and "ignored-lists" in out and "old-promotions" in out and "--apply ID" in out
    code, out, _ = run("wins", "--json")
    assert {w["id"] for w in json.loads(out)} >= {"ignored-lists", "inbox-notifications"}
    code, out, _ = run("storage")
    assert code == 0 and "By year" in out and "Top domains" in out and "█" in out
    code, out, _ = run("domains", "--sort", "size", "--json")
    rows = json.loads(out)
    assert rows[0]["size"] >= rows[-1]["size"] and any(r["domain"] == "github.com" for r in rows)
    code, out, _ = run("domains")
    assert out.splitlines()[0].split()[:3] == ["DOMAIN", "SENDERS", "EMAILS"]
    code, out, _ = run("export")
    assert out.startswith("sender,name,domain,emails") and "news@techweekly.io" in out
    dest = tmp_path / "senders.csv"
    code, out, _ = run("export", "-o", str(dest))
    assert code == 0 and dest.read_text().startswith("sender,") and "Wrote" in out
    code, out, _ = run("show", "news@techweekly.io")
    assert "in Gmail: https://mail.google.com/mail/?authuser=" in out


def test_apply_a_quick_win_and_undo(run):
    run("sync")
    code, out, err = run("wins", "--apply", "ignored-lists")
    assert code == 1 and "--yes" in err  # not confirmed without a terminal
    code, out, _ = run("wins", "--apply", "ignored-lists", "--dry-run")
    assert "First: unsubscribe from" in out and "Dry run" in out
    code, out, _ = run("wins", "--apply", "ignored-lists", "--yes")
    assert code == 0 and "Unsubscribed from" in out and "Done:" in out
    aid = int(out.rsplit("undo ", 1)[1].split()[0])
    _, store = mailbox()
    assert not store.message_ids("news@techweekly.io")  # trashed
    code, out, _ = run("undo", str(aid))
    assert code == 0 and store.message_ids("news@techweekly.io")
    code, out, _ = run("wins", "--apply", "inbox-notifications", "--no-unsubscribe", "--yes")
    assert code == 0 and "Done:" in out and "Unsubscribed" not in out
    code, out, _ = run("wins", "--apply", "big-old")
    assert code == 0 and "SIZE" in out  # a review, not an action: shows the largest emails
    code, _, err = run("wins", "--apply", "nope")
    assert code == 1 and "no quick win" in err
