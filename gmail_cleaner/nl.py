"""Plain-English commands and filters: "archive everything from megastore older than a year", "show unread
promotions", "always move github mail to Dev".

The configured model (local by default, or the cloud one, from llm.py's settings) turns the sentence into a
structured answer under a JSON schema; everything it says is then checked here before anything can use it:
only known actions, valid folder names, senders that exist in the cache (others are reported as unsure), a
filter that filters.validate accepts. "Delete" always means Move to Trash (never permanent deletion), and
starred mail is never brought in unless the sentence asks for it.

What the model sees: the sentence, your folder names, and a short list of your top senders (address and name)
and domains. Never subjects, previews or email bodies.

Without a model (none configured, or the server is down), a small deterministic parser handles the common
phrasings: "archive all from X", "trash promotions older than 1 year", "move X to Y", "mark X as read".
"""

from __future__ import annotations

import json
import re

import requests

from . import actions, filters, llm, organize
from .store import Store

KINDS = ("archive", "read", "trash", "label", "move", "rule", "filter")
ACTION_KINDS = ("archive", "read", "trash", "label", "move")
TOPICS = ("none", "finance", "shopping", "social", "newsletters", "work", "personal", "security", "travel")
DAY = 86400
TOP_SENDERS = 40
TOP_DOMAINS = 20
MAX_TEXT = 500
DELETE_WORDS = re.compile(r"\b(delete|deleting|erase|purge|remove permanently|get rid of|bin)\b", re.I)
ALWAYS_WORDS = re.compile(r"\b(always|from now on|in future|in the future|going forward|automatically|every time|whenever)\b", re.I)
EMAIL = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
DOMAIN = re.compile(r"^@?([a-z0-9\-]+\.)+[a-z]{2,}$", re.I)
TRASH_NOTE = "'Delete' means Move to Trash here: Gmail keeps it for 30 days, and nothing is deleted permanently."


class NLError(Exception):
    """The sentence couldn't be turned into something safe to run; the message says why, in plain English."""


# ---------- what the model may know: folder names, top senders and domains ----------


def _folder_names(labels) -> dict[str, str]:
    """{folder name lower-cased: label id} for the user's own folders (labels may be {id: name} or a list of names)."""
    if isinstance(labels, dict):
        items = labels.items()
    else:
        items = ((n, n) for n in (labels or []))
    out = {}
    for lid, name in items:
        if not isinstance(name, str) or not name or name.upper().startswith(organize.SYSTEM_PREFIXES):
            continue  # system labels (INBOX, UNREAD, CATEGORY_...)
        out[name.lower()] = lid
    return out


def _display_names(labels) -> list[str]:
    if isinstance(labels, dict):
        names = list(labels.values())
    else:
        names = list(labels or [])
    return sorted(n for n in names if isinstance(n, str) and n and not n.upper().startswith(organize.SYSTEM_PREFIXES))


def known_senders(store: Store | None, me: str = "") -> dict[str, dict]:
    """address -> {name, domain, n} for every sender in the cache (your own address left out)."""
    if store is None:
        return {}
    with store.db() as c:
        rows = c.execute(
            "SELECT from_addr, MAX(from_name) name, MAX(domain) domain, COUNT(*) n FROM messages WHERE from_addr != ? GROUP BY from_addr",
            ((me or "").lower(),),
        ).fetchall()
    return {r["from_addr"]: {"name": r["name"] or "", "domain": (r["domain"] or "").lower(), "n": r["n"]} for r in rows}


def context(store: Store | None, me: str, labels) -> dict:
    """Everything the model is told besides the sentence: folder names, top senders and top domains."""
    known = known_senders(store, me)
    top = sorted(known.items(), key=lambda kv: -kv[1]["n"])[:TOP_SENDERS]
    doms: dict[str, int] = {}
    for d in known.values():
        if d["domain"]:
            doms[d["domain"]] = doms.get(d["domain"], 0) + d["n"]
    return {
        "folders": _display_names(labels)[:200],
        "top_senders": [{"address": a, "name": d["name"][:60]} for a, d in top],
        "top_domains": [d for d, _ in sorted(doms.items(), key=lambda kv: -kv[1])[:TOP_DOMAINS]],
    }


