"""Review queue: which bookmarks a review should look at, and why.

Pure functions over raw Linkding bookmark dicts; the server combines them with
the proposal store (pending, rejected and dismissed bookmarks are excluded).
See GLOSSARY.md ("Review queue") and tagging_rules.md ("Titles").
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

NEW, UNTAGGED, NO_DESCRIPTION, SUSPECT_TITLE = "new", "untagged", "no_description", "suspect_title"

# Tags that say where a bookmark came from rather than what it is about; a
# bookmark carrying only these counts as untagged.
PROVENANCE_TAGS = {"via-reddit"}

# Titles Linkding scrapes from bot walls, error pages and generic landing pages.
# Matched against the whole title, case-insensitively.
SUSPECT_TITLES = re.compile(r"""
    reddit(\ -\ (dive\ into\ anything|the\ heart\ of\ the\ internet
                 |please\ wait\ for\ verification))?
  | -?\ ?youtube
  | making\ sure\ you'?re\ not\ a\ bot!?
  | robot\ or\ human\??
  | are\ you\ a\ robot\??
  | just\ a\ moment\.*
  | attention\ required!?.*
  | access\ denied
  | (403\ )?forbidden
  | (404\ )?(page\ )?not\ found
  | \[?no\ title\]?
  | untitled
  | home(\ ?page)?
  | index
  | welcome
""", re.IGNORECASE | re.VERBOSE)


def effective_title(b: dict) -> str:
    return (b.get("title") or b.get("website_title") or "").strip()


def effective_description(b: dict) -> str:
    return (b.get("description") or b.get("website_description") or "").strip()


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_suspect_title(title: str, url: str) -> bool:
    """A bot-wall/generic title, or one that is just the site's domain.

    A title that is only the site's *name* ("Ladybird" for ladybird.org) is
    usually a project homepage titled correctly, so it is not suspect.
    """
    t = title.strip().lower()
    if not t or SUSPECT_TITLES.fullmatch(t):
        return True
    host = _host(url)
    return bool(host) and t == host


def is_untagged(b: dict) -> bool:
    return not (set(b.get("tag_names") or []) - PROVENANCE_TAGS)


def review_reasons(b: dict) -> list[str]:
    """Why this bookmark needs a review (empty list = it doesn't)."""
    reasons = []
    if is_untagged(b):
        reasons.append(UNTAGGED)
    if not effective_description(b):
        reasons.append(NO_DESCRIPTION)
    if is_suspect_title(effective_title(b), b.get("url", "")):
        reasons.append(SUSPECT_TITLE)
    return reasons


def queue_item(b: dict, reasons: list[str]) -> dict:
    return {
        "id": b["id"],
        "url": b.get("url", ""),
        "title": b.get("title") or "",
        "description": b.get("description") or "",
        "website_title": b.get("website_title") or None,
        "website_description": b.get("website_description") or None,
        "tags": b.get("tag_names") or [],
        "added": (b.get("date_added") or "")[:10],
        "reasons": reasons,
    }
