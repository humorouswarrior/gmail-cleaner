"""A small client for the Gmail REST API (v1): only what the cleaner needs.

Talks plain HTTPS through an authorised `requests` session, so the same code runs against Google and
against the fake Gmail server used by the tests and by demo mode (GMAIL_API_URL). Retries rate-limit
and server errors with backoff, and keeps under Gmail's per-user quota (250 units/s; metadata reads
cost 5 units each).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor

import requests

API = "https://gmail.googleapis.com/gmail/v1/users/me"
DEFAULT_RATE = 4.0  # metadata reads/s: a real project (6,000 units/min/user) sustained about 3.7/s, so start just above it
METADATA_HEADERS = ["From", "To", "Cc", "Subject", "Date", "List-Unsubscribe", "List-Unsubscribe-Post"]
# system labels the cleaner changes: archive = -INBOX, read = -UNREAD
INBOX, UNREAD, TRASH, STARRED, IMPORTANT, SENT = "INBOX", "UNREAD", "TRASH", "STARRED", "IMPORTANT", "SENT"


_progress = threading.local()


class track:
    """Context manager: while active in this thread, every batch of messages changed calls on_ids(count). The web
    app uses it to show a real progress bar for any action, without the engine knowing about progress."""

    def __init__(self, on_ids):
        self.on_ids = on_ids

    def __enter__(self):
        self.prev = getattr(_progress, "on_ids", None)
        _progress.on_ids = self.on_ids
        return self

    def __exit__(self, *exc):
        _progress.on_ids = self.prev


def _report(n: int) -> None:
    cb = getattr(_progress, "on_ids", None)
    if cb and n:
        cb(n)


class GmailError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Gmail API error {status}: {message}")
        self.status = status


def explain(status: int, msg: str) -> str:
    """Gmail's error, plus what to do about the common ones on a real account."""
    low = msg.lower()
    if status == 401:
        return msg + " (the sign-in is no longer valid: run `gmail-cleaner auth`)"
    if "insufficient" in low and ("permission" in low or "scope" in low):
        return msg + " (the sign-in lacks a permission the tool needs: run `gmail-cleaner auth` and allow both)"
    if "has not been used in project" in low or "is disabled" in low or "accessnotconfigured" in low:
        return msg + " (turn on the Gmail API in your Google Cloud project: docs/SETUP-GOOGLE.md, step 2)"
    if status == 429 or "quota" in low:
        return msg + " (Gmail's rate limit: wait a minute and try again)"
    return msg


class HistoryExpired(Exception):
    """The stored historyId is too old for an incremental sync: do a full one."""


class RateGate:
    """At most `per_second` calls per second, across threads. Adapts: Gmail's rate-limit replies halve the rate
    (down to `floor`), and a run of successes brings it back up step by step (to the starting rate). Gmail's
    per-user limits differ between projects, so a fixed rate is either slow or, on a new project, too fast."""

    def __init__(self, per_second: float, floor: float = 2.0):
        self.max_rate = self.rate = per_second
        self.floor = min(floor, per_second)
        self.lock = threading.Lock()
        self.next = 0.0
        self.ok_streak = 0
        self.last_slowdown = -1e9

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next - now
            self.next = max(now, self.next) + 1.0 / self.rate
        if delay > 0:
            time.sleep(delay)

    def pause(self, seconds: float) -> None:
        """Hold every worker for `seconds` (Gmail's quota is per user and per minute: when it says stop, all of
        them must stop, not just the one that was refused)."""
        with self.lock:
            self.next = max(self.next, time.monotonic() + seconds)

    def slow_down(self) -> None:
        """Halve the rate, once per burst: parallel workers hit the same limit together, and each of their
        replies must not halve it again (found on a real account: 8 workers took 20/s to the floor at once)."""
        with self.lock:
            now = time.monotonic()
            self.ok_streak = 0
            if now - self.last_slowdown < 10:
                return
            self.last_slowdown = now
            self.rate = max(self.floor, self.rate / 2)

    def success(self) -> None:
        with self.lock:
            self.ok_streak += 1
            if self.ok_streak >= 100 and self.rate < self.max_rate:
                self.rate = min(self.max_rate, self.rate * 1.25)
                self.ok_streak = 0


