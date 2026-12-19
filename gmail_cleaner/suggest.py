"""Suggestions with one-click set-up: rules learnt from account activity (and optionally an AI model), a panel to
organise one folder, the best action for a sender, and hints for the largest emails.

Every suggestion is a plain dict the page can show and apply as it is:

    {id, title, why, source, confidence, affects: {existing, bytes}, and one of
        rule:    {match, pattern, folder, skip_inbox, mark_read, retention_days, retention_action}
                 set up with apply_rule_suggestion (sender / domain / query rules go to organize.add_rule as they are;
                 match "folder" is a retention-only rule for a folder, from the folder panel)
        action:  {kind, target: {filter: spec} | {senders: [...]} | {ids: [...]}, label?, source?}  for the plan endpoint
        actions: [action, ...]  several plans (splitting a folder into sub-folders), each previewed and applied in turn
        merge:   {into: label id, from: [label ids]}  for organize.merge_many
    }

Nothing here changes the mailbox except apply_rule_suggestion, which re-checks the suggestion first. What a model
sees: sender names and addresses, counts, how much was opened, categories and current folders. Never email bodies.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

import requests

from . import analyze, llm, organize
from .gmail import Gmail
from .store import Store

DAY = 86400
CONF = {"high": 0, "medium": 1, "low": 2}
NO_RETENTION = ("finance", "security", "personal", "protected", "important")  # never cleaned on a schedule
NO_RULES = ("security", "personal", "protected", "important")  # stays where it is unless you already file it
FREEMAIL = {
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "hotmail.com",
    "live.com",
    "yahoo.com",
    "icloud.com",
    "me.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
    "gmx.com",
    "zoho.com",
    "yandex.com",
    "mail.com",
    "rediffmail.com",
}
FOLDER_PART = re.compile(r"^[\w][\w &+.,'()\-]{0,59}$")
AI_SENDERS = 40  # senders described to the model


class SuggestError(organize.OrganizeError):
    pass


class Suggestions(list):
    """A list of suggestions, with `note` set when the AI part couldn't run (the activity suggestions are still there)."""

    note: str | None = None
    model: str | None = None


# ---------- helpers ----------


