"""Several Gmail accounts: saved sign-ins, migration from the single-account token.json, switching, removal,
and the CLI. Google's libraries and network are replaced by fakes; everything runs in temporary folders."""

import json
import os
import stat

import pytest

from gmail_cleaner import auth, cli, core, store


class FakeCreds:
    def __init__(self, email, token="tok", valid=True, expired=False, refresh_token="r"):
        self.email, self.token, self.valid, self.expired, self.refresh_token = email, token, valid, expired, refresh_token
        self.refreshed = False

    def refresh(self, request):
        self.valid, self.expired, self.refreshed = True, False, True

    def to_json(self):
        return json.dumps(
            {"email": self.email, "token": self.token, "valid": self.valid, "expired": self.expired, "refresh_token": self.refresh_token}
        )


@pytest.fixture
def fake_google(tmp_path, monkeypatch):
    """Temporary config/data folders, fake credentials files, a fake sign-in flow and a fake profile endpoint."""
    cfg, data = tmp_path / "config", tmp_path / "data"
    monkeypatch.setattr(auth, "CONFIG_DIR", str(cfg))
    monkeypatch.setattr(store, "DATA_DIR", str(data))
    from google.oauth2 import credentials as gcreds
    from google_auth_oauthlib import flow as gflow

    def from_file(path, scopes=None):
        d = json.load(open(path))
        return FakeCreds(d["email"], d.get("token", "tok"), d.get("valid", True), d.get("expired", False), d.get("refresh_token"))

    monkeypatch.setattr(gcreds.Credentials, "from_authorized_user_file", staticmethod(from_file))
    monkeypatch.setattr(auth, "_fetch_email", lambda creds: creds.email.lower())
    revoked = []
    monkeypatch.setattr(auth.requests, "post", lambda url, params=None, timeout=None: revoked.append(params["token"]))
    state = {"next": [], "calls": []}

    class FakeFlow:
        def run_local_server(self, **kw):
            state["calls"].append(kw)
            if not state["next"]:
                raise TimeoutError("timed out waiting for the redirect")
            return state["next"].pop(0)

    monkeypatch.setattr(gflow.InstalledAppFlow, "from_client_secrets_file", staticmethod(lambda path, scopes: FakeFlow()))
    os.makedirs(cfg, exist_ok=True)
    (cfg / "credentials.json").write_text('{"installed": {}}')
    state["revoked"], state["cfg"], state["data"] = revoked, cfg, data
    return state


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_migrates_the_old_single_account_token(fake_google):
    cfg = fake_google["cfg"]
    (cfg / "token.json").write_text(FakeCreds("Old@Gmail.com", token="keepme").to_json())
    assert auth.accounts() == [{"email": "old@gmail.com", "current": True}]
    assert not (cfg / "token.json").exists()
    saved = json.load(open(auth._token_path("old@gmail.com")))
    assert saved["token"] == "keepme"  # the sign-in is kept, not lost
    assert auth.current_email() == "old@gmail.com"
    assert auth.credentials(interactive=False).token == "keepme"  # works without signing in again


def test_migration_keeps_the_token_when_the_account_cant_be_identified(fake_google, monkeypatch):
    cfg = fake_google["cfg"]
    (cfg / "token.json").write_text(FakeCreds("old@gmail.com", token="keepme").to_json())

    def offline(creds):
        raise OSError("offline")

    monkeypatch.setattr(auth, "_fetch_email", offline)
    assert auth.accounts() == []
    assert (cfg / "token.json").exists()  # left alone
    assert auth.credentials(interactive=False).token == "keepme"  # and still usable


def test_add_list_switch_and_current(fake_google):
    fake_google["next"] += [FakeCreds("a@gmail.com"), FakeCreds("b@gmail.com")]
    assert auth.add_account(open_browser=False) == "a@gmail.com"
    assert fake_google["calls"][0]["prompt"] == "select_account consent"  # Google's account picker
    assert auth.add_account(open_browser=False) == "b@gmail.com"
    assert auth.accounts() == [{"email": "b@gmail.com", "current": True}, {"email": "a@gmail.com", "current": False}]
    auth.set_current("A@gmail.com")
    assert auth.current_email() == "a@gmail.com"
    with pytest.raises(auth.AuthError, match="no saved sign-in"):
        auth.set_current("nobody@gmail.com")


def test_cancelled_or_timed_out_sign_in(fake_google):
    with pytest.raises(auth.AuthError, match="didn't finish"):
        auth.add_account(open_browser=False, timeout=1)
    assert auth.accounts() == []


def test_file_modes(fake_google):
    fake_google["next"].append(FakeCreds("a@gmail.com"))
    auth.add_account(open_browser=False)
    assert mode(auth._token_path("a@gmail.com")) == 0o600
    assert mode(auth._accounts_dir()) == 0o700
    assert mode(auth._current_path()) == 0o600


def test_expired_sign_in_is_refreshed_and_saved(fake_google):
    os.makedirs(auth._accounts_dir())
    auth._write_private(auth._token_path("a@gmail.com"), FakeCreds("a@gmail.com", valid=False, expired=True).to_json())
    auth._write_private(auth._current_path(), "a@gmail.com")
    assert auth.credentials("a@gmail.com", interactive=False).refreshed
    assert json.load(open(auth._token_path("a@gmail.com")))["valid"] is True


