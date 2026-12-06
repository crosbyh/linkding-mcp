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

# What happened to an approval-room message (processed_messages.outcome).
APPLIED, REFUSED, CHAT = "applied", "refused", "chat"
MESSAGE_OUTCOMES = (APPLIED, REFUSED, CHAT)
MAX_MESSAGE_ERROR = 300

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
-- link checks for the dead tag (linkcheck.py)
CREATE TABLE IF NOT EXISTS link_checks (
    id          INTEGER PRIMARY KEY,
    bookmark_id INTEGER NOT NULL,
    checked_at  TEXT    NOT NULL,
    outcome     TEXT    NOT NULL,   -- ok | fail | blocked
    status      INTEGER,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS link_checks_by_bookmark ON link_checks (bookmark_id, checked_at);
-- new tags the owner turned down; they can't be proposed again
CREATE TABLE IF NOT EXISTS rejected_tags (
    tag        TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
-- bookmarks a review looked at and left alone; excluded from the review queue
-- until the bookmark changes (date_modified differs)
CREATE TABLE IF NOT EXISTS dismissals (
    bookmark_id   INTEGER PRIMARY KEY,
    date_modified TEXT,
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
-- approval-room messages already handled, so each is acted on at most once
-- and a refusal is reported once (docs/adr/0002)
CREATE TABLE IF NOT EXISTS processed_messages (
    event_id     TEXT PRIMARY KEY,   -- Matrix event ID
    processed_at TEXT NOT NULL,
    outcome      TEXT NOT NULL,      -- applied | refused | chat
    error        TEXT                -- why, for refused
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
        target, title, description, new_tags = self._resolve(
            bookmark["id"], before, taxonomy, tags, title, description)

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

    def _resolve(self, bookmark_id: int, before: dict, taxonomy: Iterable[str],
                 tags: list[str] | None, title: str | None, description: str | None):
        """Normalise proposed values against ``before``; drop no-op fields.

        Returns (target_tags, title, description, new_tags), None meaning
        unchanged. Raises ProposalError for blank text, rejected tags, or a
        proposal that changes nothing.
        """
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
                f"proposal for [{bookmark_id}] changes nothing — skip this bookmark")
        known = {t.lower() for t in taxonomy}
        new_tags = [t for t in (target or []) if t not in known]
        refused = sorted(set(new_tags) & self.rejected_tags())
        if refused:
            raise ProposalError(
                f"the owner rejected these tags before: {', '.join(refused)} — "
                "use existing tags instead")
        return target, title, description, new_tags

    def get(self, proposal_id: int) -> dict:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM proposals WHERE id=?",
                               (proposal_id,)).fetchone()
        if row is None:
            raise ProposalError(f"no proposal #{proposal_id}")
        return self._public(row)

    def target(self, proposal_id: int) -> dict:
        """What approving would write: the proposal's status, bookmark id and
        ``base_modified``, and its stored target ``tags`` (full list), ``title``
        and ``description``, each None when that field is unchanged."""
        with self._db() as conn:
            row = self._row(conn, proposal_id)
        return {"id": row["id"], "status": row["status"],
                "bookmark_id": row["bookmark_id"], "base_modified": row["base_modified"],
                "tags": json.loads(row["tags_json"]) if row["tags_json"] is not None else None,
                "title": row["title"], "description": row["description"]}

    def _row(self, conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise ProposalError(f"no proposal #{proposal_id}")
        return row

    def list(self, status: str = PENDING, limit: int = 50) -> tuple[list[dict], int]:
        """Proposals with ``status``, oldest first, and the total count."""
        with self._db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM proposals WHERE status=?",
                                 (status,)).fetchone()[0]
            rows = conn.execute("SELECT * FROM proposals WHERE status=? ORDER BY id "
                                "LIMIT ?", (status, limit)).fetchall()
        return [self._public(r) for r in rows], total

    def pending_new_tags(self) -> dict[str, int]:
        """New tags across all pending proposals -> how many proposals use each."""
        counts: dict[str, int] = {}
        with self._db() as conn:
            for (raw,) in conn.execute(
                    "SELECT new_tags_json FROM proposals WHERE status='pending'"):
                for t in json.loads(raw):
                    counts[t] = counts.get(t, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))

    def revise(self, proposal_id: int, taxonomy: Iterable[str],
               tags: list[str] | None = None, title: str | None = None,
               description: str | None = None) -> dict:
        """Change a pending proposal. Given fields replace the proposed values;
        "" for title/description drops that change; omitted fields keep theirs."""
        target, title, description, new_tags = self._revision(
            proposal_id, taxonomy, tags, title, description)
        with self._db() as conn:
            conn.execute("UPDATE proposals SET tags_json=?, title=?, description=?, "
                         "new_tags_json=? WHERE id=?",
                         (json.dumps(target) if target is not None else None,
                          title, description, json.dumps(new_tags), proposal_id))
            return self._public(self._row(conn, proposal_id))

    def check_revision(self, proposal_id: int, taxonomy: Iterable[str],
                       tags: list[str] | None = None, title: str | None = None,
                       description: str | None = None) -> None:
        """Raise the ProposalError ``revise`` would, without writing anything."""
        self._revision(proposal_id, taxonomy, tags, title, description)

    def _revision(self, proposal_id: int, taxonomy: Iterable[str],
                  tags: list[str] | None, title: str | None,
                  description: str | None):
        """What ``revise`` would store: (target_tags, title, description, new_tags)."""
        with self._db() as conn:
            row = self._row(conn, proposal_id)
        if row["status"] != PENDING:
            raise ProposalError(f"proposal #{proposal_id} is {row['status']}, not pending")
        before = json.loads(row["before_json"])
        cur_tags = json.loads(row["tags_json"]) if row["tags_json"] is not None else None
        tags = cur_tags if tags is None else tags
        title = row["title"] if title is None else (title or before["title"])
        description = (row["description"] if description is None
                       else (description or before["description"]))
        return self._resolve(
            row["bookmark_id"], before, taxonomy, tags,
            None if title == before["title"] else title,
            None if description == before["description"] else description)

    def decide(self, proposal_id: int, status: str, note: str | None = None) -> dict:
        """Move a pending proposal to approved / rejected / stale."""
        if status not in (APPROVED, REJECTED, STALE):
            raise ValueError(status)
        with self._db() as conn:
            row = self._row(conn, proposal_id)
            if row["status"] != PENDING:
                raise ProposalError(
                    f"proposal #{proposal_id} is {row['status']}, not pending")
            conn.execute("UPDATE proposals SET status=?, decided_at=?, decision_note=? "
                         "WHERE id=?", (status, _now(), note, proposal_id))
            return self._public(self._row(conn, proposal_id))

    def rejected_tags(self) -> set[str]:
        with self._db() as conn:
            return {r[0] for r in conn.execute("SELECT tag FROM rejected_tags")}

    def reject_tag(self, tag: str) -> dict:
        """Refuse a new tag: remember it, and strip it from every pending proposal.
        Proposals left changing nothing are rejected."""
        tag = (normalize_tags([tag]) or [""])[0]
        if not tag:
            raise ProposalError("which tag?")
        with self._db() as conn:
            conn.execute("INSERT OR IGNORE INTO rejected_tags (tag, created_at) "
                         "VALUES (?, ?)", (tag, _now()))
            rows = conn.execute("SELECT * FROM proposals WHERE status='pending'").fetchall()
        revised, rejected = [], []
        for row in rows:
            left = self._without_tags(row, {tag})
            if left is None:
                continue
            if left is False:
                self.decide(row["id"], REJECTED, f"only change was rejected tag {tag!r}")
                rejected.append(row["id"])
                continue
            with self._db() as conn:
                conn.execute("UPDATE proposals SET tags_json=?, new_tags_json=? WHERE id=?",
                             (*left, row["id"]))
            revised.append(row["id"])
        return {"tag": tag, "revised": revised, "rejected": rejected}

    def tag_ban_effect(self, tags: Iterable[str]) -> tuple[set[int], set[int]]:
        """What ``reject_tag`` for all of ``tags`` would do to the pending
        proposals, without writing anything: (ids revised, ids rejected)."""
        tags = set(normalize_tags(list(tags)))
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM proposals WHERE status='pending'").fetchall()
        effect = {row["id"]: self._without_tags(row, tags) for row in rows}
        return ({pid for pid, left in effect.items() if left},
                {pid for pid, left in effect.items() if left is False})

    @staticmethod
    def _without_tags(row: sqlite3.Row, tags: set[str]) -> tuple | bool | None:
        """A pending proposal with ``tags`` stripped from its target: None when it
        has none of them, False when it would change nothing, else its new
        (tags_json, new_tags_json)."""
        target = json.loads(row["tags_json"]) if row["tags_json"] is not None else []
        if not tags & set(target):
            return None
        remaining = [t for t in target if t not in tags]
        before = json.loads(row["before_json"])
        no_tag_change = set(remaining) == {t.lower() for t in before["tags"]}
        if no_tag_change and row["title"] is None and row["description"] is None:
            return False
        new_tags = [t for t in json.loads(row["new_tags_json"]) if t not in tags]
        return (None if no_tag_change else json.dumps(remaining), json.dumps(new_tags))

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

    # -- link checks --

    def record_check(self, bookmark_id: int, outcome: str, checked_at: datetime,
                     status: int | None = None, error: str | None = None) -> None:
        with self._db() as conn:
            conn.execute("INSERT INTO link_checks (bookmark_id, checked_at, outcome, status, "
                         "error) VALUES (?,?,?,?,?)",
                         (bookmark_id, checked_at.astimezone(timezone.utc).isoformat(),
                          outcome, status, error))

    def last_checked(self) -> dict[int, str]:
        """{bookmark_id: ISO time of its latest check}."""
        with self._db() as conn:
            return {r[0]: r[1] for r in conn.execute(
                "SELECT bookmark_id, MAX(checked_at) FROM link_checks GROUP BY bookmark_id")}

    def check_history(self, bookmark_id: int, limit: int = 20) -> list[dict]:
        """A bookmark's latest checks, oldest first, with datetime checked_at."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT checked_at, outcome, status, error FROM link_checks "
                "WHERE bookmark_id=? ORDER BY checked_at DESC LIMIT ?",
                (bookmark_id, limit)).fetchall()
        return [{"checked_at": datetime.fromisoformat(r["checked_at"]),
                 "outcome": r["outcome"], "status": r["status"], "error": r["error"]}
                for r in reversed(rows)]

    # -- approval-room messages --

    def processed_messages(self, event_ids: Iterable[str]) -> set[str]:
        """Of the given Matrix event IDs, the ones already recorded."""
        wanted = list(set(event_ids))
        with self._db() as conn:
            return {r[0] for r in conn.execute(
                "SELECT event_id FROM processed_messages WHERE event_id IN "
                f"({','.join('?' * len(wanted))})", wanted)}

    def record_message(self, event_id: str, outcome: str,
                       error: str | None = None) -> bool:
        """Record an approval-room message as handled (applied | refused | chat).
        False when it was already recorded, and then nothing changes: the caller
        must not act on it."""
        if outcome not in MESSAGE_OUTCOMES:
            raise ValueError(outcome)
        with self._db() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO processed_messages (event_id, processed_at, "
                "outcome, error) VALUES (?,?,?,?)",
                (event_id, _now(), outcome, error[:MAX_MESSAGE_ERROR] if error else None))
            return cur.rowcount == 1

    def message_record(self, event_id: str) -> dict | None:
        """{event_id, processed_at, outcome, error} for a recorded message."""
        with self._db() as conn:
            row = conn.execute("SELECT * FROM processed_messages WHERE event_id=?",
                               (event_id,)).fetchone()
        return dict(row) if row else None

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
