"""Link checks that keep the `dead` tag honest.

A check is ``ok``, ``fail`` or ``blocked``. Bot protection never counts against
a link: 401/403/429 are always ``blocked``, and a 503 or a 200 is ``blocked``
when the page is a bot wall (``page.looks_blocked``), so a real 503 outage
counts as a failure and a challenge served with 200 doesn't count as loading. A bookmark earns a `dead` proposal
after two failed checks at least ``DEAD_AFTER`` apart with no success between;
a `dead` bookmark that loads twice in a row earns a proposal to remove it.
See tagging_rules.md ("Tags with special meaning").
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlparse

from .page import USER_AGENT, looks_blocked, parse_html

OK, FAIL, BLOCKED = "ok", "fail", "blocked"
DEAD_TAG = "dead"
DEAD_AFTER = timedelta(days=7)
TIMEOUT = 10
WORKERS = 4
PER_HOST_DELAY = 1.0  # seconds between requests to the same host
REFUSED_STATUSES = {401, 403, 429}  # auth walls and rate limits: never proof of death
SNIFF_BYTES = 20000  # enough of the page for looks_blocked's markers


@dataclass
class Check:
    outcome: str
    status: int | None = None
    error: str | None = None


Checker = Callable[[str], Check]


def _open(url: str) -> tuple[int, bytes]:
    """GET, returning the status and the start of the body; HTTP errors are
    returned rather than raised, so their bodies can be inspected too."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read(SNIFF_BYTES)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(SNIFF_BYTES)
        except OSError:
            body = b""
        return e.code, body


def _bot_wall(status: int, body: bytes) -> bool:
    html = body.decode("utf-8", "replace")
    return looks_blocked(status, parse_html(html)["title"], html)


def http_check(url: str) -> Check:
    """One GET (HEAD carries no body, and a bot wall is only visible in one)."""
    try:
        status, body = _open(url)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return Check(FAIL, None, str(getattr(e, "reason", e)))
    if status in REFUSED_STATUSES:
        return Check(BLOCKED, status)
    if status < 400:
        return Check(BLOCKED if _bot_wall(status, body) else OK, status)
    if status == 503 and _bot_wall(status, body):
        return Check(BLOCKED, status)
    return Check(FAIL, status)


def check_all(urls: dict[int, str], checker: Checker = http_check,
              delay: float = PER_HOST_DELAY) -> dict[int, Check]:
    """Check {bookmark_id: url}: up to WORKERS hosts at once, one request at a
    time per host with ``delay`` between them."""
    by_host: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for bid, url in urls.items():
        by_host[(urlparse(url).hostname or "").lower()].append((bid, url))

    def run(items: list[tuple[int, str]]) -> list[tuple[int, Check]]:
        out = []
        for i, (bid, url) in enumerate(items):
            if i:
                time.sleep(delay)
            out.append((bid, checker(url)))
        return out

    results: dict[int, Check] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for batch in pool.map(run, by_host.values()):
            results.update(batch)
    return results


def verdict(history: list[dict], tagged_dead: bool) -> str | None:
    """'add' / 'remove' the dead tag, or None, from a bookmark's check history
    (oldest first, each {outcome, checked_at: datetime}). Blocked checks are
    ignored."""
    real = [h for h in history if h["outcome"] != BLOCKED]
    if not real:
        return None
    if tagged_dead:
        return "remove" if len(real) >= 2 and all(
            h["outcome"] == OK for h in real[-2:]) else None
    streak: list[dict] = []
    for h in reversed(real):
        if h["outcome"] != FAIL:
            break
        streak.append(h)
    if len(streak) >= 2 and streak[0]["checked_at"] - streak[-1]["checked_at"] >= DEAD_AFTER:
        return "add"
    return None


def describe(history: list[dict]) -> str:
    """Compact history for a proposal reason, e.g. '2026-11-28 fail (404); ...'."""
    parts = []
    for h in history[-4:]:
        detail = h.get("status") or h.get("error") or ""
        when = h["checked_at"].strftime("%Y-%m-%d") if isinstance(
            h["checked_at"], datetime) else str(h["checked_at"])[:10]
        parts.append(f"{when} {h['outcome']}" + (f" ({detail})" if detail else ""))
    return "; ".join(parts)
