"""Group the mailbox by sender and suggest what to do with each group, using rules only (the AI is optional).

A suggestion is never applied by itself: it's a starting point the user confirms.
"""

from __future__ import annotations

import re
import time

from .store import Store

AUTOMATED = re.compile(r"^(no-?reply|do-?not-?reply|notifications?|alerts?|news(letter)?|info|updates?|marketing|mailer|hello|team)\b")
RECEIPT = re.compile(r"\b(receipt|invoice|order|payment|statement|booking|ticket|confirmation|bill)\b", re.I)
DAY = 86400

# Financial and regulatory senders: statements, contract notes, tax documents, trade and bank alerts. They're often
# unopened (and often carry unsubscribe links), but they matter later, so they are never suggested for unsubscribe or
# trash: keep, or file out of the inbox. Found on a real mailbox, where the "lists you don't open" quick win swept up
# CDSL eCAS statements, NSE/BSE alerts and mutual-fund registrars along with the promotions.
FINANCE_DOMAIN = re.compile(
    r"(^|\.)(cdsl\w*|nsdl\w*|camsonline|kfintech|karvy|nse\.co|nseindia|bseindia|sebi|incometax|gst|epfindia|"
    r"groww|zerodha|upstox|indmoney|angelone|paytmmoney|kuvera|icicidirect|hdfcsec|kotaksecurities|"
    r"[a-z]*bank[a-z]*|[a-z]*mf|[a-z]*amc|[a-z]*mutualfund|[a-z]*life|[a-z]*insurance|lic(india)?|policybazaar)\.",
    re.I,
)
FINANCE_TEXT = re.compile(
    r"\b(statement|contract note|demat|e-?cas|portfolio|mutual fund|sip|nav|folio|dividend|tax|tds|form 16|"
    r"transaction alert|account alert|credit card|debit card|loan|emi|insurance|policy|premium|bank)\b",
    re.I,
)
SECURITY = re.compile(r"\b(security alert|new sign-?in|sign-?in attempt|verification code|password|2-step|account access)\b", re.I)
SECURITY_SENDERS = re.compile(r"^(no-?reply@accounts\.google\.com|google-noreply@google\.com|noreply-accounts@google\.com)$", re.I)


def safe_unsubscribe(url: str | None, mailto: str | None) -> tuple[str | None, str | None]:
    """The sender's own unsubscribe page and address, as links the page may show: https pages only (never http:,
    javascript: or anything else, since the link comes from an email anyone can write), and mailto: addresses."""
    u = (url or "").strip()
    m = (mailto or "").strip()
    good_url = u if u.lower().startswith("https://") and not any(ch in u for ch in ' "<>\n\r') else None
    good_mail = m if m.lower().startswith("mailto:") and not any(ch in m for ch in ' "<>\n\r') else None
    return good_url, good_mail


