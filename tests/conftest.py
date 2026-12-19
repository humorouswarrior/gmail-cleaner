"""Every test runs with private config and data folders: never the user's real sign-in, AI settings or caches."""

import os
import tempfile

_root = tempfile.mkdtemp(prefix="gmail-cleaner-tests-")
os.environ["GMAIL_CLEANER_CONFIG"] = os.path.join(_root, "config")
os.environ["GMAIL_CLEANER_DATA"] = os.path.join(_root, "data")
for _var in (
    "GMAIL_CLEANER_PROTECT_PEOPLE",
    "LLM_BACKEND",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_CLOUD_URL",
    "LLM_CLOUD_MODEL",
    "LLM_CLOUD_KEY_FILE",
    "LLM_CLOUD_KEY",
):
    os.environ.pop(_var, None)