def _sid(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def _mb(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB"


def _rule(match, pattern, folder=None, skip_inbox=True, mark_read=False, retention_days=None, retention_action=None) -> dict:
    return {
        "match": match,
        "pattern": pattern,
        "folder": folder,
        "skip_inbox": bool(skip_inbox),
        "mark_read": bool(mark_read),
        "retention_days": retention_days,
        "retention_action": retention_action if retention_days else None,
    }


def _make(title: str, why: str, source: str, confidence: str, affects: dict, **body) -> dict:
    key = body.get("rule") or body.get("action") or body.get("actions") or body.get("merge")
    return {
        "id": _sid(title if key is None else key),
        "title": title,
        "why": why,
        "source": source,
        "confidence": confidence,
        "affects": affects,
        **body,
    }


def _rank(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda s: (CONF.get(s["confidence"], 3), -s["affects"].get("existing", 0), -s["affects"].get("bytes", 0), s["id"]))


def _sender_rows(store: Store, me: str, min_count: int = 1) -> dict[str, dict]:
    return {r["from_addr"]: r for r in analyze.senders(store, me or "", min_count=min_count, limit=5000)}


def _covered(rules: list[dict], address: str) -> bool:
    """Whether a saved sender or domain rule already handles this address."""
    for r in rules:
        pat = (r.get("pattern") or "").lower().lstrip("@")
        if r["match"] == "sender" and address == pat:
            return True
        if r["match"] == "domain" and (address.endswith("@" + pat) or address.endswith("." + pat)):
            return True
    return False


def _in_scope(rows: dict[str, dict], match: str, pattern: str) -> list[str]:
    pattern = pattern.lower().lstrip("@")
    if match == "sender":
        return [pattern] if pattern in rows else []
    if match == "domain":
        return [a for a in rows if a.endswith("@" + pattern) or a.endswith("." + pattern)]
    return []


def _label_ids(labels: dict[str, str]) -> dict[str, str]:
    return {name.lower(): lid for lid, name in labels.items()}


def _affects(store: Store, senders: list[str], folder_lid: str | None, rule: dict) -> dict:
    """How many emails (and bytes) of these senders the rule would change now."""
    if not senders:
        return {"existing": 0, "bytes": 0}
    cond = []
    if rule.get("folder"):
        cond.append(f"labels NOT LIKE '% {folder_lid} %'" if folder_lid else "1")
    if rule.get("skip_inbox"):
        cond.append("labels LIKE '% INBOX %'")
    if rule.get("mark_read"):
        cond.append("labels LIKE '% UNREAD %'")
    if not cond:
        return {"existing": 0, "bytes": 0}
    marks = ",".join("?" * len(senders))
    with store.db() as c:
        r = c.execute(
            f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE from_addr IN ({marks}) AND ({' OR '.join(cond)})",
            senders,
        ).fetchone()
    return {"existing": r["n"], "bytes": r["b"]}


def _archived_counts(store: Store) -> dict[str, int]:
    """How many of each sender's emails you archived with this app (not undone), from the history."""
    with store.db() as c:
        rows = c.execute(
            "SELECT am.from_addr a, COUNT(*) n FROM action_messages am JOIN actions x ON x.id = am.action_id "
            "WHERE x.kind = 'archive' AND x.undone_at IS NULL GROUP BY am.from_addr"
        ).fetchall()
    return {r["a"]: r["n"] for r in rows}


def check_folder(name: str | None) -> str | None:
    """A sane folder name (a few levels of plain words), or SuggestError."""
    if not name:
        return None
    name = organize.valid_folder(name)
    parts = name.split("/")
    if len(parts) > 3 or not all(FOLDER_PART.match(p) for p in parts):
        raise SuggestError(f"{name!r} isn't a sensible folder name")
    return name


# ---------- rule suggestions from activity ----------


def _activity(store: Store, me: str, labels: dict[str, str], rows: dict[str, dict], rules: list[dict]) -> tuple[list[dict], set[str]]:
    """(suggestions, senders left out on purpose) from how the mailbox is used."""
    history, _ = organize._filing_history(store, me)
    archived = _archived_counts(store)
    lids = _label_ids(labels)
    out: list[dict] = []
    skip: set[str] = set()

    def add(r, rule, title, why, source, conf):
        out.append(_make(title, why, source, conf, _affects(store, [r["from_addr"]], lids.get((rule["folder"] or "").lower()), rule), rule=rule))

    for addr, r in rows.items():
        name = r.get("name") or addr
        if r["protected"] or r["you_wrote_to"] or _covered(rules, addr) or r["n"] < 3:
            skip.add(addr)
            continue
        h = history.get(addr, {"labels": {}, "filed": 0})
        top = organize._top_label(h)
        cat = r["category"]
        # 1. you already file this sender's mail: keep doing it automatically
        if top and top in labels:
            n_top = h["labels"][top][0]
            if n_top >= 3 and n_top < r["n"] and (n_top >= 5 or n_top >= r["n"] / 2):
                folder = labels[top]
                with store.db() as c:
                    in_inbox = c.execute(
                        "SELECT COUNT(*) FROM messages WHERE from_addr=? AND labels LIKE ? AND labels LIKE '% INBOX %'", (addr, f"% {top} %")
                    ).fetchone()[0]
                rule = _rule("sender", addr, folder, skip_inbox=in_inbox <= n_top / 2)
                conf = "high" if n_top >= 5 and n_top >= r["n"] * 0.3 else "medium"
                add(
                    r,
                    rule,
                    f"Keep filing {name} into {folder} automatically",
                    f"you filed {n_top} of their {r['n']} emails under {folder}",
                    "activity",
                    conf,
                )
                continue
        if cat in NO_RULES:
            skip.add(addr)
            continue
        # 2. you archive this sender's mail: let it skip the inbox
        if archived.get(addr, 0) >= 3 and r["inbox"] <= r["n"] * 0.2:
            rule = _rule("sender", addr, None, skip_inbox=True)
            why = f"you archived {_plural(archived[addr], 'email')} from them and {r['inbox']} of {r['n']} are left in the inbox"
            add(r, rule, f"Archive {name} automatically", why, "activity", "high" if archived[addr] >= 5 else "medium")
            continue
        brand = organize._brand(r["domain"] or addr.split("@")[-1])
        promo = r["promotions"] >= r["n"] / 2
        # 3. finance: its own folder, never cleaned on a schedule
        if cat == "finance":
            rule = _rule("sender", addr, "Finance", skip_inbox=True)
            add(
                r,
                rule,
                f"File {name} under Finance",
                "financial or regulatory mail: kept, never trashed, but it needn't sit in the inbox",
                "rules-of-thumb",
                "medium",
            )
            continue
        # 4. lots of mail you never open
        if r["n"] >= 10 and r["read_rate"] < 0.1:
            if cat == "notifications":
                folder, days = f"Notifications/{brand}", 30
            elif promo:
                folder, days = "Shopping", 30
            else:
                folder, days = "Newsletters", None
            rule = _rule("sender", addr, folder, skip_inbox=True, mark_read=True, retention_days=days, retention_action="trash" if days else None)
            why = f"you opened {round(r['read_rate'] * 100)}% of their {r['n']} emails"
            title = f"File {name} into {folder}, mark it read" + (f" and trash it after {days} days" if days else "")
            add(r, rule, title, why, "activity", "high")
            continue
        # 5. rules of thumb by category
        if cat == "notifications":
            folder = f"Notifications/{brand}"
            rule = _rule("sender", addr, folder, skip_inbox=True, retention_days=90, retention_action="archive")
            add(
                r,
                rule,
                f"File {name} notifications into {folder}",
                "automated notifications: out of the inbox, tidied after 90 days",
                "rules-of-thumb",
                "medium",
            )
        elif cat == "receipts":
            rule = _rule("sender", addr, "Receipts", skip_inbox=True)
            add(r, rule, f"File {name} under Receipts", "receipts and orders: worth keeping, not in the inbox", "rules-of-thumb", "medium")
        elif cat == "newsletter" and r["read_rate"] >= 0.5:
            rule = _rule("sender", addr, "Newsletters", skip_inbox=False)
            why = f"a newsletter you read ({round(r['read_rate'] * 100)}% opened): labelled, kept in the inbox"
            add(r, rule, f"Label {name} as Newsletters", why, "activity", "medium")
        elif promo:
            rule = _rule("sender", addr, "Shopping", skip_inbox=True)
            add(r, rule, f"File {name} under Shopping", "Gmail files it under Promotions", "rules-of-thumb", "low")
    return _domain_rules(store, out, rows, rules, lids), skip


def _domain_rules(store: Store, out: list[dict], rows: dict[str, dict], rules: list[dict], lids: dict[str, str]) -> list[dict]:
    """Several addresses of one domain going to the same place become one domain rule."""
    by_domain: dict[str, list[dict]] = {}
    for s in out:
        r = rows[s["rule"]["pattern"]]
        dom = (r["domain"] or r["from_addr"].split("@")[-1]).lower()
        if dom and dom not in FREEMAIL:
            by_domain.setdefault(dom, []).append(s)
    for dom, group in by_domain.items():
        if len(group) < 2:
            continue
        everyone = _in_scope(rows, "domain", dom)
        if any(rows[a]["protected"] or rows[a]["you_wrote_to"] or rows[a]["category"] in NO_RULES for a in everyone):
            continue
        if any(r["match"] == "domain" and r["pattern"].lower().lstrip("@") == dom for r in rules):
            continue
        shapes = {(s["rule"]["folder"], s["rule"]["skip_inbox"], s["rule"]["mark_read"]) for s in group}
        if len(shapes) != 1:
            continue
        cats = {rows[s["rule"]["pattern"]]["category"] for s in group}
        base = group[0]["rule"]
        retention = all(s["rule"]["retention_days"] for s in group) and not cats & set(NO_RETENTION)
        rule = _rule(
            "domain",
            dom,
            base["folder"],
            base["skip_inbox"],
            base["mark_read"],
            min(s["rule"]["retention_days"] for s in group) if retention else None,
            base["retention_action"] if retention else None,
        )
        addrs = [s["rule"]["pattern"] for s in group]
        conf = min((s["confidence"] for s in group), key=lambda c: CONF[c])
        where = f"into {base['folder']}" if base["folder"] else "out of the inbox"
        why = f"{len(addrs)} addresses at {dom} ({', '.join(addrs[:3])}{'…' if len(addrs) > 3 else ''}) would each get the same rule"
        s = _make(
            f"File everything from {dom} {where}",
            why,
            group[0]["source"],
            conf,
            _affects(store, everyone, lids.get((base["folder"] or "").lower()), rule),
            rule=rule,
        )
        s["senders"] = addrs
        out = [x for x in out if x not in group] + [s]
    return out


# ---------- the AI's proposals ----------

RULES_SYSTEM = (
    "You help someone organise their Gmail with rules that file new mail automatically. You get a summary of "
    "their top senders (address, name, email count, percent opened, a category, an AI label if any, the folders "
    "their mail is in now) and the folders that exist. Propose up to 12 useful rules. Each rule matches one listed "
    "sender address, or a domain that listed senders use, and files it into a short folder name (nested with '/', "
    "e.g. 'Notifications/GitHub'; prefer existing folders), optionally skipping the inbox and marking it read. "
    "Retention (archive or trash mail older than N days) only for promotions and notifications, never for banks, "
    "statements, taxes, receipts, security alerts or people. Don't propose rules for people. 'why' is one short "
    "sentence of evidence from the numbers."
)
RULES_SCHEMA = {
    "type": "object",
    "properties": {
        "rules": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "properties": {
                    "match": {"type": "string", "enum": ["sender", "domain"]},
                    "pattern": {"type": "string", "maxLength": 200},
                    "folder": {"type": "string", "maxLength": 100},
                    "skip_inbox": {"type": "boolean"},
                    "mark_read": {"type": "boolean"},
                    "retention_days": {"type": "integer", "minimum": 0, "maximum": 3650},
                    "retention_action": {"type": "string", "enum": ["none", "archive", "trash"]},
                    "why": {"type": "string", "maxLength": 200},
                },
                "required": ["match", "pattern", "folder", "skip_inbox", "mark_read", "retention_days", "retention_action", "why"],
            },
        }
    },
    "required": ["rules"],
}