# ---------- the model ----------

FILTER_PROPS = {
    "from": {"type": "string"},
    "domain": {"type": "string"},
    "subject": {"type": "string"},
    "older_than_days": {"type": "integer", "minimum": 0},
    "newer_than_days": {"type": "integer", "minimum": 0},
    "after": {"type": "string"},
    "before": {"type": "string"},
    "larger_mb": {"type": "number", "minimum": 0},
    "smaller_mb": {"type": "number", "minimum": 0},
    "unread": {"type": "boolean"},
    "starred": {"type": "boolean"},
    "important": {"type": "boolean"},
    "in_inbox": {"type": "boolean"},
    "has_unsubscribe": {"type": "boolean"},
    "category": {"type": "string", "enum": list(filters.CATEGORIES)},
    "folder": {"type": "string"},
    "topic": {"type": "string", "enum": list(TOPICS)},
}
FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "filter": {"type": "object", "properties": FILTER_PROPS},
        "explanation": {"type": "string", "maxLength": 300},
        "unsure": {"type": "array", "items": {"type": "string", "maxLength": 200}},
    },
    "required": ["filter", "explanation"],
}
COMMAND_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["archive", "read", "trash", "delete", "label", "move", "rule", "filter"]},
        "senders": {"type": "array", "items": {"type": "string"}},
        "domain": {"type": "string"},
        "query": {"type": "string"},
        "filter": {"type": "object", "properties": FILTER_PROPS},
        "folder": {"type": "string"},
        "source": {"type": "string"},
        "always": {"type": "boolean"},
        "rule_action": {"type": "string", "enum": ["move", "label", "archive", "read"]},
        "explanation": {"type": "string", "maxLength": 300},
        "unsure": {"type": "array", "items": {"type": "string", "maxLength": 200}},
    },
    "required": ["kind", "explanation"],
}

_COMMON = (
    "Filter fields (all optional): from (address or name contains), domain, subject (contains), older_than_days, "
    "newer_than_days, after/before (YYYY-MM-DD), larger_mb, smaller_mb, unread, starred, important, in_inbox, "
    "has_unsubscribe (mailing lists, newsletters), category (Gmail tab: primary, promotions, social, updates, forums), "
    "folder (one of the user's folder names), topic (finance for banks, cards, statements, investments; shopping; social; "
    "newsletters; work; personal; security; travel). 'A year' is 365 days, 'a month' 30, 'a week' 7. Only set starred when "
    "the user mentions starred mail. Use the sender addresses and domains you are given; never invent addresses. "
    "Put anything you had to guess in 'unsure'. The explanation is one short plain-English sentence of what will happen."
)
FILTER_SYSTEM = "You turn a plain-English description of emails into a structured filter for a Gmail clean-up tool. " + _COMMON
COMMAND_SYSTEM = (
    "You turn a plain-English instruction into one structured action for a Gmail clean-up tool. kind: archive (out of the "
    "inbox), read (mark as read), trash (move to Trash; use it for 'delete'), label (add a folder label, keep in place), "
    "move (to a folder, out of the inbox or the source), filter (just show the emails), rule (when the user says 'always', "
    "'from now on', 'automatically': future mail is handled too; set rule_action to move, label, archive or read). "
    "Say which emails with senders (addresses from the list), domain, a filter, or a Gmail search query. folder: the target "
    "folder for label, move and rule. source for move: inbox, all, or a folder name. " + _COMMON
)


