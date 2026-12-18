"""Signing in to Gmail with your own Google Cloud OAuth client (see docs/SETUP-GOOGLE.md).

Scopes are the smallest that do the job:
  gmail.modify          read message metadata, change labels (archive, mark read), move to Trash and back.
                        It cannot delete mail permanently.
  gmail.settings.basic  create filters, so a sender's future mail skips the inbox.

The client file (credentials.json) and the token it produces live in CONFIG_DIR with mode 600.
"""

from __future__ import annotations

import os

import requests

CONFIG_DIR = os.path.expanduser(os.environ.get("GMAIL_CLEANER_CONFIG", "~/.config/gmail-cleaner"))
SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.settings.basic",
]


class AuthError(Exception):
    pass


def paths() -> tuple[str, str]:
    return os.path.join(CONFIG_DIR, "credentials.json"), os.path.join(CONFIG_DIR, "token.json")


def _write_private(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def credentials(interactive: bool = True, open_browser: bool = True):
    """Saved credentials, refreshed if needed; or, when interactive, sign in through the browser."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    client_file, token_file = paths()
    creds = None
    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _write_private(token_file, creds.to_json())
            return creds
        except Exception:  # revoked, or a Testing-mode token past its 7 days: sign in again
            creds = None
    if not interactive:
        raise AuthError("not signed in: run `gmail-cleaner auth`")
    if not os.path.exists(client_file):
        raise AuthError(f"no OAuth client file at {client_file}. Create one (docs/SETUP-GOOGLE.md, about 5 minutes) and save it there.")
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(client_file, SCOPES)
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        open_browser=open_browser,
        authorization_prompt_message="Open this link to sign in to Gmail:\n{url}\n",
        success_message="Signed in. You can close this tab and go back to gmail-cleaner.",
    )
    _write_private(token_file, creds.to_json())
    return creds


def session(interactive: bool = True) -> requests.Session:
    from google.auth.transport.requests import AuthorizedSession

    return AuthorizedSession(credentials(interactive))


def sign_out() -> bool:
    """Forget the token (and revoke it at Google, best effort)."""
    _, token_file = paths()
    if not os.path.exists(token_file):
        return False
    try:
        from google.oauth2.credentials import Credentials

        tok = Credentials.from_authorized_user_file(token_file, SCOPES).token
        requests.post("https://oauth2.googleapis.com/revoke", params={"token": tok}, timeout=10)
    except Exception:
        pass
    os.remove(token_file)
    return True
