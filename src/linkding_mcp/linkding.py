"""Minimal Linkding REST API client (stdlib only).

Targets Linkding v1.31+ (tested against 1.45): token auth via
``Authorization: Token <token>``, limit/offset pagination with
``{count, next, previous, results}`` envelopes, and the assets API for
HTML snapshots (Linkding's built-in web archival).

MATCH semantics used throughout: a bookmark is located by numeric id, by
exact URL (anything containing ``://``, resolved through the check
endpoint), or by case-insensitive substring of its title or URL;
ambiguous matches raise AmbiguousMatchError listing the candidates.

POSTing a URL that is already bookmarked UPDATES the existing bookmark
(Linkding upserts by URL) — add_bookmark reports this via
``updated_existing``.
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from importlib import resources
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

PAGE_SIZE = 100
TAXONOMY_MAX_AGE = 600  # seconds; a refresh pages through every bookmark
SEARCH_POOL = 50  # per active/archived side when resolving a substring match


def load_tagging_rules() -> str:
    """The bookmark review rules shipped with the package (tagging_rules.md)."""
    return resources.files("linkding_mcp").joinpath("tagging_rules.md").read_text("utf-8")


class LinkdingError(Exception):
    pass


class AuthError(LinkdingError):
    pass


class NotFoundError(LinkdingError):
    pass


class AmbiguousMatchError(LinkdingError):
    def __init__(self, match: str, candidates: list[tuple[int, str]]):
        self.candidates = candidates
        listing = "; ".join(f"[{bid}] {title}" for bid, title in candidates)
        super().__init__(
            f"{match!r} is ambiguous — {len(candidates)} matches: {listing}. Retry with an id."
        )


def _local_tz():
    tz = os.environ.get("TZ")
    return ZoneInfo(tz) if tz else datetime.now().astimezone().tzinfo


def fmt_date(raw: str | None) -> str | None:
    """ISO timestamp from the API -> 'YYYY-MM-DD' local, or None when unset."""
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(_local_tz())
    return dt.strftime("%Y-%m-%d")


def parse_tags(tags: str | list[str] | None) -> list[str] | None:
    """Comma-separated string (or list) -> tag_names list; '' clears to []."""
    if tags is None:
        return None
    if isinstance(tags, str):
        return [t.strip().lstrip("#") for t in tags.split(",") if t.strip()]
    return [str(t).strip().lstrip("#") for t in tags if str(t).strip()]


def _public_bookmark(b: dict) -> dict:
    return {
        "id": b["id"],
        "url": b.get("url", ""),
        # website_title/_description are scraped fallbacks (absent in newer versions)
        "title": b.get("title") or b.get("website_title") or b.get("url", ""),
        "description": b.get("description") or b.get("website_description") or None,
        "notes": b.get("notes") or None,
        "tags": b.get("tag_names") or [],
        "unread": bool(b.get("unread")),
        "shared": bool(b.get("shared")),
        "archived": bool(b.get("is_archived")),
        "archive_url": b.get("web_archive_snapshot_url") or None,
        "added": fmt_date(b.get("date_added")),
    }


class LinkdingClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._taxonomy: tuple[float, Counter] | None = None

    # -- transport --

    def _request(self, method: str, path: str, body: dict | None = None,
                 params: dict | None = None):
        url = f"{self.base_url}/api{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Authorization": f"Token {self.token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8", "replace")
                return json.loads(text) if text.strip() else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            if e.code == 401:
                raise AuthError(
                    "Linkding authentication failed (401) — the API token is wrong or "
                    "was revoked"
                ) from e
            if e.code == 403:
                raise AuthError(f"Linkding refused the request (403) for "
                                f"{method} {path}: {detail}") from e
            if e.code == 404:
                raise NotFoundError(f"not found: {method} {path}") from e
            raise LinkdingError(f"{method} {url} -> HTTP {e.code}: {detail}") from e
        except urllib.error.URLError as e:
            raise LinkdingError(f"can't reach {self.base_url} ({e.reason})") from e

    def _request_bytes(self, path: str) -> bytes:
        """GET returning the raw body (e.g. a snapshot download)."""
        req = urllib.request.Request(f"{self.base_url}/api{path}",
                                     headers={"Authorization": f"Token {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFoundError(f"not found: GET {path}") from e
            raise LinkdingError(f"GET {path} -> HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise LinkdingError(f"can't reach {self.base_url} ({e.reason})") from e

    def latest_snapshot(self, bookmark_id: int) -> bytes | None:
        """The newest complete HTML snapshot Linkding archived, or None."""
        assets = self._paged(f"/bookmarks/{bookmark_id}/assets/")
        done = [a for a in assets if a.get("status") == "complete"
                and a.get("asset_type") == "snapshot"]
        if not done:
            return None
        newest = max(done, key=lambda a: a.get("date_created") or "")
        return self._request_bytes(f"/bookmarks/{bookmark_id}/assets/{newest['id']}/download/")

    def _page(self, path: str, params: dict | None = None, limit: int = PAGE_SIZE,
              offset: int = 0) -> dict:
        """One page of a {count, results} envelope."""
        return self._request("GET", path, params={**(params or {}),
                                                  "limit": limit, "offset": offset}) or \
            {"count": 0, "results": []}

    def _paged(self, path: str, params: dict | None = None) -> list:
        items: list = []
        offset = 0
        while True:
            page = self._page(path, params, offset=offset)
            batch = page.get("results") or []
            items.extend(batch)
            offset += len(batch)
            if not batch or offset >= page.get("count", 0):
                break
        return items

    # -- bookmarks --

    def list_bookmarks(self, query: str | None = None, limit: int = 20,
                       archived: bool = False) -> dict:
        path = "/bookmarks/archived/" if archived else "/bookmarks/"
        params = {"q": query} if query else None
        page = self._page(path, params, limit=limit)
        bookmarks = [_public_bookmark(b) for b in page.get("results") or []]
        return {"total": page.get("count", len(bookmarks)),
                "shown": len(bookmarks), "bookmarks": bookmarks}

    def check_url(self, url: str) -> dict:
        res = self._request("GET", "/bookmarks/check/", params={"url": url}) or {}
        meta = res.get("metadata") or {}
        return {
            "bookmarked": res.get("bookmark") is not None,
            "bookmark": _public_bookmark(res["bookmark"]) if res.get("bookmark") else None,
            "page_title": meta.get("title"),
            "page_description": meta.get("description"),
        }

    def find_bookmark(self, match: str) -> dict:
        target = str(match).strip()
        if target.lstrip("#").isdigit():
            return self._request("GET", f"/bookmarks/{int(target.lstrip('#'))}/")
        if "://" in target:
            res = self._request("GET", "/bookmarks/check/", params={"url": target}) or {}
            if res.get("bookmark"):
                return res["bookmark"]
            raise NotFoundError(f"no bookmark for URL {target}")
        hits = (self._page("/bookmarks/", {"q": target}, limit=SEARCH_POOL)["results"]
                + self._page("/bookmarks/archived/", {"q": target},
                             limit=SEARCH_POOL)["results"])
        lowered = target.lower()
        narrowed = [b for b in hits
                    if lowered in (b.get("title") or "").lower()
                    or lowered in (b.get("url") or "").lower()]
        pool = narrowed or hits
        if not pool:
            raise NotFoundError(f"no bookmark matching {target!r}")
        if len(pool) > 1:
            raise AmbiguousMatchError(
                target, [(b["id"], b.get("title") or b.get("url", "")) for b in pool])
        return pool[0]

    def get_bookmark(self, match: str) -> dict:
        return _public_bookmark(self.find_bookmark(match))

    def add_bookmark(self, url: str, title: str | None = None,
                     description: str | None = None, notes: str | None = None,
                     tags: str | list[str] | None = None, unread: bool = False,
                     shared: bool = False) -> dict:
        existing = (self._request("GET", "/bookmarks/check/",
                                  params={"url": url}) or {}).get("bookmark")
        body: dict = {"url": url, "unread": unread, "shared": shared}
        if title:
            body["title"] = title
        if description:
            body["description"] = description
        if notes:
            body["notes"] = notes
        tag_names = parse_tags(tags)
        if tag_names is not None:
            body["tag_names"] = tag_names
        created = self._request("POST", "/bookmarks/", body)
        self.invalidate_taxonomy()
        out = _public_bookmark(created)
        out["updated_existing"] = existing is not None
        return out

    def edit_bookmark(self, match: str, url: str | None = None,
                      title: str | None = None, description: str | None = None,
                      notes: str | None = None, tags: str | list[str] | None = None,
                      unread: bool | None = None, shared: bool | None = None) -> dict:
        b = self.find_bookmark(match)
        changes: dict = {}
        if url:
            changes["url"] = url
        if title is not None:
            changes["title"] = title
        if description is not None:
            changes["description"] = description
        if notes is not None:
            changes["notes"] = notes
        tag_names = parse_tags(tags)
        if tag_names is not None:
            changes["tag_names"] = tag_names
        if unread is not None:
            changes["unread"] = unread
        if shared is not None:
            changes["shared"] = shared
        if not changes:
            return _public_bookmark(b)
        updated = self._request("PATCH", f"/bookmarks/{b['id']}/", changes)
        self.invalidate_taxonomy()
        return _public_bookmark(updated)

    def archive_bookmark(self, match: str) -> dict:
        b = self.find_bookmark(match)
        self._request("POST", f"/bookmarks/{b['id']}/archive/", {})
        return {"id": b["id"], "title": b.get("title") or b.get("url", ""),
                "archived": True}

    def unarchive_bookmark(self, match: str) -> dict:
        b = self.find_bookmark(match)
        self._request("POST", f"/bookmarks/{b['id']}/unarchive/", {})
        return {"id": b["id"], "title": b.get("title") or b.get("url", ""),
                "archived": False}

    def delete_bookmark(self, match: str) -> dict:
        b = self.find_bookmark(match)
        self._request("DELETE", f"/bookmarks/{b['id']}/")
        self.invalidate_taxonomy()
        return {"id": b["id"], "title": b.get("title") or b.get("url", ""),
                "deleted": True}

    # -- tags & snapshots --

    def list_tags(self) -> dict:
        tags = sorted((t["name"] for t in self._paged("/tags/")), key=str.lower)
        return {"count": len(tags), "tags": tags}

    def taxonomy(self, max_age: float = TAXONOMY_MAX_AGE) -> Counter:
        """Tags in use on at least one bookmark (active or archived) -> usage count.

        Built from bookmarks rather than /api/tags/, which also lists orphaned
        tags no bookmark uses. Cached for ``max_age`` seconds; writes made
        through this client invalidate the cache.
        """
        now = time.monotonic()
        if self._taxonomy and now - self._taxonomy[0] < max_age:
            return self._taxonomy[1]
        counts: Counter = Counter()
        for b in self.all_bookmarks() + self.all_bookmarks(archived=True):
            counts.update(b.get("tag_names") or [])
        self._taxonomy = (now, counts)
        return counts

    def all_bookmarks(self, archived: bool = False) -> list[dict]:
        """Every active (or archived) bookmark, as raw API dicts."""
        return self._paged("/bookmarks/archived/" if archived else "/bookmarks/")

    def invalidate_taxonomy(self) -> None:
        self._taxonomy = None

    def list_snapshots(self, match: str) -> dict:
        b = self.find_bookmark(match)
        assets = self._paged(f"/bookmarks/{b['id']}/assets/")
        return {
            "bookmark": {"id": b["id"], "title": b.get("title") or b.get("url", "")},
            "internet_archive_url": b.get("web_archive_snapshot_url") or None,
            "snapshots": [{
                "id": a["id"],
                "type": a.get("asset_type"),
                "status": a.get("status"),
                "file": a.get("display_name"),
                "content_type": a.get("content_type"),
                "created": fmt_date(a.get("date_created")),
            } for a in assets],
        }