def _ask(system: str, payload: dict, schema: dict, name: str, backend: str) -> dict:
    """One chat request under a JSON schema (as llm.classify does). Raises llm.LLMError when the model can't be
    reached, and NLError when its answer isn't JSON."""
    cfg = llm.config(backend)
    model = llm._pick_local_model(cfg) if backend == "local" else cfg["model"]
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 800,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}},
    }
    if cfg["backend"] == "local":
        body["chat_template_kwargs"] = {"enable_thinking": False, "reasoning_effort": "low"}
    elif "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    headers = {"Content-Type": "application/json", "User-Agent": "gmail-cleaner/1.0"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    try:
        r = requests.post(cfg["url"] + "/chat/completions", json=body, headers=headers, timeout=120)
    except requests.RequestException as e:
        raise llm.LLMError(f"cannot reach the model at {cfg['url']} ({e})") from e
    if r.status_code == 429:
        raise llm.LLMError("the cloud model's rate limit or daily quota is used up; try again later or use the local model")
    if r.status_code >= 400:
        raise llm.LLMError(f"model error {r.status_code}: {r.text[:200]}")
    try:
        text = r.json()["choices"][0]["message"].get("content") or ""
        out = json.loads(text)
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise NLError("the AI's answer couldn't be understood; try rephrasing, e.g. 'archive all from news@shop.com'") from e
    if not isinstance(out, dict):
        raise NLError("the AI's answer couldn't be understood; try rephrasing")
    out["_model"] = f"{backend}:{model}"
    return out


def _unreachable(e: Exception) -> bool:
    s = str(e)
    return any(k in s for k in ("cannot reach", "no local model server", "offers no models", "needs an API key", "needs a URL"))


def _raw(text: str, labels, store, me, backend, system, schema, name, offline) -> tuple[dict, str]:
    """The structured reading of the sentence: from the model, or from the offline parser when there's no model."""
    if backend == "offline":
        return offline(), "offline"
    backend = backend or llm.default_backend()
    payload = {"instruction": text, **context(store, me, labels)}
    try:
        out = _ask(system, payload, schema, name, backend)
    except llm.LLMError as e:
        if not _unreachable(e):
            raise NLError(str(e)) from e
        raw = offline()
        raw.setdefault("unsure", []).append("no AI model was available, so a simple built-in reader was used")
        return raw, "offline"
    return out, out.pop("_model")


# ---------- validation ----------


def _check_text(text) -> str:
    if not isinstance(text, str) or not text.strip():
        raise NLError("say what you'd like to do, e.g. 'archive all from news@shop.com'")
    text = " ".join(text.split())
    if len(text) > MAX_TEXT:
        raise NLError(f"that's too long ({MAX_TEXT} characters at most)")
    return text


