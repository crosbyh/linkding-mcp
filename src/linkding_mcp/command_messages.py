"""Applying a command message: the whole message, or none of it.

``plan`` checks everything a message asks for against the proposal store and
writes nothing; it raises ``Refused`` naming the line and why. ``apply`` then
carries out a plan. See GLOSSARY.md (Approval command) and docs/adr/0002.

What a message means, whatever order its lines come in:
- a revision (``42 tags: …``) changes the proposal and approves it; several
  revision lines for one proposal are one revision;
- ``approve all`` is every pending proposal created before the message was
  sent that the message doesn't reject;
- ``no tag x`` also takes x out of the proposals the message revises; it leaves
  the ones the message rejects to their rejection.

``apply`` writes in this order: revisions, rejections, tag bans, approvals. The
revisions come first because they are the only step that can refuse, and
``plan`` has already run each one dry (``Approvals.check_revise``) against the
same taxonomy, so a refusal there can only come from a proposal changing between
the two. If it does, ``apply`` stops before anything is rejected, banned or
approved, and says which revisions it had already written.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import commands
from .approvals import ERROR, Approvals, Result
from .linkding import LinkdingError
from .proposals import PENDING, ProposalError

# Result outcomes beyond those of approvals.Result.
TAG_BANNED = "tag_banned"            # {tag, revised: [ids], rejected: [ids]}
NOTHING_PENDING = "nothing_pending"  # approve all found nothing to approve
LEFT_PENDING = "left_pending"        # {ids}: created after the approve all
FAILED_PARTWAY = "failed_partway"    # {note}: apply() broke off unexpectedly


class Refused(Exception):
    """Why a command message can't be applied; nothing was written."""


@dataclass
class Plan:
    revisions: dict[int, dict] = field(default_factory=dict)  # id -> revise() fields
    rejects: dict[int, str | None] = field(default_factory=dict)  # id -> reason
    bans: list[str] = field(default_factory=list)
    approve: list[int] = field(default_factory=list)  # named or revised, as written
    approve_all: bool = False
    taxonomy: list[str] = field(default_factory=list)


def plan(lines: list[commands.Line], approvals: Approvals) -> Plan:
    """Check a parsed command message as a whole. Raises Refused; writes nothing."""
    store = approvals.store
    out = Plan()
    targets: dict[int, dict] = {}
    decided: dict[int, tuple[str, commands.Line]] = {}  # id -> (approved|rejected, line)
    revised: dict[int, dict[str, commands.Line]] = {}   # id -> field -> line
    bans: dict[str, commands.Line] = {}

    def refuse(line: commands.Line, reason: str) -> Refused:
        return Refused(str(line.refusal(reason)))

    def decide(line: commands.Line, pid: int, how: str) -> None:
        if pid not in targets:
            try:
                targets[pid] = store.target(pid)
            except ProposalError:
                raise refuse(line, f"no proposal #{pid}") from None
            if targets[pid]["status"] != PENDING:
                raise refuse(line, f"#{pid} is {targets[pid]['status']}, not pending")
        was, where = decided.setdefault(pid, (how, line))
        if was != how:
            raise refuse(line, f"#{pid} is {was} on line {where.no}; "
                               "it can't be both approved and rejected")

    for line in lines:
        c = line.command
        if isinstance(c, commands.ApproveAll):
            out.approve_all = True
        elif isinstance(c, commands.NoTag):
            bans.setdefault(c.tag, line)
        elif isinstance(c, commands.Reject):
            for pid in c.ids:
                decide(line, pid, "rejected")
                if out.rejects.setdefault(pid, c.reason) != c.reason:
                    raise refuse(line, f"#{pid} is rejected on line {decided[pid][1].no} "
                                       "with a different reason")
        else:
            for pid in c.ids if isinstance(c, commands.Approve) else (c.id,):
                decide(line, pid, "approved")
                if pid not in out.approve:
                    out.approve.append(pid)
            if isinstance(c, commands.Revise):
                given = revised.setdefault(c.id, {})
                if c.field in given:
                    raise refuse(line, f"#{c.id}'s {c.field} is already given on line "
                                       f"{given[c.field].no}")
                given[c.field] = line
                out.revisions.setdefault(c.id, {})[c.field] = (
                    list(c.value) if c.field == "tags" else c.value)

    out.bans = list(bans)
    if out.revisions or bans:
        try:
            out.taxonomy = list(approvals.client.taxonomy())
        except LinkdingError as e:
            raise Refused(f"couldn't check the message against Linkding ({e}); "
                          "send the message again") from e
    for tag, line in bans.items():
        try:
            approvals.check_reject_tag(tag, out.taxonomy)
        except ProposalError as e:
            raise refuse(line, str(e)) from None
    for pid, fields in out.revisions.items():
        first = min(revised[pid].values(), key=lambda line: line.no)
        if "tags" in fields:
            clash = sorted(set(fields["tags"]) & set(bans))
            if clash:
                raise refuse(revised[pid]["tags"],
                             f"line {bans[clash[0]].no} bans the tag {clash[0]}")
        elif set(targets[pid]["tags"] or []) & set(bans):
            fields["tags"] = [t for t in targets[pid]["tags"] if t not in bans]
        try:
            approvals.check_revise(pid, taxonomy=out.taxonomy, **fields)
        except ProposalError as e:
            raise refuse(first, str(e)) from None
    if bans:
        _, emptied = store.tag_ban_effect(bans)
        for pid in out.approve:
            if pid in emptied and pid not in out.revisions:
                raise refuse(decided[pid][1],
                             f"#{pid} would change nothing once "
                             f"{' and '.join(bans)} is banned, so it can't be approved")
    return out


