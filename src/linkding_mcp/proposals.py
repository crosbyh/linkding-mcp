"""Proposal store: pending changes to bookmarks awaiting the owner's approval.

A proposal is one bookmark's proposed end state (its full tag list, and a title
and/or description where they need fixing) with a reason. It records the
bookmark's ``date_modified`` when proposed so approval can detect that the
bookmark changed in the meantime. See GLOSSARY.md and docs/adr/0001.

Stored in SQLite (stdlib); one connection per operation keeps it safe under
FastMCP's worker threads. At most one *pending* proposal per bookmark,
enforced by a partial unique index.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

PENDING, APPROVED, REJECTED, STALE = "pending", "approved", "rejected", "stale"

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id              INTEGER PRIMARY KEY,
    bookmark_id     INTEGER NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'pending',
    created_at      TEXT    NOT NULL,
    base_modified   TEXT,               -- bookmark date_modified when proposed
    url             TEXT    NOT NULL,
    before_json     TEXT    NOT NULL,   -- {tags, title, description} when proposed
    tags_json       TEXT,               -- target tag list, NULL = unchanged
    title           TEXT,               -- NULL = unchanged
    description     TEXT,               -- NULL = unchanged
    new_tags_json   TEXT    NOT NULL,   -- target tags not in the taxonomy
    reason          TEXT    NOT NULL,
    decided_at      TEXT,
    decision_note   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_per_bookmark
    ON proposals (bookmark_id) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS review_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- bookmarks a review looked at and left alone; excluded from the review queue
-- until the bookmark changes (date_modified differs)
CREATE TABLE IF NOT EXISTS dismissals (
    bookmark_id   INTEGER PRIMARY KEY,
    date_modified TEXT,
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
"""


class ProposalError(Exception):
    pass


def default_db_path() -> Path:
    """$PROPOSALS_DB, else <DATA_DIR or FASTMCP_HOME>/proposals.db, else a user dir."""
    if os.environ.get("PROPOSALS_DB"):
        return Path(os.environ["PROPOSALS_DB"])
    base = os.environ.get("DATA_DIR") or os.environ.get("FASTMCP_HOME")
    root = Path(base) if base else Path.home() / ".local/share/linkding-mcp"
    return root / "proposals.db"