def test_not_signed_in(fake_google):
    with pytest.raises(auth.AuthError, match="not signed in"):
        auth.credentials(interactive=False)
    with pytest.raises(auth.AuthError, match="not signed in"):
        auth.credentials(False)  # the old positional form


def test_remove_account_with_and_without_data(fake_google):
    fake_google["next"] += [FakeCreds("a@gmail.com", token="ta"), FakeCreds("b@gmail.com", token="tb")]
    auth.add_account(open_browser=False)
    auth.add_account(open_browser=False)  # b is current
    os.makedirs(store.DATA_DIR, exist_ok=True)
    caches = {e: os.path.join(store.DATA_DIR, f"{e}.sqlite3") for e in ("a@gmail.com", "b@gmail.com")}
    for p in caches.values():
        for suffix in ("", "-wal", "-shm"):
            open(p + suffix, "w").close()
    assert auth.remove_account("b@gmail.com") is True
    assert fake_google["revoked"] == ["tb"]
    assert auth.current_email() == "a@gmail.com"  # falls back to the other account
    assert os.path.exists(caches["b@gmail.com"])  # data kept unless asked
    assert auth.remove_account("a@gmail.com", delete_data=True) is True
    assert not any(os.path.exists(caches["a@gmail.com"] + s) for s in ("", "-wal", "-shm"))
    assert auth.current_email() is None and auth.accounts() == []
    assert auth.remove_account("a@gmail.com") is False


def test_sign_out_removes_the_current_account(fake_google):
    fake_google["next"] += [FakeCreds("a@gmail.com"), FakeCreds("b@gmail.com")]
    auth.add_account(open_browser=False)
    auth.add_account(open_browser=False)
    assert auth.sign_out() is True
    assert [a["email"] for a in auth.accounts()] == ["a@gmail.com"]


def test_open_account_uses_each_accounts_own_cache(fake_google, monkeypatch):
    fake_google["next"] += [FakeCreds("a@gmail.com"), FakeCreds("b@gmail.com")]
    auth.add_account(open_browser=False)
    auth.add_account(open_browser=False)
    monkeypatch.delenv("GMAIL_API_URL", raising=False)

    class Sess:
        def __init__(self, email):
            self.email = email

    asked = []

    def fake_session(email=None, interactive=True):
        asked.append(email)
        return Sess(email or auth.current_email())

    class FakeGmail:
        def __init__(self, s, base):
            self.s = s

        def profile(self):
            return {"emailAddress": self.s.email}

    monkeypatch.setattr(auth, "session", fake_session)
    monkeypatch.setattr(core, "Gmail", FakeGmail)
    a = core.open_account("a@gmail.com", interactive=False)
    b = core.open_account(interactive=False)
    assert (a.me, b.me) == ("a@gmail.com", "b@gmail.com")
    assert a.store.path.endswith("a@gmail.com.sqlite3") and b.store.path.endswith("b@gmail.com.sqlite3")
    assert asked == ["a@gmail.com", None]
    assert core.open_account(False).me == "b@gmail.com"  # the old positional form


# ---------- CLI ----------


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_accounts_use_logout(fake_google, capsys):
    code, out, _ = run(capsys, "accounts")
    assert code == 0 and "No accounts yet" in out
    fake_google["next"] += [FakeCreds("a@gmail.com"), FakeCreds("b@gmail.com")]
    code, out, _ = run(capsys, "auth", "--no-browser")
    assert code == 0 and "a@gmail.com" in out
    run(capsys, "auth", "--no-browser")
    code, out, _ = run(capsys, "accounts")
    assert "* b@gmail.com" in out and "  a@gmail.com" in out
    code, out, _ = run(capsys, "accounts", "--json")
    assert json.loads(out)[0] == {"email": "b@gmail.com", "current": True}
    code, out, _ = run(capsys, "use", "a@gmail.com")
    assert code == 0 and auth.current_email() == "a@gmail.com"
    code, _, err = run(capsys, "use", "x@gmail.com")
    assert code == 1 and "no saved sign-in" in err
    code, out, _ = run(capsys, "logout", "b@gmail.com", "--delete-data")
    assert code == 0 and "Signed out of b@gmail.com" in out and "deleted its local cache" in out
    code, out, _ = run(capsys, "logout")
    assert code == 0 and "Signed out of a@gmail.com" in out
    code, out, _ = run(capsys, "logout")
    assert "Not signed in" in out


def test_cli_account_flag_works_on_that_account(fake_google, capsys, monkeypatch, tmp_path):
    acct, srv = core.demo_account(str(tmp_path))
    seen = []

    def fake_open(email=None, interactive=True):
        seen.append(email)
        return acct

    monkeypatch.setattr(core, "open_account", fake_open)
    from gmail_cleaner import sync

    sync.sync(acct.gmail, acct.store)
    code, out, _ = run(capsys, "--account", "b@gmail.com", "overview")
    assert code == 0 and seen == ["b@gmail.com"]
    run(capsys, "overview")
    assert seen[-1] is None  # without the flag: the current account
    srv.shutdown()