def apply(planned: Plan, sent_at: datetime, approvals: Approvals) -> list[dict]:
    """Carry out a plan for a message sent at ``sent_at``. Returns a result per
    proposal ({id, outcome, title, note?, reason?, revised?}) and per tag ban,
    plus what ``approve all`` left alone."""
    store = approvals.store

    def item(r: Result, **extra) -> dict:
        out = {"id": r.id, "outcome": r.outcome,
               "title": store.get(r.id)["bookmark"]["title"], **extra}
        if r.note:
            out["note"] = r.note
        return out

    written: list[int] = []
    for pid, fields in planned.revisions.items():
        try:
            approvals.revise(pid, taxonomy=planned.taxonomy, **fields)
        except ProposalError as e:  # it changed since plan() checked it
            kept = "".join(f"#{w} was revised and is still pending; " for w in written)
            return [item(Result(pid, ERROR, note=f"{e}; {kept}nothing from this "
                                                 "message was approved or rejected"))]
        written.append(pid)
    results = []
    for pid, reason in planned.rejects.items():
        [r] = approvals.reject([pid], reason)
        results.append(item(r, **({"reason": reason} if reason else {})))
    for tag in planned.bans:
        results.append({"outcome": TAG_BANNED,
                        **approvals.reject_tag(tag, planned.taxonomy)})
    ids, newer = list(planned.approve), []
    if planned.approve_all:
        for p in store.list(PENDING, -1)[0]:  # SQLite LIMIT -1: no limit
            if p["id"] not in ids:
                (ids if _created_before(p, sent_at) else newer).append(p["id"])
    for r in approvals.approve(ids):
        fields = planned.revisions.get(r.id)
        results.append(item(r, **({"revised": sorted(fields)} if fields else {})))
    if planned.approve_all and len(ids) == len(planned.approve):
        results.append({"outcome": NOTHING_PENDING})
    if newer:
        results.append({"outcome": LEFT_PENDING, "ids": newer})
    return results


def _created_before(proposal: dict, sent_at: datetime) -> bool:
    """Proposal times are stored in whole seconds, rounded down, so one made in
    the same second as the message may be newer than it: it doesn't count."""
    created = datetime.strptime(proposal["created"], "%Y-%m-%dT%H:%M:%SZ")
    return created.replace(tzinfo=timezone.utc) + timedelta(seconds=1) <= sent_at
