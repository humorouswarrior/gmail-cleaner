"""Every test runs with private config and data folders: never the user's real sign-in, AI settings or caches."""

import os
import tempfile

import pytest

_root = tempfile.mkdtemp(prefix="gmail-cleaner-tests-")
os.environ["GMAIL_CLEANER_CONFIG"] = os.path.join(_root, "config")
os.environ["GMAIL_CLEANER_DATA"] = os.path.join(_root, "data")
for _var in (
    "GMAIL_CLEANER_PROTECT_PEOPLE",
    "LLM_BACKEND",
    "LLM_DEFAULT_BACKEND",
    "LLM_CLOUD_PROVIDER",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_CLOUD_URL",
    "LLM_CLOUD_MODEL",
    "LLM_CLOUD_KEY_FILE",
    "LLM_CLOUD_KEY",
):
    os.environ.pop(_var, None)


@pytest.fixture(autouse=True)
def _no_leaked_http_unsubscribe():
    """The demo turns on plain-http unsubscribe for its fake server process-wide (core.py): put the variable back
    as it was after every test, so a test that starts the demo never leaks it into the next one."""
    before = os.environ.get("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE")
    yield
    if before is None:
        os.environ.pop("GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE", None)
    else:
        os.environ["GMAIL_CLEANER_ALLOW_HTTP_UNSUBSCRIBE"] = before