def describe_senders(store: Store, me: str, rows: list[dict], labels: dict[str, str]) -> list[dict]:
    """The compact, body-free summary of senders a model sees."""
    history, _ = organize._filing_history(store, me)
    out = []
    for r in rows:
        h = history.get(r["from_addr"], {"labels": {}})
        out.append(
            {
                "address": r["from_addr"],
                "name": (r.get("name") or "")[:80],
                "emails": r["n"],
                "opened_percent": round(r["read_rate"] * 100),
                "category": r["category"],
                "ai_label": (r.get("ai") or {}).get("category"),
                "folders": sorted(labels.get(lid, lid) for lid in h["labels"])[:5],
            }
        )
    return out


def _ask_rules(backend: str, payload: dict) -> tuple[list[dict], str]:
    cfg = llm.config(backend)
    model = llm._pick_local_model(cfg) if backend == "local" else cfg["model"]
    body = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 3000,
        "messages": [{"role": "system", "content": RULES_SYSTEM}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "rules", "strict": True, "schema": RULES_SCHEMA}},
    }
    if cfg["backend"] == "local":
        body["chat_template_kwargs"] = {"enable_thinking": False, "reasoning_effort": "low"}
    elif "gpt-oss" in model:
        body["reasoning_effort"] = "low"
    headers = {"Content-Type": "application/json", "User-Agent": "gmail-cleaner/1.0"}
    if cfg["key"]:
        headers["Authorization"] = f"Bearer {cfg['key']}"
    try:
        r = requests.post(cfg["url"] + "/chat/completions", json=body, headers=headers, timeout=300)
    except requests.RequestException as e:
        raise llm.LLMError(f"cannot reach the model at {cfg['url']}") from e
    if r.status_code == 429:
        raise llm.LLMError("the model's rate limit or quota is used up; try again later")
    if r.status_code >= 400:
        raise llm.LLMError(f"model error {r.status_code}")
    try:
        text = r.json()["choices"][0]["message"].get("content") or ""
        rules = json.loads(text)["rules"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise llm.LLMError("the model's reply wasn't the JSON asked for") from e
    if not isinstance(rules, list):
        raise llm.LLMError("the model's reply wasn't the JSON asked for")
    return rules, f"{backend}:{model}"


def validate_rule(rule: dict, rows: dict[str, dict], rules: list[dict]) -> dict:
    """A clean rule dict, or SuggestError: a known sender or domain without a rule yet, not a person or a protected
    sender, a sensible folder, and no scheduled clean-up of finance, security or personal mail."""
    if not isinstance(rule, dict):
        raise SuggestError("a rule must be an object")
    match = str(rule.get("match") or "")
    pattern = str(rule.get("pattern") or "").strip().lower().lstrip("@" if match == "domain" else "")
    if match not in ("sender", "domain", "folder"):
        raise SuggestError("a suggested rule matches a sender, a domain or a folder")
    days = rule.get("retention_days") or None
    action = rule.get("retention_action") or None
    if action == "none":
        action = None
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
            raise SuggestError("retention is 1 to 3650 days")
        if action not in ("archive", "trash"):
            raise SuggestError("retention is archive or trash")
    else:
        action = None
    if match == "folder":
        folder = check_folder(rule.get("folder") or pattern)
        if not days:
            raise SuggestError("a folder rule needs a retention period")
        if any(r.get("folder") and r["folder"].lower() == folder.lower() and r.get("retention_days") for r in rules):
            raise SuggestError(f"{folder} already has a retention rule")
        return _rule("folder", folder, folder, False, False, days, action)
    who = _in_scope(rows, match, pattern)
    if not who or (match == "domain" and pattern in FREEMAIL):
        raise SuggestError(f"no mail from {pattern} in the cache")
    for a in who:
        r = rows[a]
        if r["protected"]:
            raise SuggestError(f"{a} is a protected sender")
        if r["you_wrote_to"]:
            raise SuggestError(f"{a} is someone you write to")
        if days and r["category"] in NO_RETENTION:
            raise SuggestError(f"{a} is {r['category']} mail: it's never cleaned on a schedule")
    if match == "sender" and _covered(rules, pattern):
        raise SuggestError(f"{pattern} already has a rule")
    if match == "domain" and any(r["match"] == "domain" and r["pattern"].lower().lstrip("@") == pattern for r in rules):
        raise SuggestError(f"{pattern} already has a rule")
    folder = check_folder(rule.get("folder"))
    skip, read = bool(rule.get("skip_inbox")), bool(rule.get("mark_read"))
    if not folder and not skip and not read and not days:
        raise SuggestError("the rule does nothing")
    if days and not folder:
        raise SuggestError("retention needs a folder")
    return _rule(match, pattern, folder, skip, read, days, action)


def _ai(store, me, labels, rows, rules, skip, backend) -> tuple[list[dict], str]:
    candidates = [r for a, r in sorted(rows.items(), key=lambda kv: -kv[1]["n"]) if a not in skip][:AI_SENDERS]
    if not candidates:
        return [], ""
    payload = {
        "senders": describe_senders(store, me, candidates, labels),
        "folders": sorted(n for lid, n in labels.items() if lid.startswith("Label_"))[:100],
    }
    proposals, model = _ask_rules(backend, payload)
    lids = _label_ids(labels)
    out = []
    for p in proposals[:20]:
        try:
            rule = validate_rule(p, rows, rules)
        except (SuggestError, organize.OrganizeError, TypeError, ValueError):
            continue
        if rule["match"] == "folder":
            continue
        who = _in_scope(rows, rule["match"], rule["pattern"])
        if any(a in skip for a in who):
            continue
        what = f"into {rule['folder']}" if rule["folder"] else "out of the inbox"
        title = f"File {rule['pattern']} {what}" + (", mark it read" if rule["mark_read"] else "")
        if rule["retention_days"]:
            title += f", {rule['retention_action']} after {rule['retention_days']} days"
        why = str(p.get("why") or "suggested by the AI from your sender statistics")[:200]
        s = _make(title, why, "ai", "medium", _affects(store, who, lids.get((rule["folder"] or "").lower()), rule), rule=rule)
        if rule["match"] == "domain":
            s["senders"] = who
        out.append(s)
    return out, model


def _addresses(s: dict, rows: dict[str, dict]) -> set[str]:
    return set(_in_scope(rows, s["rule"]["match"], s["rule"]["pattern"])) if s.get("rule") else set()


def rule_suggestions(store: Store, me: str, labels: dict[str, str], use_ai: bool = False, backend: str | None = None, limit: int = 20) -> Suggestions:
    """Rules worth setting up, learnt from how you file, archive and read mail (plus an AI model's proposals with
    use_ai), best first. Senders with a rule already, protected senders and people you write to are left out, and
    no sender gets two suggestions."""
    rows = _sender_rows(store, me)
    rules = store.rules()
    out, skip = _activity(store, me, labels, rows, rules)
    result = Suggestions()
    if use_ai:
        try:
            proposals, result.model = _ai(store, me, labels, rows, rules, skip, backend or llm.default_backend())
        except llm.LLMError as e:
            proposals = []
            result.note = f"The AI model didn't answer ({e}); these come from your mailbox activity."
        taken: dict[str, dict] = {}
        for s in out:
            for a in _addresses(s, rows):
                taken[a] = s
        for p in proposals:
            clash = {id(taken[a]): taken[a] for a in _addresses(p, rows) if a in taken}
            if any(c["source"] == "activity" or c["rule"]["match"] == "domain" for c in clash.values()):
                continue  # what you already do beats a guess
            out = [s for s in out if id(s) not in clash] + [p]
            for a in _addresses(p, rows):
                taken[a] = p
    # one suggestion per sender, best first
    seen: set[str] = set()
    for s in _rank(out):
        who = _addresses(s, rows)
        if who & seen:
            continue
        seen |= who
        result.append(s)
        if len(result) >= limit:
            break
    return result


def apply_rule_suggestion(g: Gmail, store: Store, suggestion: dict) -> dict:
    """One-click set-up: check the suggestion again against the mailbox as it is now, then create the rule (its
    Gmail filter, and the mail already matching filed now)."""
    rule = (suggestion or {}).get("rule")
    if not isinstance(rule, dict):
        raise SuggestError("that suggestion has no rule to set up")
    rows = _sender_rows(store, store.get_meta("me") or "")
    rule = validate_rule(rule, rows, store.rules())
    if rule["match"] == "folder":
        return organize.add_retention_rule(store, rule["folder"], rule["retention_days"], rule["retention_action"])
    return organize.add_rule(g, store, **rule)


# ---------- the folder panel ----------

AGE_BUCKETS = [("last 30 days", 0, 30), ("1–6 months", 30, 182), ("6–12 months", 182, 365), ("1–2 years", 365, 730), ("older", 730, None)]


def _folder_category(rows: dict[str, dict], counts: dict[str, int]) -> tuple[str, set[str]]:
    """(the main kind of mail in the folder, every category present)."""
    weight: dict[str, int] = {}
    for a, n in counts.items():
        r = rows.get(a)
        if not r:
            continue
        cat = "promotions" if r["promotions"] >= r["n"] / 2 and r["category"] in ("newsletter", "other", "notifications") else r["category"]
        weight[cat] = weight.get(cat, 0) + n
    if not weight:
        return "other", set()
    return max(weight.items(), key=lambda kv: kv[1])[0], set(weight)


RETENTION_FOR = {"promotions": ("trash", 90), "notifications": ("trash", 180), "newsletter": ("trash", 365)}


def folder_panel(store: Store, me: str, label_id: str, labels: dict[str, str]) -> dict:
    """Everything to organise one folder: its numbers, sub-folders, top senders, ages, rules and one-click suggestions."""
    name = labels.get(label_id)
    if not name:
        raise SuggestError("no such folder")
    like = f"% {label_id} %"
    now = int(time.time())
    with store.db() as c:
        f = c.execute(
            "SELECT COUNT(*) n, SUM(labels LIKE '% UNREAD %') unread, COALESCE(SUM(size),0) b, MIN(date) oldest, MAX(date) newest, "
            "SUM(labels LIKE '% INBOX %') inbox FROM messages WHERE labels LIKE ?",
            (like,),
        ).fetchone()
        senders = [
            dict(r)
            for r in c.execute(
                "SELECT from_addr, MAX(from_name) name, MAX(domain) domain, COUNT(*) count, COALESCE(SUM(size),0) bytes, "
                "SUM(labels LIKE '% UNREAD %') unread, SUM(labels LIKE '% INBOX %') inbox FROM messages "
                "WHERE labels LIKE ? AND from_addr != ? GROUP BY from_addr ORDER BY count DESC",
                (like, me),
            )
        ]
        by_age = []
        for label, lo, hi in AGE_BUCKETS:
            cond, args = "date <= ?", [now - lo * DAY]
            if hi is not None:
                cond += " AND date > ?"
                args.append(now - hi * DAY)
            r = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE labels LIKE ? AND {cond}", (like, *args)).fetchone()
            by_age.append({"label": label, "count": r["n"], "bytes": r["b"]})
    counts = store.label_counts()
    folder = {
        "id": label_id,
        "name": name,
        "count": f["n"],
        "unread": f["unread"] or 0,
        "bytes": f["b"],
        "oldest": f["oldest"],
        "newest": f["newest"],
        "inbox": f["inbox"] or 0,
    }
    subs = sorted(
        (
            {"id": lid, "name": n, "count": counts.get(lid, {}).get("total", 0), "unread": counts.get(lid, {}).get("unread", 0)}
            for lid, n in labels.items()
            if n.lower().startswith(name.lower() + "/")
        ),
        key=lambda s: s["name"].lower(),
    )
    all_rules = store.rules()
    rules = [r for r in all_rules if (r.get("folder") or "").lower() == name.lower()]
    rows = _sender_rows(store, me)
    return {
        "folder": folder,
        "subfolders": subs,
        "top_senders": [{k: s[k] for k in ("from_addr", "name", "count", "bytes", "unread")} for s in senders[:10]],
        "by_age": by_age,
        "rules": rules,
        "suggestions": _rank(_folder_suggestions(store, me, folder, labels, senders, subs, rules, all_rules, rows)),
    }


def _folder_suggestions(store, me, folder, labels, senders, subs, rules, all_rules, rows) -> list[dict]:
    lid, name, total = folder["id"], folder["name"], folder["count"]
    out: list[dict] = []
    in_folder = {"label_ids": [lid]}
    sub_ids = [s["id"] for s in subs]

    # split into sub-folders by sender domain
    if total > 100:
        groups: dict[str, dict] = {}
        with store.db() as c:
            for s in senders:
                if sub_ids:
                    in_sub = c.execute(
                        f"SELECT COUNT(*) FROM messages WHERE from_addr=? AND labels LIKE ? AND ({' OR '.join(['labels LIKE ?'] * len(sub_ids))})",
                        (s["from_addr"], f"% {lid} %", *[f"% {x} %" for x in sub_ids]),
                    ).fetchone()[0]
                    if in_sub >= s["count"] / 2:
                        continue
                dom = (s["domain"] or s["from_addr"].split("@")[-1]).lower()
                key = s["from_addr"] if dom in FREEMAIL else dom
                g = groups.setdefault(key, {"senders": [], "count": 0, "domain": dom})
                g["senders"].append(s["from_addr"])
                g["count"] += s["count"]
        big = sorted((g for g in groups.values() if g["count"] >= max(10, total * 0.05)), key=lambda g: -g["count"])
        if 2 <= len(big) <= 8 and sum(g["count"] for g in big) >= total * 0.6:
            used, parts, acts, keep_rules = set(), [], [], []
            skip_inbox = folder["inbox"] < total / 2
            for g in big:
                brand = organize._brand(g["domain"]) if g["domain"] not in FREEMAIL else g["senders"][0].split("@")[0]
                sub = f"{name}/{brand}"
                if sub.lower() in used:
                    sub = f"{name}/{g['domain']}"
                used.add(sub.lower())
                parts.append(f"{sub} ({g['count']:,})")
                acts.append({"kind": "move", "target": {"senders": g["senders"]}, "label": sub, "source": lid})
                for a in g["senders"]:
                    if not _covered(all_rules, a) or any(r["match"] == "sender" and r["pattern"] == a and r.get("folder") == name for r in all_rules):
                        keep_rules.append(_rule("sender", a, sub, skip_inbox=skip_inbox))
            title = f"Split {name} into " + " and ".join(", ".join(parts).rsplit(", ", 1))
            why = f"{len(big)} senders make up {sum(g['count'] for g in big):,} of the {total:,} emails in {name}"
            s = _make(title, why, "activity", "medium", {"existing": sum(g["count"] for g in big), "bytes": 0}, actions=acts)
            s["kind"] = "split"
            s["rules"] = keep_rules  # optional: file their future mail straight into the sub-folders
            out.append(s)

    # mark all read
    if folder["unread"] > 20:
        s = _make(
            f"Mark all {folder['unread']:,} unread emails in {name} as read",
            f"{folder['unread']:,} of {total:,} are unread",
            "activity",
            "high" if folder["unread"] >= total * 0.5 else "medium",
            {"existing": folder["unread"], "bytes": 0},
            action={"kind": "read", "target": {"filter": {**in_folder, "unread": True}}},
        )
        s["kind"] = "read"
        out.append(s)

    # archive what's still in the inbox
    if folder["inbox"]:
        s = _make(
            f"Archive the {_plural(folder['inbox'], 'email')} from {name} still in the inbox",
            f"they're filed under {name} already, so they stay there, out of the inbox",
            "activity",
            "high" if folder["inbox"] >= 10 else "medium",
            {"existing": folder["inbox"], "bytes": 0},
            action={"kind": "archive", "target": {"filter": {**in_folder, "in_inbox": True}}},
        )
        s["kind"] = "archive"
        out.append(s)

    # a retention rule for old mail
    counts = {s["from_addr"]: s["count"] for s in senders}
    main, cats = _folder_category(rows, counts)
    if not any(r.get("retention_days") for r in rules) and not cats & set(NO_RETENTION) and main in RETENTION_FOR:
        act, days = RETENTION_FOR[main]
        with store.db() as c:
            r = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM messages WHERE labels LIKE ? AND date < ? AND labels NOT LIKE '% STARRED %'",
                (f"% {lid} %", int(time.time()) - days * DAY),
            ).fetchone()
        if r["n"]:
            s = _make(
                f"{act.capitalize()} {name} mail older than {days} days, from now on",
                f"mostly {main} mail; {_plural(r['n'], 'email')} ({_mb(r['b'])}) are older than that now. Starred and important mail is kept",
                "rules-of-thumb",
                "medium",
                {"existing": r["n"], "bytes": r["b"]},
                rule=_rule("folder", name, name, False, False, days, act),
            )
            s["kind"] = "retention"
            out.append(s)

    # merge with a similar folder
    for m in organize.suggest_merges(store, me, labels):
        ids = [m["into"]["id"]] + [x["id"] for x in m["merge"]]
        if lid not in ids:
            continue
        others = [x["name"] for x in m["merge"]]
        s = _make(
            f"Merge {', '.join(others)} into {m['into']['name']}",
            m["reason"],
            "activity",
            "medium",
            {"existing": sum(x["count"] for x in m["merge"]), "bytes": 0},
            merge={"into": m["into"]["id"], "from": [x["id"] for x in m["merge"]]},
        )
        s["kind"] = "merge"
        out.append(s)

    # auto-file senders that only ever land in this folder
    history, _ = organize._filing_history(store, me)
    for snd in senders:
        a = snd["from_addr"]
        r = rows.get(a)
        if not r or snd["count"] < 3 or _covered(all_rules, a) or r["protected"] or r["you_wrote_to"]:
            continue
        folders = set(history.get(a, {}).get("labels", {}))
        if folders - {lid} - set(sub_ids):
            continue
        left = r["n"] - snd["count"]
        rule = _rule("sender", a, name, skip_inbox=snd["inbox"] <= snd["count"] / 2)
        title = f"File {r.get('name') or a} into {name} automatically"
        why = f"all {_plural(snd['count'], 'email')} you've filed from them are in {name}" + (f"; {left} more aren't filed yet" if left else "")
        s = _make(title, why, "activity", "high" if snd["count"] >= 5 else "medium", {"existing": left, "bytes": 0}, rule=rule)
        s["kind"] = "auto-file"
        out.append(s)
        if sum(1 for x in out if x.get("kind") == "auto-file") >= 5:
            break
    return out


