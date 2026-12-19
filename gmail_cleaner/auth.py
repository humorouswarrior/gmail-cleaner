"""Signing in to Gmail with your own Google Cloud OAuth client (see docs/SETUP-GOOGLE.md). Several accounts.

Scopes are the smallest that do the job:
  gmail.modify          read message metadata, change labels (archive, mark read), move to Trash and back.
                        It cannot delete mail permanently.
  gmail.settings.basic  create filters, so a sender's future mail skips the inbox.

Files, all in CONFIG_DIR (mode 600, folders 700):
  credentials.json          the OAuth client, shared by every account
  accounts/<email>.json     one saved sign-in per Gmail account
  current                   the email of the account commands work on by default
A single-account token.json from earlier versions is moved into accounts/ the first time it's needed.
"""

from __future__ import annotations

import os
from urllib.parse import quote, unquote

import requests

CONFIG_DIR = os.path.expanduser(os.environ.get("GMAIL_CLEANER_CONFIG", "~/.config/gmail-cleaner"))
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.settings.basic",
]
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"


class AuthError(Exception):
    pass


# ---------- files ----------


def paths() -> tuple[str, str]:
    """(OAuth client file, legacy single-account token file)."""
    return os.path.join(CONFIG_DIR, "credentials.json"), os.path.join(CONFIG_DIR, "token.json")


def _accounts_dir() -> str:
    return os.path.join(CONFIG_DIR, "accounts")


def _token_path(email: str) -> str:
    return os.path.join(_accounts_dir(), quote(email.strip().lower(), safe="@._-") + ".json")


def _current_path() -> str:
    return os.path.join(CONFIG_DIR, "current")


def _write_private(path: str, text: str) -> None:
    """Write atomically with mode 600, in a folder with mode 700."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _load(path: str):
    from google.oauth2.credentials import Credentials

    return Credentials.from_authorized_user_file(path, SCOPES)


def _fetch_email(creds) -> str:
    """The Gmail address a sign-in belongs to."""
    from google.auth.transport.requests import AuthorizedSession

    r = AuthorizedSession(creds).get(PROFILE_URL, timeout=30)
    r.raise_for_status()
    return r.json()["emailAddress"].lower()


def _refreshed(creds, path: str | None = None):
    """creds, refreshed if expired (and saved back to `path`); None if it can't be used any more."""
    from google.auth.transport.requests import Request

    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:  # revoked, or a Testing-mode sign-in past its 7 days
            return None
        if path:
            _write_private(path, creds.to_json())
        return creds
    return None


def _save(email: str, creds) -> None:
    _write_private(_token_path(email), creds.to_json())


def _migrate() -> None:
    """Move a token.json from the single-account version into accounts/<email>.json. The old file is removed
    only after the new one is written; if the account can't be identified (offline, revoked), it's left alone."""
    _, legacy = paths()
    if not os.path.exists(legacy):
        return
    try:
        creds = _refreshed(_load(legacy), legacy)
        if creds is None:
            return
        email = _fetch_email(creds)
    except Exception:
        return
    _save(email, creds)
    if not current_email():
        _write_private(_current_path(), email)
    os.remove(legacy)


# ---------- accounts ----------


def _saved_emails() -> list[str]:
    folder = _accounts_dir()
    if not os.path.isdir(folder):
        return []
    return sorted(unquote(f[:-5]) for f in os.listdir(folder) if f.endswith(".json"))


def current_email() -> str | None:
    """The account commands use by default; falls back to another saved account if that one is gone."""
    try:
        with open(_current_path()) as f:
            email = f.read().strip().lower()
    except FileNotFoundError:
        email = ""
    saved = _saved_emails()
    if email and email in saved:
        return email
    if saved:
        _write_private(_current_path(), saved[0])
        return saved[0]
    return None


def accounts() -> list[dict]:
    """Saved accounts, the current one first."""
    _migrate()
    cur = current_email()
    return sorted(({"email": e, "current": e == cur} for e in _saved_emails()), key=lambda a: (not a["current"], a["email"]))


def set_current(email: str) -> None:
    _migrate()
    email = email.strip().lower()
    if email not in _saved_emails():
        raise AuthError(f"no saved sign-in for {email}: add it with `gmail-cleaner auth`")
    _write_private(_current_path(), email)


