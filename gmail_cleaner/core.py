"""An account: a Gmail client plus its local cache. Shared by the CLI and the web app."""

from __future__ import annotations

import os
from dataclasses import dataclass

import requests

from . import auth
from .gmail import API, Gmail
from .store import Store


@dataclass
class Account:
    gmail: Gmail
    store: Store
    me: str
    demo: bool = False


def open_account(email=None, interactive: bool = True) -> Account:
    """A signed-in Gmail account: `email`, or the current one (GMAIL_API_URL points it at another server, e.g. the
    fake). `open_account(interactive=...)` and the old positional `open_account(False)` still work."""
    if isinstance(email, bool):
        email, interactive = None, email
    base = os.environ.get("GMAIL_API_URL", API)
    s = requests.Session() if base != API else auth.session(email, interactive)
    g = Gmail(s, base)
    me = g.profile()["emailAddress"].lower()
    return Account(g, Store.for_account(me), me)


def demo_account(data_dir: str) -> tuple[Account, object]:
    """A synthetic mailbox behind the fake Gmail server, with its own throwaway cache."""
    from . import fake

    mb = fake.Mailbox()
    srv, base = fake.serve(mb)
    fake.synthetic_mailbox(mb, unsub_base=base.split("/gmail/")[0])
    os.environ["GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE"] = "1"  # the fake's unsubscribe endpoint is plain http
    g = Gmail(requests.Session(), base, per_second=1000)
    return Account(g, Store(os.path.join(data_dir, "demo.sqlite3")), fake.ME, demo=True), srv
