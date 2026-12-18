"""Optional AI help: classify senders and summarise what they send, with a local or a cloud model.

What a model sees, per sender: the name and address, how many emails and how many you opened, whether it
offers an unsubscribe link, and up to 6 recent subject lines with their short previews (Gmail's snippet,
about 200 characters). Never full emails or attachments.

local (default): an OpenAI-compatible server on this machine (llama.cpp's llama-server, Ollama, vLLM,
                 LM Studio) at LLM_BASE_URL. Nothing leaves the machine.
cloud:           an OpenAI-compatible API (default Groq) with the key in LLM_CLOUD_KEY_FILE. The subjects and
                 previews above are sent to that provider; it's off unless chosen.
"""

from __future__ import annotations

import json
import os

import requests

from .store import Store

CATEGORIES = ["newsletter", "marketing", "notifications", "receipts", "social", "personal", "work", "other"]
SUGGESTIONS = ["keep", "archive", "unsubscribe", "trash"]
BATCH = 6

SYSTEM = (
    "You help someone clean up their Gmail. For each sender you get statistics and a few recent subject lines "
    "with previews. Classify the sender and suggest one action: keep (personal, work, important or useful), "
    "archive (worth keeping but not in the inbox, e.g. receipts, account notices), unsubscribe (a mailing list "
    "they don't read), trash (old promotions or noise with no lasting value). Be conservative: if a sender could "
    "be a real person, an employer, a bank, a government office or something with legal or financial value, "
    "suggest keep or archive, never trash. The summary is one short sentence on what they send.\n"
    "Categories (pick the best fit):\n"
    "- newsletter: editorial content sent to a list (articles, digests, issues)\n"
    "- marketing: sales, offers, promotions from a shop or brand\n"
    "- notifications: automated alerts from a service or app (security, activity, CI, social activity)\n"
    "- receipts: orders, invoices, bills, bank or card statements, bookings\n"
    "- social: messages from social networks and communities\n"
    "- personal: an individual person writing to you personally, not a company or a system\n"
    "- work: your job: colleagues, clients, work tools\n"
    "- other: none of these"
)

SCHEMA = {
    "type": "object",
    "properties": {
        "senders": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "address": {"type": "string"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "suggestion": {"type": "string", "enum": SUGGESTIONS},
                    "summary": {"type": "string", "maxLength": 200},
                },
                "required": ["address", "category", "suggestion", "summary"],
            },
        }
    },
    "required": ["senders"],
}


class LLMError(Exception):
    pass


def config(backend: str) -> dict:
    if backend == "cloud":
        key_file = os.environ.get("LLM_CLOUD_KEY_FILE")
        key = open(os.path.expanduser(key_file)).read().strip() if key_file else os.environ.get("LLM_CLOUD_KEY", "")
        if not key:
            raise LLMError("the cloud model needs a key: set LLM_CLOUD_KEY_FILE (a file holding it)")
        return {
            "url": os.environ.get("LLM_CLOUD_URL", "https://api.groq.com/openai/v1").rstrip("/"),
            "key": key,
            "model": os.environ.get("LLM_CLOUD_MODEL", "openai/gpt-oss-20b"),
            "backend": "cloud",
        }
    if backend != "local":
        raise LLMError(f"unknown backend {backend!r} (local or cloud)")
    return {
        "url": os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/"),
        "key": None,
        "model": os.environ.get("LLM_MODEL", ""),
        "backend": "local",
    }


def available(backend: str) -> bool:
    try:
        cfg = config(backend)
    except LLMError:
        return False
    if backend == "cloud":
        return True
    try:
        return requests.get(cfg["url"] + "/models", timeout=3).ok
    except requests.RequestException:
        return False


def _pick_local_model(cfg: dict) -> str:
    if cfg["model"]:
        return cfg["model"]
    try:
        models = requests.get(cfg["url"] + "/models", timeout=5).json().get("data", [])
    except (requests.RequestException, ValueError) as e:
        raise LLMError(f"no local model server at {cfg['url']} ({e}); start one, or use the cloud backend") from e
    loaded = [m["id"] for m in models if (m.get("status") or {}).get("value") == "loaded"]
    if loaded or models:
        return (loaded or [models[0]["id"]])[0]
    raise LLMError(f"the server at {cfg['url']} offers no models")


def _ask(cfg: dict, model: str, payload: list[dict]) -> list[dict]:
    body = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 2000,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "senders", "schema": SCHEMA}},
    }
    if cfg["backend"] == "local":  # reasoning models: answer directly (llama.cpp / vLLM template switches)
        body["chat_template_kwargs"] = {"enable_thinking": False, "reasoning_effort": "low"}
    elif "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    headers = {"Content-Type": "application/json", "User-Agent": "gmail-cleaner/1.0"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    try:
        r = requests.post(cfg["url"] + "/chat/completions", json=body, headers=headers, timeout=300)
    except requests.RequestException as e:
        raise LLMError(f"cannot reach the model at {cfg['url']} ({e})") from e
    if r.status_code == 429:
        raise LLMError("the cloud model's rate limit or daily quota is used up; try again later or use the local model")
    if r.status_code >= 400:
        raise LLMError(f"model error {r.status_code}: {r.text[:200]}")
    text = r.json()["choices"][0]["message"].get("content") or ""
    try:
        return json.loads(text)["senders"]
    except (ValueError, KeyError) as e:
        raise LLMError(f"the model's reply wasn't valid JSON: {text[:120]!r}") from e


def describe_sender(store: Store, row: dict) -> dict:
    recent = store.messages_of(row["from_addr"], limit=6)
    return {
        "address": row["from_addr"],
        "name": row.get("name") or "",
        "emails": row["n"],
        "opened_percent": round(row["read_rate"] * 100),
        "has_unsubscribe_link": row["has_unsubscribe"],
        "recent": [{"subject": m["subject"][:150], "preview": (m["snippet"] or "")[:200]} for m in recent],
    }


def classify(store: Store, rows: list[dict], backend: str = "local", progress=None) -> dict:
    """Label each sender in `rows` (rows from analyze.senders) and store the results."""
    cfg = config(backend)
    model = _pick_local_model(cfg) if backend == "local" else cfg["model"]
    done, failed = 0, []
    for i in range(0, len(rows), BATCH):
        chunk = rows[i : i + BATCH]
        try:
            answers = _ask(cfg, model, [describe_sender(store, r) for r in chunk])
        except LLMError as e:
            if "quota" in str(e) or "cannot reach" in str(e):
                raise
            failed += [r["from_addr"] for r in chunk]
            continue
        by_addr = {a.get("address", "").lower(): a for a in answers}
        for r in chunk:
            a = by_addr.get(r["from_addr"])
            if not a:
                failed.append(r["from_addr"])
                continue
            store.set_ai(r["from_addr"], a["category"], a["suggestion"], a["summary"][:200], f"{backend}:{model}")
            done += 1
        if progress:
            progress(f"classified {done}/{len(rows)} senders")
    return {"classified": done, "failed": failed, "model": f"{backend}:{model}"}