def normalize_tags(tags: list[str]) -> list[str]:
    """Lowercase, strip '#' and whitespace, drop empties, dedupe keeping order."""
    out: list[str] = []
    for t in tags:
        t = str(t).strip().lstrip("#").strip().lower()
        if t and t not in out:
            out.append(t)
    return out


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ProposalStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_db_path()
        self._ready = False

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits on success, rolls back on error, always closes."""
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._ready:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            self._ready = True
        return conn

    def propose(self, bookmark: dict, taxonomy: Iterable[str], reason: str,
                tags: list[str] | None = None, title: str | None = None,
                description: str | None = None) -> dict:
        """Store a proposal for ``bookmark`` (raw Linkding API dict).

        ``tags`` is the full target list (None leaves tags alone). Raises
        ProposalError when nothing would change, the reason is missing, or the
        bookmark already has a pending proposal.
        """
        reason = (reason or "").strip()
        if not reason:
            raise ProposalError("a reason is required — say why each change is right")

        before = {"tags": list(bookmark.get("tag_names") or []),
                  "title": bookmark.get("title") or "",
                  "description": bookmark.get("description") or ""}
        target = normalize_tags(tags) if tags is not None else None
        if target is not None and set(target) == {t.lower() for t in before["tags"]}:
            target = None
        if title is not None:
            title = title.strip()
            if not title:
                raise ProposalError("title can't be blank; omit it to leave the title alone")
            if title == before["title"]:
                title = None
        if description is not None:
            description = description.strip()
            if not description:
                raise ProposalError("description can't be blank; omit it to leave it alone")
            if description == before["description"]:
                description = None
        if target is None and title is None and description is None:
            raise ProposalError(
                f"proposal for [{bookmark['id']}] changes nothing — skip this bookmark")

        known = {t.lower() for t in taxonomy}
        new_tags = [t for t in (target or []) if t not in known]

        with self._db() as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO proposals (bookmark_id, created_at, base_modified, url, "
                    "before_json, tags_json, title, description, new_tags_json, reason) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bookmark["id"], _now(), bookmark.get("date_modified"),
                     bookmark.get("url", ""), json.dumps(before),
                     json.dumps(target) if target is not None else None,
                     title, description, json.dumps(new_tags), reason))
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT id FROM proposals WHERE bookmark_id=? AND status='pending'",
                    (bookmark["id"],)).fetchone()
                raise ProposalError(
                    f"bookmark [{bookmark['id']}] already has pending proposal "
                    f"#{existing['id']} — skip it") from None
            row = conn.execute("SELECT * FROM proposals WHERE id=?",
                               (cur.lastrowid,)).fetchone()
        return self._public(row)

    def get(self, proposal_id: int) -> dict:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id=?",
                               (proposal_id,)).fetchone()
        if row is None:
            raise ProposalError(f"no proposal #{proposal_id}")
        return self._public(row)

    def pending_bookmark_ids(self) -> set[int]:
        with self._db() as conn:
            ids = {r[0] for r in conn.execute(
                "SELECT bookmark_id FROM proposals WHERE status='pending'")}
        return ids

    # -- review queue support --

    def get_state(self, key: str) -> str | None:
        with self._db() as conn:
            row = conn.execute("SELECT value FROM review_state WHERE key=?",
                               (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self._db() as conn:
            conn.execute("INSERT INTO review_state (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))

    def dismiss(self, bookmark: dict, reason: str) -> dict:
        """Record that a review left this bookmark alone, as of its current state."""
        reason = (reason or "").strip()
        if not reason:
            raise ProposalError("a reason is required — say why nothing needs changing")
        with self._db() as conn:
            conn.execute(
                "INSERT INTO dismissals (bookmark_id, date_modified, reason, created_at) "
                "VALUES (?,?,?,?) ON CONFLICT(bookmark_id) DO UPDATE SET "
                "date_modified=excluded.date_modified, reason=excluded.reason, "
                "created_at=excluded.created_at",
                (bookmark["id"], bookmark.get("date_modified"), reason, _now()))
        return {"id": bookmark["id"], "dismissed": True, "reason": reason}

    def excluded_ids(self, modified: dict[int, str | None]) -> set[int]:
        """Of the given {bookmark_id: date_modified}, the ids the review queue
        should skip: a pending proposal, or a dismissal / latest rejected
        proposal made when the bookmark looked exactly as it does now."""
        with self._db() as conn:
            pending = {r[0] for r in conn.execute(
                "SELECT bookmark_id FROM proposals WHERE status='pending'")}
            dismissed = {r[0]: r[1] for r in conn.execute(
                "SELECT bookmark_id, date_modified FROM dismissals")}
            rejected = {r[0]: r[1] for r in conn.execute(
                "SELECT bookmark_id, base_modified FROM proposals p WHERE status='rejected' "
                "AND id = (SELECT MAX(id) FROM proposals q "
                "          WHERE q.bookmark_id = p.bookmark_id AND q.status='rejected')")}
        out = set()
        for bid, mod in modified.items():
            if (bid in pending
                    or (bid in dismissed and dismissed[bid] == mod)
                    or (bid in rejected and rejected[bid] == mod)):
                out.add(bid)
        return out

    @staticmethod
    def _public(row: sqlite3.Row) -> dict:
        before = json.loads(row["before_json"])
        new_tags = json.loads(row["new_tags_json"])
        changes: dict = {}
        if row["tags_json"] is not None:
            after = json.loads(row["tags_json"])
            before_l = [t.lower() for t in before["tags"]]
            changes["tags"] = {
                "before": before["tags"], "after": after,
                "added": [t for t in after if t not in before_l],
                "removed": [t for t in before["tags"] if t.lower() not in after],
                "new": new_tags,
            }
        if row["title"] is not None:
            changes["title"] = {"before": before["title"], "after": row["title"]}
        if row["description"] is not None:
            changes["description"] = {"before": before["description"],
                                      "after": row["description"]}
        return {
            "id": row["id"],
            "bookmark": {"id": row["bookmark_id"], "url": row["url"],
                         "title": before["title"]},
            "status": row["status"],
            "changes": changes,
            "reason": row["reason"],
            "created": row["created_at"],
            "base_modified": row["base_modified"],
        }
