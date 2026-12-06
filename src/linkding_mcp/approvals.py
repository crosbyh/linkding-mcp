"""Approval actions: deciding proposals, callable without an MCP tool.

The claude.ai approver tools in ``server.py`` are thin callers of these, and a
later Matrix command handler (docs/adr/0002) calls them too. Approving writes
to Linkding, so only call these on the owner's verified say-so (docs/adr/0001).

``approve`` and ``reject`` return one ``Result`` per id saying what happened;
they never raise for a single bad id. ``revise`` and ``reject_tag`` raise
ProposalError, as the store does.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .linkding import LinkdingClient, LinkdingError, NotFoundError
from .proposals import (
    APPROVED, PENDING, REJECTED, STALE, ProposalError, ProposalStore, normalize_tags,
)

# Result outcomes beyond the proposal statuses approved / rejected / stale.
NOT_FOUND, NOT_PENDING, ERROR = "not_found", "not_pending", "error"


@dataclass(frozen=True)
class Result:
    """What one approval action did to one proposal.

    ``outcome``: approved | rejected | stale (the proposal moved to that status),
    not_found (no such proposal), not_pending (already decided; ``status`` says
    how), or error (Linkding failed; nothing was decided).
    """
    id: int
    outcome: str
    status: str | None = None     # the proposal's status afterwards; None if not found
    note: str | None = None       # why, for stale / not_found / not_pending / error
    bookmark: dict | None = None  # the updated bookmark, when approved


class Approvals:
    def __init__(self, client: LinkdingClient, store: ProposalStore):
        self.client = client
        self.store = store

    def approve(self, ids: list[int]) -> list[Result]:
        """Apply each proposal's stored target to its bookmark. A proposal whose
        bookmark changed (``date_modified``) or vanished since it was made is
        marked stale and not applied."""
        return [self._approve_one(pid) for pid in ids]

    def _approve_one(self, pid: int) -> Result:
        try:
            t = self.store.target(pid)
        except ProposalError as e:
            return Result(pid, NOT_FOUND, note=str(e))
        if t["status"] != PENDING:
            return Result(pid, NOT_PENDING, status=t["status"],
                          note="not pending; nothing done")
        try:
            current = self.client.find_bookmark(str(t["bookmark_id"]))
        except NotFoundError:
            return self._stale(pid, "bookmark no longer exists")
        except LinkdingError as e:
            return Result(pid, ERROR, status=PENDING, note=str(e))
        if current.get("date_modified") != t["base_modified"]:
            return self._stale(pid, "bookmark changed since the proposal was made",
                               "bookmark changed since the proposal was made; "
                               "review it again")
        try:
            updated = self.client.edit_bookmark(
                str(current["id"]), tags=t["tags"], title=t["title"],
                description=t["description"])
            self.store.decide(pid, APPROVED)
        except (LinkdingError, ProposalError) as e:
            return Result(pid, ERROR, status=self.store.get(pid)["status"], note=str(e))
        return Result(pid, APPROVED, status=APPROVED, bookmark=updated)

    def _stale(self, pid: int, decision_note: str, note: str | None = None) -> Result:
        self.store.decide(pid, STALE, decision_note)
        return Result(pid, STALE, status=STALE, note=note or decision_note)

    def reject(self, ids: list[int], reason: str | None = None) -> list[Result]:
        """Reject proposals; nothing is written to Linkding."""
        out = []
        for pid in ids:
            try:
                status = self.store.target(pid)["status"]
            except ProposalError as e:
                out.append(Result(pid, NOT_FOUND, note=str(e)))
                continue
            try:
                p = self.store.decide(pid, REJECTED, reason)
            except ProposalError as e:
                out.append(Result(pid, NOT_PENDING, status=status, note=str(e)))
                continue
            out.append(Result(pid, REJECTED, status=p["status"]))
        return out

    def revise(self, proposal_id: int, tags: list[str] | None = None,
               title: str | None = None, description: str | None = None,
               taxonomy: Iterable[str] | None = None) -> dict:
        """Change a pending proposal (see ProposalStore.revise); returns it.
        ``taxonomy`` defaults to Linkding's current one."""
        return self.store.revise(proposal_id, self._taxonomy(taxonomy), tags=tags,
                                 title=title, description=description)

    def check_revise(self, proposal_id: int, tags: list[str] | None = None,
                     title: str | None = None, description: str | None = None,
                     taxonomy: Iterable[str] | None = None) -> None:
        """Raise the ProposalError ``revise`` would; nothing is written."""
        self.store.check_revision(proposal_id, self._taxonomy(taxonomy), tags=tags,
                                  title=title, description=description)

    def _taxonomy(self, taxonomy: Iterable[str] | None) -> Iterable[str]:
        return self.client.taxonomy() if taxonomy is None else taxonomy

    def reject_tag(self, tag: str, taxonomy: Iterable[str] | None = None) -> dict:
        """Ban a new tag: strip it from every pending proposal, rejecting those
        left changing nothing. Returns {tag, revised: [ids], rejected: [ids]}.
        Raises ProposalError for a tag already in use (see ``check_reject_tag``)."""
        self.check_reject_tag(tag, taxonomy)
        return self.store.reject_tag(tag)

    def check_reject_tag(self, tag: str, taxonomy: Iterable[str] | None = None) -> None:
        """Raise ProposalError when ``tag`` can't be banned: only a new tag can
        be. Stripping a tag bookmarks already carry from proposals' full tag
        lists would make approving them remove it from those bookmarks."""
        tag = (normalize_tags([tag]) or [""])[0]
        if tag in {t.lower() for t in self._taxonomy(taxonomy)}:
            raise ProposalError(f"{tag} is an existing tag, not a new one; "
                                "edit the proposal instead")