def is_rate_limit(status: int, text: str) -> bool:
    """Gmail says "slow down" as 429, or as 403 with rateLimitExceeded / userRateLimitExceeded / "Quota exceeded"."""
    if status == 429:
        return True
    low = text.lower()
    return status == 403 and ("ratelimitexceeded" in low or "quota exceeded" in low or "quotaexceeded" in low)


def retry_wait(resp, attempt: int) -> float:
    """How long to wait before retrying a rate-limited call: Retry-After if given, otherwise growing steps up to
    a minute (Gmail's per-user quota is counted per minute)."""
    try:
        after = float(resp.headers.get("Retry-After") or 0)
    except ValueError:
        after = 0
    return min(60.0, max(after, 5.0 * (attempt + 1)))


class Gmail:
    def __init__(self, session: requests.Session, base_url: str = API, workers: int = 8, per_second: float | None = None):
        # Gmail's per-user quota differs between Cloud projects (one measured at about 10 metadata reads/s sustained);
        # GMAIL_CLEANER_RATE overrides the default
        per_second = per_second or float(os.environ.get("GMAIL_CLEANER_RATE", DEFAULT_RATE))
        self.s = session
        self.base = base_url.rstrip("/")
        self.workers = workers
        self.gate = RateGate(per_second)

    # ---- plumbing ----
    def _call(self, method: str, path: str, *, params=None, json=None, retries: int = 10):
        for attempt in range(retries):
            self.gate.wait()
            try:
                r = self.s.request(method, self.base + path, params=params, json=json, timeout=60)
            except requests.RequestException as e:
                if attempt == retries - 1:
                    raise GmailError(0, f"network error: {e}") from e
                time.sleep(min(2**attempt, 30))
                continue
            if is_rate_limit(r.status_code, r.text):
                self.gate.slow_down()
                if attempt == retries - 1:
                    raise GmailError(r.status_code, explain(r.status_code, r.text)[:400])
                self.gate.pause(retry_wait(r, attempt))  # everyone waits; the retry goes through the gate
                continue
            if r.status_code in (500, 502, 503, 504):
                if attempt == retries - 1:
                    raise GmailError(r.status_code, r.text[:300])
                time.sleep(min(2**attempt, 30))
                continue
            if r.status_code == 404 and path.startswith("/history"):
                raise HistoryExpired()
            if r.status_code >= 400:
                try:
                    msg = r.json().get("error", {}).get("message", r.text)
                except ValueError:
                    msg = r.text
                raise GmailError(r.status_code, explain(r.status_code, msg)[:400])
            self.gate.success()
            return r.json() if r.content else {}
        raise GmailError(0, "unreachable")

    # ---- reading ----
    def profile(self) -> dict:
        return self._call("GET", "/profile")

    def list_ids(self, query: str = "", label: str | None = None, limit: int | None = None, include_spam_trash: bool = False) -> Iterator[str]:
        params = {"maxResults": 500, "q": query}
        if label:
            params["labelIds"] = label
        if include_spam_trash:  # needed to list the Trash (or Spam) itself
            params["includeSpamTrash"] = "true"
        n, token = 0, None
        while True:
            page = self._call("GET", "/messages", params={**params, **({"pageToken": token} if token else {})})
            for m in page.get("messages", []):
                yield m["id"]
                n += 1
                if limit and n >= limit:
                    return
            token = page.get("nextPageToken")
            if not token:
                return

    def label_info(self, label_id: str) -> dict:
        """Counts for one label (cheap: no message reads): messagesTotal, messagesUnread, threadsTotal."""
        d = self._call("GET", f"/labels/{label_id}")
        return {k: int(d.get(k, 0) or 0) for k in ("messagesTotal", "messagesUnread", "threadsTotal")}

    def get_metadata(self, mid: str) -> dict | None:
        try:
            return self._call("GET", f"/messages/{mid}", params={"format": "metadata", "metadataHeaders": METADATA_HEADERS})
        except GmailError as e:
            if e.status == 404:  # deleted meanwhile
                return None
            raise

    def get_many(self, ids: Iterable[str], on_each: Callable[[dict], None], progress: Callable[[int], None] | None = None):
        """Fetch metadata for many messages in parallel (within the quota)."""
        done = 0
        with ThreadPoolExecutor(self.workers) as pool:
            for msg in pool.map(self.get_metadata, ids):
                if msg:
                    on_each(msg)
                done += 1
                if progress and done % 50 == 0:
                    progress(done)
        if progress:
            progress(done)

    def history(self, start: str) -> tuple[list[dict], str]:
        """Changes since history id `start`: (records, newest history id)."""
        out, token, newest = [], None, start
        while True:
            params = {"startHistoryId": start, "maxResults": 500}
            if token:
                params["pageToken"] = token
            page = self._call("GET", "/history", params=params)
            out += page.get("history", [])
            newest = page.get("historyId", newest)
            token = page.get("nextPageToken")
            if not token:
                return out, newest

    def labels(self, fresh: bool = False) -> list[dict]:
        """Your labels, cached for a minute (the web app asks on every page; they rarely change)."""
        now = time.monotonic()
        cached = getattr(self, "_labels", None)
        if fresh or not cached or now - cached[0] > 60:
            self._labels = (now, self._call("GET", "/labels").get("labels", []))
        return self._labels[1]

    def _labels_changed(self) -> None:
        self._labels = None

    # ---- changing ----
    def batch_modify(self, ids: list[str], add: list[str] = (), remove: list[str] = ()) -> None:
        for i in range(0, len(ids), 1000):  # the API takes up to 1000 ids per call
            self._call(
                "POST",
                "/messages/batchModify",
                json={"ids": ids[i : i + 1000], "addLabelIds": list(add), "removeLabelIds": list(remove)},
            )
            _report(len(ids[i : i + 1000]))

    def trash(self, ids: list[str], untrash: bool = False) -> None:
        """Move to Trash (or back), up to 1,000 messages per request with batchModify: one call instead of one per
        message, and far less quota (found on a real account: 504 one-by-one trash calls took over 2 minutes).
        Falls back to the per-message endpoints if Gmail refuses the TRASH label in a batch."""
        try:
            if untrash:
                self.batch_modify(ids, remove=[TRASH])
            else:
                self.batch_modify(ids, add=[TRASH])
            return
        except GmailError as e:
            if e.status != 400:
                raise
        verb = "untrash" if untrash else "trash"
        with ThreadPoolExecutor(self.workers) as pool:
            for _ in pool.map(lambda i: self._call("POST", f"/messages/{i}/{verb}"), ids):
                _report(1)

    def ensure_label(self, name: str) -> str:
        for lab in self.labels():
            if lab["name"].lower() == name.lower():
                return lab["id"]
        lid = self._call("POST", "/labels", json={"name": name, "labelListVisibility": "labelShow"})["id"]
        self._labels_changed()
        return lid

    def rename_label(self, lid: str, name: str) -> dict:
        self._labels_changed()
        return self._call("PATCH", f"/labels/{lid}", json={"name": name})

    def delete_label(self, lid: str) -> None:
        """Removes the label from every message; the messages themselves stay."""
        self._labels_changed()
        self._call("DELETE", f"/labels/{lid}")

    def create_filter(self, sender: str | None = None, add: list[str] = (), remove: list[str] = (), query: str | None = None) -> dict:
        criteria = {"from": sender} if sender else {"query": query}
        return self._call(
            "POST",
            "/settings/filters",
            json={"criteria": criteria, "action": {"addLabelIds": list(add), "removeLabelIds": list(remove)}},
        )

    def filters(self) -> list[dict]:
        return self._call("GET", "/settings/filters").get("filter", [])

    def delete_filter(self, fid: str) -> None:
        self._call("DELETE", f"/settings/filters/{fid}")