def is_security(r: dict) -> bool:
    return bool(SECURITY_SENDERS.match(r["from_addr"])) or sum(bool(SECURITY.search(s)) for s in r["subjects"]) >= max(1, len(r["subjects"]) // 2)


def is_finance(r: dict) -> bool:
    domain = r.get("domain") or r["from_addr"].split("@")[-1]
    if FINANCE_DOMAIN.search(domain + "."):
        return True
    text = " ".join([r.get("name") or ""] + r["subjects"])
    return len(FINANCE_TEXT.findall(text)) >= 2


def overview(store: Store, me: str) -> dict:
    with store.db() as c:
        r = c.execute(
            """SELECT COUNT(*) n, COALESCE(SUM(size),0) size,
                      SUM(labels LIKE '% UNREAD %') unread, SUM(labels LIKE '% INBOX %') inbox,
                      COUNT(DISTINCT from_addr) senders,
                      SUM(unsub_url IS NOT NULL OR unsub_mailto IS NOT NULL) subscriptions
               FROM messages WHERE from_addr != ?""",
            (me,),
        ).fetchone()
    return {k: r[k] or 0 for k in r.keys()}


def senders(
    store: Store,
    me: str,
    *,
    search: str = "",
    min_count: int = 1,
    subscriptions_only: bool = False,
    older_than_days: int = 0,
    sort: str = "count",
    limit: int = 500,
) -> list[dict]:
    """One row per sender, with the numbers that matter for cleaning up."""
    order = {
        "count": "n DESC",
        "size": "size DESC",
        "unread": "unread DESC",
        "oldest": "newest ASC",
        "name": "from_addr ASC",
    }.get(sort, "n DESC")
    where, args = ["from_addr != ?"], [me]
    if search:
        where.append("(from_addr LIKE ? OR from_name LIKE ? OR subject LIKE ?)")
        args += [f"%{search}%"] * 3
    having = ["n >= ?"]
    hargs = [min_count]
    if subscriptions_only:
        having.append("subscribed > 0")
    if older_than_days:
        having.append("newest < ?")
        hargs.append(int(time.time()) - older_than_days * DAY)
    sql = f"""
        SELECT from_addr, MAX(from_name) name, MAX(domain) domain, COUNT(*) n, SUM(size) size,
               SUM(labels LIKE '% UNREAD %') unread, SUM(labels LIKE '% INBOX %') inbox,
               SUM(labels LIKE '% STARRED %') starred, SUM(labels LIKE '% IMPORTANT %') important,
               SUM(labels LIKE '% CATEGORY_PROMOTIONS %') promotions, SUM(labels LIKE '% CATEGORY_SOCIAL %') social,
               MIN(date) oldest, MAX(date) newest,
               SUM(unsub_url IS NOT NULL OR unsub_mailto IS NOT NULL) subscribed, MAX(one_click) one_click,
               MAX(unsub_url) unsub_url, MAX(unsub_mailto) unsub_mailto,
               GROUP_CONCAT(subject, ' | ') subjects
        FROM messages WHERE {" AND ".join(where)}
        GROUP BY from_addr HAVING {" AND ".join(having)}
        ORDER BY {order} LIMIT ?"""
    with store.db() as c:
        rows = [dict(r) for r in c.execute(sql, (*args, *hargs, limit))]
    wrote_to, protected, ai = store.sent_to(), store.protected(), store.ai_labels()
    out = []
    for r in rows:
        addr = r["from_addr"]
        r["subjects"] = [s for s in (r["subjects"] or "").split(" | ") if s][:5]
        r["read_rate"] = round(1 - (r["unread"] / r["n"]), 2) if r["n"] else 1.0
        r["you_wrote_to"] = addr in wrote_to
        r["protected"] = addr in protected
        r["has_unsubscribe"] = bool(r["subscribed"])
        r["unsub_url"], r["unsub_mailto"] = safe_unsubscribe(r.get("unsub_url"), r.get("unsub_mailto"))
        r["category"], r["suggestion"], r["why"] = classify(r)
        if addr in ai:
            a = ai[addr]
            r["ai"] = {"category": a["category"], "suggestion": a["suggestion"], "summary": a["summary"], "model": a["model"]}
        out.append(r)
    return out


def classify(r: dict) -> tuple[str, str, str]:
    """(category, suggestion, reason) from the sender's statistics."""
    local = r["from_addr"].split("@")[0]
    if r["protected"]:
        return "protected", "keep", "you protected this sender"
    if r["you_wrote_to"]:
        return "personal", "keep", "you have written to this address"
    if r["starred"]:
        return "important", "keep", f"{r['starred']} starred message" + ("" if r["starred"] == 1 else "s")
    if is_security(r):
        return "security", "keep", "account security alerts: keep these"
    if is_finance(r):
        return (
            "finance",
            "archive" if r["inbox"] else "keep",
            "financial or regulatory mail (statements, alerts): keep it, but it needn't sit in the inbox",
        )
    receipts = sum(bool(RECEIPT.search(s)) for s in r["subjects"])
    if receipts >= max(1, len(r["subjects"]) // 2):
        return "receipts", "archive" if r["inbox"] else "keep", "receipts or orders: worth keeping, not in the inbox"
    if r["has_unsubscribe"]:
        if r["newest"] and r["newest"] < time.time() - 365 * DAY:
            return "newsletter", "trash", "a mailing list that hasn't sent anything in over a year"
        if r["read_rate"] < 0.25 and r["n"] >= 3:
            return "newsletter", "unsubscribe", f"you've opened {round(r['read_rate'] * 100)}% of {r['n']} emails"
        return "newsletter", "archive" if r["inbox"] else "keep", "a mailing list you read"
    if AUTOMATED.match(local):
        return "notifications", "archive" if r["inbox"] else "keep", "an automated sender"
    return "other", "keep", ""


def largest(store: Store, me: str, limit: int = 50) -> list[dict]:
    with store.db() as c:
        rows = c.execute(
            "SELECT id, from_addr, subject, date, size, labels FROM messages WHERE from_addr != ? ORDER BY size DESC LIMIT ?",
            (me, limit),
        )
        return [dict(r) | {"labels": r["labels"].split()} for r in rows]