def _run_flow(open_browser: bool = True, timeout: int = 300, login_hint: str | None = None):
    client_file, _ = paths()
    if not os.path.exists(client_file):
        raise AuthError(f"no OAuth client file at {client_file}. Create one (docs/SETUP-GOOGLE.md, about 5 minutes) and save it there.")
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(client_file, SCOPES)
    extra = {"login_hint": login_hint} if login_hint else {}
    try:
        creds = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            open_browser=open_browser,
            timeout_seconds=timeout,
            prompt="select_account consent",  # Google shows its account picker, so another account can be chosen
            authorization_prompt_message="Open this link to sign in to Gmail:\n{url}\n",
            success_message="Signed in. You can close this tab and go back to gmail-cleaner.",
            **extra,
        )
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"the sign-in didn't finish (cancelled, or no answer within {timeout} s): {e}") from e
    if not creds:
        raise AuthError(f"the sign-in didn't finish (cancelled, or no answer within {timeout} s)")
    return creds


def add_account(open_browser: bool = True, timeout: int = 300) -> str:
    """Sign in to a Gmail account (Google's picker lets you choose any), save it and make it current."""
    _migrate()
    creds = _run_flow(open_browser, timeout)
    try:
        email = _fetch_email(creds)
    except Exception as e:
        raise AuthError(f"signed in, but couldn't read the account's address: {e}") from e
    _save(email, creds)
    _write_private(_current_path(), email)
    return email


def credentials(email=None, interactive: bool = True, open_browser: bool = True):
    """The saved sign-in for `email` (default: the current account), refreshed if needed; or, when interactive,
    sign in through the browser. `credentials(True)` / `credentials(interactive=...)` from earlier versions work."""
    if isinstance(email, bool):  # the old positional form: credentials(interactive)
        email, interactive = None, email
    _migrate()
    email = (email or current_email() or "").strip().lower() or None
    if email:
        path = _token_path(email)
        creds = _refreshed(_load(path), path) if os.path.exists(path) else None
        if creds:
            return creds
        if not interactive:
            raise AuthError(f"not signed in as {email}: run `gmail-cleaner auth`")
        creds = _run_flow(open_browser, login_hint=email)
        got = _fetch_email(creds)
        _save(got, creds)
        return creds
    _, legacy = paths()
    if os.path.exists(legacy):  # couldn't be migrated (e.g. offline): keep using it as before
        creds = _refreshed(_load(legacy), legacy)
        if creds:
            return creds
    if not interactive:
        raise AuthError("not signed in: run `gmail-cleaner auth`")
    creds = _run_flow(open_browser)
    got = _fetch_email(creds)
    _save(got, creds)
    _write_private(_current_path(), got)
    return creds


def session(email=None, interactive: bool = True) -> requests.Session:
    from google.auth.transport.requests import AuthorizedSession

    if isinstance(email, bool):  # the old positional form: session(interactive)
        email, interactive = None, email
    return AuthorizedSession(credentials(email, interactive))


def _cache_files(email: str) -> list[str]:
    from . import store

    safe = "".join(ch if ch.isalnum() or ch in "._-@" else "_" for ch in email.lower())  # as store.Store.for_account
    base = os.path.join(store.DATA_DIR, f"{safe}.sqlite3")
    return [base, base + "-wal", base + "-shm"]


def remove_account(email: str, delete_data: bool = False) -> bool:
    """Forget an account's sign-in (and revoke it at Google, best effort); with delete_data, also its local cache.
    If it was the current account, another saved one becomes current."""
    _migrate()
    email = email.strip().lower()
    path = _token_path(email)
    if not os.path.exists(path):
        return False
    try:
        tok = _load(path).token
        requests.post("https://oauth2.googleapis.com/revoke", params={"token": tok}, timeout=10)
    except Exception:
        pass
    was_current = current_email() == email
    os.remove(path)
    if delete_data:
        for f in _cache_files(email):
            try:
                os.remove(f)
            except FileNotFoundError:
                pass
    if was_current:
        rest = _saved_emails()
        if rest:
            _write_private(_current_path(), rest[0])
        else:
            try:
                os.remove(_current_path())
            except FileNotFoundError:
                pass
    return True


def sign_out() -> bool:
    """Remove the current account (earlier versions had only one)."""
    email = current_email()
    if email:
        return remove_account(email)
    _, legacy = paths()
    if os.path.exists(legacy):
        os.remove(legacy)
        return True
    return False