# ---------- one sender ----------

SOURCE = {"history": "activity", "rule": "activity", "ai": "ai", "rules-of-thumb": "rules-of-thumb"}


def sender_suggestion(store: Store, me: str, sender: str, labels: dict[str, str]) -> dict | None:
    """The single best one-click action for a sender, or None (leave it). Clean-up beats filing for lists you
    don't read; people, protected senders and security alerts are left alone."""
    sender = (sender or "").strip().lower()
    r = next((x for x in analyze.senders(store, me, search=sender, min_count=1, limit=50) if x["from_addr"] == sender), None)
    if not r or r["protected"] or r["you_wrote_to"] or r["category"] in ("security", "important"):
        return None
    ai = r.get("ai") or {}
    name = r.get("name") or sender
    target = {"senders": [sender]}
    size = {"existing": r["n"], "bytes": r["size"] or 0}
    keepers = r["category"] in NO_RETENTION
    # 1. lists you don't read, and old dead lists
    if not keepers and (r["suggestion"] in ("unsubscribe", "trash") or ai.get("suggestion") in ("unsubscribe", "trash")):
        sugg = r["suggestion"] if r["suggestion"] in ("unsubscribe", "trash") else ai["suggestion"]
        agree = ai.get("suggestion") == sugg
        src = "ai" if r["suggestion"] not in ("unsubscribe", "trash") else "activity"
        why = r["why"] if src == "activity" else f"AI: {ai.get('summary') or 'not worth keeping'}"
        conf = "high" if agree and src == "activity" else "medium"
        if sugg == "unsubscribe" and r["has_unsubscribe"]:
            s = _make(f"Unsubscribe from {name}", why, src, conf, size, action={"kind": "unsubscribe", "target": target})
            s["unsub_url"], s["one_click"] = r["unsub_url"], bool(r["one_click"])
            return s
        return _make(
            f"Trash {_plural(r['n'], 'email')} from {name}",
            why + " (recoverable for 30 days)",
            src,
            conf,
            size,
            action={"kind": "trash", "target": target},
        )
    # 2. a folder: from your filing history, a saved rule, the AI's label or rules of thumb
    rec = organize.recommend_for_sender(store, me, sender, labels)
    if rec and rec["source"] != "rule":
        rule = _rule("sender", sender, rec["folder"], skip_inbox=True)
        lids = _label_ids(labels)
        try:
            rule = validate_rule(rule, _sender_rows(store, me), store.rules())
        except organize.OrganizeError:
            rule = None
        title = ("AI: " if rec["source"] == "ai" else "") + f"Move to {rec['folder']}"
        if rule:
            return _make(
                title,
                rec["reason"],
                SOURCE[rec["source"]],
                rec["confidence"],
                _affects(store, [sender], lids.get(rec["folder"].lower()), rule),
                rule=rule,
            )
        action = {"kind": "move", "target": target, "label": rec["folder"]}
        return _make(title, rec["reason"], SOURCE[rec["source"]], rec["confidence"], {"existing": r["inbox"], "bytes": 0}, action=action)
    # 3. archive what's in the inbox
    if r["suggestion"] == "archive" and r["inbox"]:
        return _make(
            f"Archive {_plural(r['inbox'], 'email')} from {name}",
            r["why"],
            "rules-of-thumb",
            "medium",
            {"existing": r["inbox"], "bytes": 0},
            action={"kind": "archive", "target": target},
        )
    return None


