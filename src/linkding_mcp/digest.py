"""Pending digest: every pending proposal as ready-to-post text for the review
summary, so the owner can decide from Matrix by proposal number (issue #29)."""

from __future__ import annotations

import re

HINT = ("Reply: approve all · approve 41 42 · reject 43 reason · no tag gizmos · "
        "42 tags: a, b")
MAX_TITLE = 60


def _short(text: str, n: int = MAX_TITLE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"


def list_item(line: str) -> str:
    """``line`` as a Markdown list item, with a leading proposal number in bold.

    Hermes converts posts with Python-Markdown, which reads "#41 ..." as a
    heading even without a space and even inside a list item, so a line's text
    must never start with "#"."""
    return "- " + re.sub(r"^(#\d+)", r"**\1**", line)


def changes_text(changes: dict) -> str:
    """`+homelab (new) -misc · "Old" → "New" · +description`."""
    parts = []
    if "tags" in changes:
        t = changes["tags"]
        tags = [f"+{a} (new)" if a in t["new"] else f"+{a}" for a in t["added"]]
        tags += [f"-{r}" for r in t["removed"]]
        if tags:
            parts.append(" ".join(tags))
    if "title" in changes:
        c = changes["title"]
        parts.append(f'"{_short(c["before"])}" → "{_short(c["after"])}"')
    if "description" in changes:
        parts.append("+description" if not changes["description"]["before"].strip()
                     else "~description")
    return " · ".join(parts)


def render(pending: list[dict], new_tags: dict[str, int], limit: int) -> str:
    """``pending``: every pending proposal (store form). New-tag proposals first,
    newest first within each group, at most ``limit`` lines, then the hint."""
    if not pending:
        return "No pending proposals."
    total = len(pending)
    ordered = sorted(pending, key=lambda p: (not p["changes"].get("tags", {}).get("new"),
                                             -p["id"]))
    shown = ordered[:limit]
    noun = "proposal" if total == 1 else "proposals"
    head = f"{total} pending {noun}"
    if len(shown) < total:
        head += f", newest {len(shown)} shown"
    head += "."
    if new_tags:
        head += " New tags: " + ", ".join(f"{t} ({n})" for t, n in new_tags.items()) + "."
    # Rendered as Markdown in Matrix: head, list and hint are separate paragraphs.
    items = []
    for p in shown:
        title = p["bookmark"]["title"] or p["bookmark"]["url"]
        items.append(list_item(f"#{p['id']} {_short(title)}: {changes_text(p['changes'])}"))
    return "\n\n".join([head, "\n".join(items), HINT])