def _strs(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise NLError("the AI's answer couldn't be understood (a list of words was expected)")
    return [x.strip() for x in v if x.strip()]


def _folder(name, labels, *, existing: bool = False) -> str:
    try:
        clean = organize.valid_folder(name if isinstance(name, str) else "")
    except organize.OrganizeError as e:
        raise NLError(f"{e}") from e
    names = _folder_names(labels)
    if clean.lower() in names:  # the folder's own spelling
        for n in _display_names(labels):
            if n.lower() == clean.lower():
                return n
    if existing:
        raise NLError(f"there's no folder called {clean!r}")
    return clean


def _clean_spec(raw, text: str, labels, unsure: list[str], explain: list[str]) -> dict:
    """The model's (or the offline parser's) filter as a spec filters.validate accepts."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise NLError("the AI's answer couldn't be understood (the filter wasn't an object)")
    spec = {k: v for k, v in raw.items() if k in filters.KEYS and k not in ("label_ids", "suggestion", "ai_category", "wrote_to")}
    ignored = sorted(set(raw) - set(spec) - {"folder", "topic"})
    if ignored:
        unsure.append("ignored: " + ", ".join(ignored))
    folder = raw.get("folder")
    if folder:
        name = _folder(folder, labels, existing=True)
        spec["label_ids"] = [_folder_names(labels)[name.lower()]]
    topic = (raw.get("topic") or "none").lower() if isinstance(raw.get("topic"), str) else "none"
    if topic not in TOPICS:
        raise NLError(f"the AI's answer couldn't be understood (unknown topic {topic!r})")
    if topic == "finance":
        spec.setdefault("ai_category", "receipts")
        unsure.append(
            "there's no 'finance' filter: used the AI category 'receipts' (statements, bills, orders), which only covers "
            "senders the AI has classified; add a domain to be exact"
        )
    elif topic == "shopping":
        spec.setdefault("category", "promotions")
    elif topic == "social":
        spec.setdefault("category", "social")
    elif topic == "newsletters":
        spec.setdefault("has_unsubscribe", True)
    elif topic in ("work", "personal"):
        spec.setdefault("ai_category", topic)
        unsure.append(f"'{topic}' uses the AI's sender categories: only senders the AI has classified")
    elif topic in ("security", "travel"):
        unsure.append(f"there's no '{topic}' filter; say a sender, a domain or a subject to be exact")
    if spec.get("starred") is True and not re.search(r"\bstar", text, re.I):
        spec.pop("starred")
        explain.append("starred mail is left out unless you ask for it")
    try:
        return filters.validate(spec)
    except filters.FilterError as e:
        raise NLError(f"the filter didn't make sense ({e}); try rephrasing") from e


def _resolve_senders(names: list[str], store, me, unsure: list[str]) -> tuple[list[str], str | None]:
    """(sender addresses in the cache, a domain) for the names the user (or the model) gave."""
    known = known_senders(store, me)
    out: list[str] = []
    domain = None
    for raw in names:
        x = raw.strip().strip("<>\"'").lower()
        if not x:
            continue
        if store is None:
            if EMAIL.match(x):
                out.append(x)
                unsure.append(f"{x}: not checked against your mail")
            else:
                unsure.append(f"{x}: not a sender address")
            continue
        if EMAIL.match(x):
            if x in known:
                out.append(x)
            else:
                unsure.append(f"no mail from {x} in the cache")
            continue
        if DOMAIN.match(x):
            d = x.lstrip("@")
            if any(v["domain"] == d or v["domain"].endswith("." + d) for v in known.values()):
                domain = domain or d
            else:
                unsure.append(f"no mail from the domain {d} in the cache")
            continue
        word = x
        hits = [a for a, v in known.items() if word in a or word in v["name"].lower()]
        if not hits:
            unsure.append(f"no sender matching {raw!r} in the cache")
            continue
        doms = {known[a]["domain"] for a in hits}
        if len(hits) > 1 and len(doms) == 1:
            domain = domain or doms.pop()
        else:
            out += sorted(hits, key=lambda a: -known[a]["n"])[:50]
            if len(hits) > 1:
                unsure.append(f"{raw!r} matched {len(hits)} senders: " + ", ".join(sorted(hits)[:5]) + ("…" if len(hits) > 5 else ""))
    return list(dict.fromkeys(out)), domain


def _target(raw: dict, text: str, labels, store, me, unsure: list[str], explain: list[str]) -> dict:
    spec = _clean_spec(raw.get("filter"), text, labels, unsure, explain)
    names = _strs(raw.get("senders"))
    if raw.get("domain"):
        names.append("@" + str(raw["domain"]).lstrip("@") if "." in str(raw["domain"]) else str(raw["domain"]))
    senders, domain = _resolve_senders(names, store, me, unsure)
    query = raw.get("query") if isinstance(raw.get("query"), str) else ""
    query = query.strip()[:300]
    if names and not senders and not domain:
        raise NLError("I couldn't find those senders in your mail: " + "; ".join(unsure[-len(names) :]))
    if spec:  # age, tab, size... on top of senders: one filter says it all
        if len(senders) > 1 or (senders and domain):
            raise NLError("say one sender (or one domain) at a time when you also give an age, a tab or a size")
        if senders:
            spec = filters.validate({**spec, "from": senders[0]})
        elif domain:
            spec = filters.validate({**spec, "domain": domain})
        return {"filter": spec}
    if senders:
        return {"senders": senders}
    if domain:
        return {"domain": domain}
    if query:
        return {"query": query}
    raise NLError("I couldn't tell which emails you mean; name a sender, a domain, a Gmail tab or an age")


def _rule_for(target: dict, folder: str | None, action: str, labels) -> dict:
    """A rule (organize.add_rule's keyword arguments) for future mail matching the target."""
    if "senders" in target and len(target["senders"]) == 1:
        match, pattern = "sender", target["senders"][0]
    elif "senders" in target:
        match, pattern = "query", "from:(" + " OR ".join(target["senders"]) + ")"
    elif "domain" in target:
        match, pattern = "domain", target["domain"]
    elif "query" in target:
        match, pattern = "query", target["query"]
    else:
        spec = target["filter"]
        if set(spec) <= {"from"} and EMAIL.match(spec.get("from", "")):
            match, pattern = "sender", spec["from"]
        elif set(spec) <= {"domain"}:
            match, pattern = "domain", spec["domain"]
        else:
            q, cant = filters.to_gmail_query({k: v for k, v in spec.items() if k not in ("older_than_days", "newer_than_days")}, labels)
            if cant or not q:
                raise NLError("a rule for future mail needs a sender, a domain or a Gmail search; this filter can't become one")
            match, pattern = "query", q
    return {
        "match": match,
        "pattern": pattern,
        "folder": folder if action in ("move", "label") else None,
        "skip_inbox": action in ("move", "archive"),
        "mark_read": action == "read",
        "apply_now": True,
    }


def _finish(explanation, extra: list[str]) -> str:
    text = explanation.strip() if isinstance(explanation, str) else ""
    return " ".join([text or "Here's what I understood."] + [e for e in extra if e and e not in text])


def validate_filter(raw: dict, text: str, labels) -> dict:
    if not isinstance(raw, dict):
        raise NLError("the AI's answer couldn't be understood")
    unsure = _strs(raw.get("unsure"))
    explain: list[str] = []
    spec = _clean_spec(raw.get("filter"), text, labels, unsure, explain)
    if not spec:
        raise NLError("I couldn't turn that into a filter; try e.g. 'unread promotions older than a month'")
    return {"spec": spec, "explanation": _finish(raw.get("explanation"), explain), "unsure": unsure}


def validate_command(raw: dict, text: str, labels, store=None, me: str = "") -> dict:
    """Check a structured reading of an instruction; returns the parse_command result or raises NLError."""
    if not isinstance(raw, dict):
        raise NLError("the AI's answer couldn't be understood")
    kind = raw.get("kind")
    unsure = _strs(raw.get("unsure"))
    explain: list[str] = []
    if kind == "delete" or (kind == "trash" and DELETE_WORDS.search(text)):
        kind = "trash"
        explain.append(TRASH_NOTE)
    if re.search(r"\bpermanent(ly)?\b|\bforever\b", text, re.I) and kind == "trash":
        if TRASH_NOTE not in explain:
            explain.append(TRASH_NOTE)
    if kind not in KINDS:
        raise NLError(f"I can archive, mark as read, trash, label, move, set up a rule or show emails; not {kind!r}")
    always = raw.get("always") is True or bool(ALWAYS_WORDS.search(text))
    rule_action = raw.get("rule_action") if raw.get("rule_action") in ("move", "label", "archive", "read") else None
    if kind == "rule" or (always and kind in ACTION_KINDS):
        rule_action = rule_action or (kind if kind in ACTION_KINDS else None)
        if rule_action == "trash":
            rule_action = "archive"
            unsure.append("rules can't trash new mail automatically: new mail will skip the inbox instead")
        rule_action = rule_action or ("move" if raw.get("folder") else "archive")
        kind = "rule"
    target = _target(raw, text, labels, store, me, unsure, explain)
    label = None
    if kind in ("label", "move") or (kind == "rule" and rule_action in ("move", "label")):
        if not raw.get("folder"):
            raise NLError("which folder? e.g. 'move news@shop.com to Shopping'")
        label = _folder(raw["folder"], labels)
        if label.lower() not in _folder_names(labels):
            explain.append(f"The folder {label} will be created.")
    source = None
    if kind == "move":
        s = raw.get("source") if isinstance(raw.get("source"), str) else ""
        s = s.strip()
        if s.lower() in ("", "inbox"):
            source = "inbox"
        elif s.lower() in ("all", "all mail", "anywhere", "everywhere"):
            source = "all"
        else:
            source = _folder(s, labels, existing=True)
    rule = None
    if kind == "rule":
        rule = _rule_for(target, label, rule_action, labels)
        if "filter" in target and set(target["filter"]) & {"older_than_days", "newer_than_days"}:
            unsure.append("the age only applies to the mail filed now; the rule handles all new mail")
    if kind == "filter":
        label = None
    return {
        "kind": kind,
        "target": target,
        "label": label,
        "source": source,
        "rule": rule,
        "explanation": _finish(raw.get("explanation"), explain),
        "unsure": list(dict.fromkeys(unsure)),
    }


# ---------- the offline parser ----------

UNITS = {"day": 1, "week": 7, "month": 30, "year": 365}
NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "ten": 10, "twelve": 12}
NUM = r"(\d+|an?|one|two|three|four|five|six|ten|twelve)"
AGE = re.compile(r"\b(?:older than|more than|over)\s+" + NUM + r"\s+(day|week|month|year)s?(?:\s+old)?\b")
AGE2 = re.compile(r"\bfrom (?:more than |over )?" + NUM + r"\s+(day|week|month|year)s? ago\b")
NEWER = re.compile(r"\b(?:newer than|in the last|from the last|within the last|past)\s+" + NUM + r"?\s*(day|week|month|year)s?\b")
SIZE = re.compile(r"\b(?:larger|bigger|over|more) than\s+(\d+(?:\.\d+)?)\s*mb\b")
VERBS = [
    ("read", re.compile(r"^mark\s+(.+?)\s+as\s+read$")),
    ("read", re.compile(r"^(?:mark as read|read)\s+(.+)$")),
    ("move", re.compile(r"^(?:move|file|put)\s+(.+?)\s+(?:to|into|in|under)\s+(?:the\s+)?(?:folder\s+)?(.+?)(?:\s+folder)?$")),
    ("label", re.compile(r"^(?:label|tag)\s+(.+?)\s+(?:as|with)\s+(.+)$")),
    ("archive", re.compile(r"^archive\s+(.+)$")),
    ("trash", re.compile(r"^(?:trash|delete|bin|remove|get rid of|clean up|clear)\s+(.+)$")),
    ("filter", re.compile(r"^(?:show(?: me)?|find|list|search(?: for)?|which are|what are)\s+(.+)$")),
]


def _num(v: str | None) -> int:
    if not v:
        return 1
    return int(v) if v.isdigit() else NUMBERS.get(v, 1)


def _what(phrase: str, raw: dict, folders: dict[str, str]) -> None:
    """Fill raw (senders / domain / filter / source) from the 'which emails' part of a sentence."""
    spec: dict = {}
    p = " " + phrase + " "
    for rx, key in ((AGE, "older_than_days"), (AGE2, "older_than_days"), (NEWER, "newer_than_days")):
        m = rx.search(p)
        if m:
            spec[key] = _num(m.group(1)) * UNITS[m.group(2)]
            p = p[: m.start()] + " " + p[m.end() :]
    m = SIZE.search(p)
    if m:
        spec["larger_mb"] = float(m.group(1))
        p = p[: m.start()] + " " + p[m.end() :]
    m = re.search(r"\b(?:from|in|out of)\s+(all mail|everywhere|anywhere)\b", p)
    if m:
        raw["source"] = "all"
        p = p[: m.start()] + " " + p[m.end() :]
    for word, key, val in (
        (r"\bunread\b", "unread", True),
        (r"\bstarred\b", "starred", True),
        (r"\b(?:in|from) (?:the |my )?inbox\b", "in_inbox", True),
        (r"\b(?:newsletters?|mailing lists?|subscriptions?)\b", "has_unsubscribe", True),
    ):
        if re.search(word, p):
            spec[key] = val
            p = re.sub(word, " ", p)
    m = re.search(r"\b(promotions?|promotional|social|updates|forums|primary)\b(?:\s+(?:tab|emails?|mail|messages?))?", p)
    if m:
        spec["category"] = {"promotion": "promotions", "promotional": "promotions"}.get(m.group(1), m.group(1))
        p = p[: m.start()] + " " + p[m.end() :]
    m = re.search(r"\b(?:from|by|sent by)\s+(.+)$", p.strip())
    who = m.group(1) if m else p
    who = re.sub(r"\b(all|every|everything|emails?|mails?|messages?|the|my|of|old|stuff)\b", " ", who)
    who = re.sub(r"\bfrom\b", " ", who)
    tokens = [t for t in re.split(r"\s*(?:,|\band\b|\bor\b|\s)\s*", who.strip()) if t and t not in ("-", "&")]
    for t in tokens:
        if t.lower() in folders and not raw.get("source") and not EMAIL.match(t):
            raw["source"] = t
            continue
        raw.setdefault("senders", []).append(t)
    if spec:
        raw["filter"] = spec


def offline_command(text: str, labels) -> dict:
    """The deterministic reading of a simple instruction, in the same shape as the model's answer."""
    folders = _folder_names(labels)
    t = text.strip().rstrip(".!").strip()
    raw: dict = {"unsure": []}
    m = re.match(r"^(?:always|from now on,?|automatically|in future,?)\s+(.+)$", t, re.I)
    if m:
        t, raw["always"] = m.group(1), True
    m = re.match(r"^(.+?),?\s+(?:from now on|automatically|in future|in the future|going forward|always)$", t, re.I)
    if m:
        t, raw["always"] = m.group(1), True
    low = t.lower()
    for kind, rx in VERBS:
        m = rx.match(low)
        if not m:
            continue
        raw["kind"] = kind
        if kind in ("move", "label"):
            # keep the folder's own spelling from the original text
            start = m.start(2)
            raw["folder"] = t[start : start + len(m.group(2))].strip().strip("\"'")
        _what(m.group(1), raw, folders)
        break
    else:
        raise NLError(
            "I didn't understand that (and no AI model is available). Try: 'archive all from news@shop.com', "
            "'trash promotions older than 1 year', 'move github.com to Dev', 'mark deals@shop.com as read'"
        )
    if raw["kind"] == "trash" and DELETE_WORDS.search(low):
        raw["kind"] = "delete"
    raw["explanation"] = _describe(raw)
    return raw


def offline_filter(text: str, labels) -> dict:
    folders = _folder_names(labels)
    raw: dict = {"unsure": []}
    low = text.strip().rstrip(".?!").lower()
    low = re.sub(r"^(?:show(?: me)?|find|list|search(?: for)?|which are|what are)\s+", "", low)
    _what(low, raw, folders)
    spec = dict(raw.get("filter") or {})
    senders = raw.get("senders") or []
    if len(senders) == 1:
        s = senders[0]
        if DOMAIN.match(s) and not EMAIL.match(s):
            spec["domain"] = s.lstrip("@")
        elif re.search(r"\bbanks?\b|\bfinance\b|\bstatements?\b", s):
            spec["topic"] = "finance"
        else:
            spec["from"] = s
    elif senders:
        words = " ".join(senders)
        if re.search(r"\bbanks?\b|\bfinance\b|\bfinancial\b", words):
            spec["topic"] = "finance"
        else:
            raw["unsure"].append("ignored: " + words)
    if raw.get("source") and raw["source"] != "all":
        spec["folder"] = raw["source"]
    return {"filter": spec, "explanation": "Emails " + _spec_words(spec) + ".", "unsure": raw["unsure"]}


def _spec_words(spec: dict) -> str:
    bits = []
    if spec.get("unread"):
        bits.append("unread")
    if spec.get("category"):
        bits.append(f"in the {spec['category']} tab")
    if spec.get("has_unsubscribe"):
        bits.append("from mailing lists")
    if spec.get("from"):
        bits.append(f"from {spec['from']}")
    if spec.get("domain"):
        bits.append(f"from {spec['domain']}")
    if spec.get("topic") == "finance":
        bits.append("from banks and other financial senders")
    if spec.get("older_than_days"):
        bits.append(f"older than {spec['older_than_days']} days")
    if spec.get("newer_than_days"):
        bits.append(f"from the last {spec['newer_than_days']} days")
    if spec.get("larger_mb"):
        bits.append(f"larger than {spec['larger_mb']:g} MB")
    if spec.get("folder"):
        bits.append(f"in {spec['folder']}")
    return " ".join(bits) or "(everything)"


def _describe(raw: dict) -> str:
    verb = {
        "archive": "Archive",
        "read": "Mark as read",
        "trash": "Move to Trash",
        "delete": "Move to Trash",
        "label": f"Label as {raw.get('folder')}",
        "move": f"Move to {raw.get('folder')}",
        "filter": "Show",
    }[raw["kind"]]
    who = []
    if raw.get("senders"):
        who.append("from " + ", ".join(raw["senders"]))
    spec = raw.get("filter") or {}
    what = _spec_words(spec) if spec else ""
    s = f"{verb} emails {what} {' '.join(who)}".replace("  ", " ").strip()
    if raw.get("always"):
        s += ", now and for new mail from now on"
    return s + "."


# ---------- the public interface ----------


def parse_filter(text: str, labels, backend: str | None = None, *, store: Store | None = None, me: str = "") -> dict:
    """A plain-English description of emails -> {"spec": filter spec, "explanation", "unsure": [...]}.
    backend: "local", "cloud", "offline" (the built-in parser only) or None (the default backend, falling back to
    the built-in parser when no model can be reached). Raises NLError."""
    text = _check_text(text)
    raw, via = _raw(text, labels, store, me, backend, FILTER_SYSTEM, FILTER_SCHEMA, "email_filter", lambda: offline_filter(text, labels))
    out = validate_filter(raw, text, labels)
    out["via"] = via
    return out


def parse_command(text: str, labels, backend: str | None = None, *, store: Store | None = None, me: str = "") -> dict:
    """A plain-English instruction -> {"kind", "target", "label", "source", "rule", "explanation", "unsure"}.

    kind: archive | read | trash | label | move | rule | filter. target: {"filter": spec} | {"senders": [...]} |
    {"domain": d} | {"query": gmail search}. label: the folder (label, move, rule). source: for move, "inbox",
    "all" or a folder name. rule: organize.add_rule's keyword arguments (match, pattern, folder, skip_inbox,
    mark_read, apply_now) when the user said "always" / "from now on". Pass store (and me) so senders are checked
    against the cache. Nothing runs here: the caller previews a plan (to_plan) and applies it once confirmed."""
    text = _check_text(text)
    raw, via = _raw(text, labels, store, me, backend, COMMAND_SYSTEM, COMMAND_SCHEMA, "email_command", lambda: offline_command(text, labels))
    out = validate_command(raw, text, labels, store, me)
    out["via"] = via
    return out


def to_plan(g, store: Store, me: str, cmd: dict, labels=None, **kw) -> actions.Plan:
    """The preview plan (actions.Plan, through every guardrail) for an archive/read/trash/label/move command.
    kw goes to the planner (e.g. include=...)."""
    kind = cmd["kind"]
    if kind not in ACTION_KINDS:
        raise NLError(f"a {kind} isn't an action on emails")
    label = cmd.get("label")
    src = cmd.get("source") or "inbox"
    if kind != "move":
        source = actions.INBOX
    elif src == "inbox":
        source = actions.INBOX
    elif src == "all":
        source = actions.ALL_MAIL
    else:
        lid = _folder_names(labels).get(src.lower()) if labels else None
        source = lid or organize.resolve_folder(g, src)
    t = cmd["target"]
    if "senders" in t:
        return actions.plan(store, kind, t["senders"], label=label, source=source, **kw)
    if "domain" in t:
        who = actions.senders_in_domain(store, t["domain"])
        if not who:
            raise NLError(f"no mail from {t['domain']} in the cache")
        return actions.plan(store, kind, who, label=label, source=source, **kw)
    if "filter" in t:
        return actions.plan_filter(store, me, kind, t["filter"], label=label, source=source, **kw)
    if "query" in t:
        return actions.plan_query(g, store, kind, t["query"], label=label, source=source, **kw)
    raise NLError("the command doesn't say which emails")