# ---------- the largest emails ----------


def largest_suggestions(store: Store, me: str, limit: int = 50) -> list[dict]:
    """Hints for the largest emails: "trash" (old, unread promotions, notifications and lists) or "keep" (starred,
    important, from people you write to, finance and security), each with its reason and a one-click action."""
    rows = analyze.largest(store, me, limit=limit)
    senders = _sender_rows(store, me)
    wrote_to = store.sent_to()
    now = time.time()
    out = []
    for m in rows:
        labs = set(m["labels"])
        r = senders.get(m["from_addr"])
        cat = r["category"] if r else "other"
        age = int((now - (m["date"] or now)) / DAY)
        size = _mb(m["size"] or 0)
        hint, reason = None, ""
        if "STARRED" in labs:
            hint, reason = "keep", "you starred it"
        elif m["from_addr"] in wrote_to:
            hint, reason = "keep", "from someone you write to"
        elif cat in ("finance", "security", "protected", "personal", "important"):
            hint, reason = (
                "keep",
                {"finance": "financial mail: worth keeping", "security": "an account security email"}.get(cat, "from a sender you keep"),
            )
        elif "IMPORTANT" in labs:
            hint, reason = "keep", "Gmail marked it important"
        elif (
            "UNREAD" in labs
            and age >= 180
            and (
                "CATEGORY_PROMOTIONS" in labs
                or "CATEGORY_SOCIAL" in labs
                or cat in ("newsletter", "notifications")
                or (r and r["promotions"] >= r["n"] / 2)
            )
        ):
            kind = (
                "promotion"
                if "CATEGORY_PROMOTIONS" in labs or (r and r["promotions"] >= r["n"] / 2)
                else {"newsletter": "newsletter"}.get(cat, "notification")
            )
            hint, reason = "trash", f"likely safe to trash: an unread {kind} from {age // 30} months ago, {size}"
        if not hint:
            continue
        s = {
            "id": m["id"],
            "from_addr": m["from_addr"],
            "subject": m["subject"],
            "size": m["size"],
            "date": m["date"],
            "hint": hint,
            "reason": reason,
        }
        s["action"] = {"kind": "trash", "target": {"ids": [m["id"]]}} if hint == "trash" else None
        out.append(s)
    return out
