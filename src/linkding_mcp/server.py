"""FastMCP server exposing Linkding bookmarks over streamable HTTP.

Configuration is environment-driven; any secret can alternatively be supplied
via a companion <NAME>_FILE variable pointing at a file (Docker secrets).

Linkding:
  LINKDING_URL                base URL, e.g. https://links.example.com  (required)
  LINKDING_API_TOKEN[_FILE]   API token from Settings > Integrations     (required)

Connector auth (omit all to run unauthenticated — local testing only):
  GITHUB_CLIENT_ID[_FILE]      GitHub OAuth App client ID
  GITHUB_CLIENT_SECRET[_FILE]  GitHub OAuth App client secret
  MCP_BASE_URL                 public URL of this server
  ALLOWED_GITHUB_USERS         comma-separated GitHub logins allowed in
  CONSENT_MODE                 external (default) | true | remember | false
  ALLOWED_CLIENT_REDIRECT_URIS comma-separated redirect-URI patterns
                               (default: claude.ai callback + localhost)

Review agent (proposer role, see docs/adr/0001):
  PROPOSER_TOKEN[_FILE]        static bearer token for the review agent; it may
                               read and propose, never write to Linkding

Approvals from Matrix (docs/adr/0002; all four, or the tool reports
"Matrix approvals not configured"):
  MATRIX_HOMESERVER            homeserver base URL, e.g. https://matrix.example.com
  MATRIX_ACCESS_TOKEN[_FILE]   access token of the server's own read-only account
  MATRIX_APPROVAL_ROOM[_FILE]  room ID of the approval room (!abc:example.com)
  MATRIX_OWNER                 the owner's Matrix ID; only their messages count

HTTP:
  HOST (0.0.0.0)  PORT (8000)  MCP_PATH (/mcp)

Storage:
  PROPOSALS_DB    proposal database path
                  (default: $DATA_DIR or $FASTMCP_HOME + /proposals.db)
"""

from __future__ import annotations

import difflib
import functools
import hmac
from datetime import datetime, timezone
import logging
import os
import sys
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier

from .approvals import ERROR, NOT_PENDING, Approvals
from .linkding import LinkdingClient, LinkdingError, load_tagging_rules, parse_tags
from . import command_messages, commands, digest, linkcheck, matrix, page, review
from .proposals import (
    APPLIED, APPROVED, CHAT, PENDING, REFUSED, REJECTED, STALE, ProposalError,
    ProposalStore,
)

NEW_SINCE = "new_since"  # review_state key: date_added high-water mark

logger = logging.getLogger("linkding-mcp")

INSTRUCTIONS = """\
Manage the user's bookmarks in Linkding, including its web archival snapshots.

Conventions:
- `match` locates a bookmark by numeric id, exact URL, or case-insensitive
  substring of its title/URL. Ambiguous matches return the candidates — retry
  with an id.
- `query` uses Linkding search syntax: plain words match title/description/
  notes/URL, `#tag` filters by tag, `!unread` / `!untagged` / `!shared` are
  special filters (e.g. "docker #homelab !unread").
- Adding a URL that is already bookmarked UPDATES the existing bookmark
  (Linkding upserts by URL); the result flags this with `updated_existing`.
- Omitting title/description on add lets Linkding scrape them from the page.
- `tags` is a comma-separated list; on edit it REPLACES all tags ("" clears).
  Use existing tags (get_review_guide lists them). add/edit refuse a tag nobody
  uses yet unless allow_new_tags=true; only pass that after the owner OKs the
  new tag.
- Archiving hides a bookmark from the active list but keeps it (reversible);
  deleting is irreversible — confirm with the user before calling
  delete_bookmark with confirm=true, unless they explicitly asked to delete.
- Snapshots are Linkding's archival copies of a page: local HTML snapshots
  (assets) plus an Internet Archive link when available.

Reviewing bookmarks (tags, titles, descriptions) goes through proposals:
- Reviewer: get_review_guide first, then next_review_batch; for each item
  propose_changes or dismiss_from_queue. Proposals never touch Linkding.
  pending_digest lists every pending proposal for the summary.
  After each message the owner sends in the approval room (Matrix), call
  apply_approval_commands and post its `post` text there. It takes no
  arguments: the server reads the owner's messages itself. There the owner
  decides with approval commands, one per line: approve 41 42 · approve all ·
  reject 43 reason · no tag gizmos · 42 tags: a, b · 42 title: text ·
  42 description: text. Anything else they write is chat.
- Owner, in chat: list_proposals shows them (new tags summarised first);
  approve_proposals / revise_proposal / reject_proposals / reject_tag decide
  them. Approve only what the owner has explicitly approved.
"""


def env_or_file(name: str) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    path = os.environ.get(f"{name}_FILE")
    if path:
        return Path(path).read_text().strip()
    return None


def _fail(msg: str):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def build_client() -> LinkdingClient:
    url = os.environ.get("LINKDING_URL") or _fail(
        "LINKDING_URL is required (e.g. https://links.example.com)")
    token = env_or_file("LINKDING_API_TOKEN") or _fail(
        "LINKDING_API_TOKEN (or LINKDING_API_TOKEN_FILE) is required — find it in "
        "Linkding under Settings > Integrations > REST API"
    )
    return LinkdingClient(url, token)


MATRIX_SETTINGS = ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_APPROVAL_ROOM",
                   "MATRIX_OWNER")


def missing_matrix_settings() -> list[str]:
    return [name for name in MATRIX_SETTINGS if not _matrix_setting(name)]


def _matrix_setting(name: str) -> str:
    # The token is a secret; the room ID isn't, but it only exists once the room
    # is created, so deployments provision it as a file too.
    if name in ("MATRIX_ACCESS_TOKEN", "MATRIX_APPROVAL_ROOM"):
        return (env_or_file(name) or "").strip()
    return os.environ.get(name, "").strip()


def build_approval_room() -> matrix.ApprovalRoom | None:
    """The approval-room reader from env, or None unless all four settings are set."""
    missing = missing_matrix_settings()
    if missing:
        if len(missing) < len(MATRIX_SETTINGS):
            logger.warning("Matrix approvals are off: %s not set", ", ".join(missing))
        return None
    return matrix.ApprovalRoom(*(_matrix_setting(name) for name in MATRIX_SETTINGS))


# Tools a proposer may call carry this tag; every other tool is approver-only,
# so a new tool is safe by default. See docs/adr/0001.
PROPOSER = "proposer"
PROPOSER_CLIENT_ID = "linkding-proposer"
MIN_PROPOSER_TOKEN_LEN = 32


class ProposerTokenVerifier(TokenVerifier):
    """Accepts exactly one static bearer token and marks it as the proposer."""

    def __init__(self, token: str, **kwargs):
        super().__init__(**kwargs)
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self._token):
            # Carry whatever scopes the server requires: under MultiAuth that's
            # GitHub's (["user"]), and a token without them gets 403.
            return AccessToken(token=token, client_id=PROPOSER_CLIENT_ID,
                               scopes=list(self.required_scopes or []),
                               claims={"role": PROPOSER})
        return None


def is_proposer(token) -> bool:
    return (token is not None
            and getattr(token, "client_id", None) == PROPOSER_CLIENT_ID
            and (getattr(token, "claims", None) or {}).get("role") == PROPOSER)


def _access_check(allowed_logins: set[str]):
    """AuthCheck: the proposer may use proposer-tagged tools; an allowlisted
    GitHub login (the approver) may use everything; nobody else gets anything."""
    def check(ctx) -> bool:
        token = ctx.token
        if token is None:
            return False
        if is_proposer(token):
            return PROPOSER in ctx.component.tags
        login = ((getattr(token, "claims", None) or {}).get("login") or "").lower()
        if login in allowed_logins:
            return True
        logger.warning("denied authenticated GitHub user %r (not in allowlist)", login)
        return False
    return check


def _github_provider():
    """(GitHubProvider, allowed logins) from env, or (None, set()) when unset."""
    client_id = env_or_file("GITHUB_CLIENT_ID")
    client_secret = env_or_file("GITHUB_CLIENT_SECRET")
    if not client_id and not client_secret:
        return None, set()
    if not (client_id and client_secret):
        _fail("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must both be set (or neither)")
    base_url = os.environ.get("MCP_BASE_URL") or _fail(
        "MCP_BASE_URL is required when auth is enabled (the public https:// URL of this server)"
    )
    allowed = {u.strip().lower() for u in os.environ.get("ALLOWED_GITHUB_USERS", "").split(",")
               if u.strip()}
    if not allowed:
        _fail("ALLOWED_GITHUB_USERS is required when auth is enabled — otherwise ANY "
              "GitHub account could access your bookmarks")

    consent_raw = os.environ.get("CONSENT_MODE", "external").lower()
    if consent_raw not in ("true", "false", "remember", "external"):
        _fail("CONSENT_MODE must be one of: external, true, remember, false")
    consent = {"true": True, "false": False}.get(consent_raw, consent_raw)

    redirect_uris = [u.strip() for u in os.environ.get(
        "ALLOWED_CLIENT_REDIRECT_URIS",
        "https://claude.ai/api/mcp/auth_callback,http://localhost:*,http://127.0.0.1:*",
    ).split(",") if u.strip()]

    from fastmcp.server.auth.providers.github import GitHubProvider

    provider = GitHubProvider(client_id=client_id, client_secret=client_secret,
                              base_url=base_url,
                              require_authorization_consent=consent,
                              allowed_client_redirect_uris=redirect_uris)
    return provider, allowed


def build_auth():
    """Return (auth_provider, middleware) from env; (None, []) means unauthenticated."""
    github, allowed = _github_provider()
    proposer_token = env_or_file("PROPOSER_TOKEN")
    if proposer_token and len(proposer_token) < MIN_PROPOSER_TOKEN_LEN:
        _fail(f"PROPOSER_TOKEN must be at least {MIN_PROPOSER_TOKEN_LEN} characters "
              "(e.g. `openssl rand -hex 32`)")

    if github is None and not proposer_token:
        logger.warning(
            "running UNAUTHENTICATED — anyone who can reach this server can read and "
            "write your bookmarks. Only use this for local testing; set GITHUB_CLIENT_ID / "
            "GITHUB_CLIENT_SECRET / MCP_BASE_URL / ALLOWED_GITHUB_USERS for real deployments."
        )
        return None, []

    from fastmcp.server.auth import MultiAuth
    from fastmcp.server.middleware import AuthMiddleware

    if github and proposer_token:
        auth = MultiAuth(server=github,
                         verifiers=[ProposerTokenVerifier(
                             proposer_token, base_url=github.base_url,
                             required_scopes=github.required_scopes)])
    elif github:
        auth = github
    else:
        logger.warning("only PROPOSER_TOKEN is set — the review agent can connect, but "
                       "no approver can (set the GITHUB_* variables for that)")
        auth = ProposerTokenVerifier(proposer_token)
    return auth, [AuthMiddleware(auth=_access_check(allowed))]


def _ld_errors(fn):
    """Translate LinkdingError/ProposalError into ToolError so the model sees it."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (LinkdingError, ProposalError) as e:
            raise ToolError(str(e)) from e
    return wrapper


def suggest_tags(tag: str, known: set[str], n: int = 3) -> list[str]:
    """Existing tags close to ``tag``: prefix/containment first, then fuzzy."""
    tag = tag.lower()
    contained = sorted((k for k in known if len(tag) >= 3 and len(k) >= 3
                        and (k.startswith(tag) or tag.startswith(k))), key=len)
    fuzzy = difflib.get_close_matches(tag, sorted(known), n=n, cutoff=0.7)
    out: list[str] = []
    for k in contained + fuzzy:
        if k not in out:
            out.append(k)
    return out[:n]


def _parse_ts(raw: str | None) -> datetime:
    """Linkding ISO timestamp (with or without fraction / 'Z') -> aware datetime."""
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _one_line(text: str, n: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 1] + "…"


def create_server(client: LinkdingClient | None = None,
                  store: ProposalStore | None = None,
                  fetch: page.Fetch = page.http_fetch,
                  checker: linkcheck.Checker = linkcheck.http_check,
                  approval_room: matrix.ApprovalRoom | None = None) -> FastMCP:
    """``approval_room`` is the Matrix reader (anything with ``owner`` and
    ``owner_messages()``); by default it is built from the MATRIX_* settings."""
    client = client or build_client()
    approval_room = approval_room or build_approval_room()
    store = store or ProposalStore()  # opens the DB lazily, on first use
    approvals = Approvals(client, store)
    auth, middleware = build_auth()
    mcp = FastMCP("Linkding", instructions=INSTRUCTIONS,
                  auth=auth, middleware=middleware)

    def _guard_new_tags(tags, allow_new_tags: bool) -> None:
        """Refuse tags outside the taxonomy unless explicitly allowed."""
        wanted = [t.lower() for t in (parse_tags(tags) or [])]
        if not wanted or allow_new_tags:
            return
        known = {t.lower() for t in client.taxonomy()}
        unknown = [t for t in wanted if t not in known]
        if unknown:
            hints = "; ".join(f"{t} → {', '.join(s) or 'no close match'}"
                              for t, s in ((t, suggest_tags(t, known)) for t in unknown))
            raise ToolError(
                f"new tag(s) not in the taxonomy: {', '.join(unknown)}. Closest existing: "
                f"{hints}. Use an existing tag, or ask the owner and retry with "
                "allow_new_tags=true.")

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def list_bookmarks(query: str | None = None, limit: int = 20,
                       archived: bool = False) -> dict:
        """Search/list bookmarks, newest first. `query` uses Linkding syntax: words,
        `#tag`, `!unread`, `!untagged`, `!shared`. `archived=true` searches the
        archive instead. Reuse the returned id values as `match` in other tools."""
        if not 1 <= limit <= 100:
            raise ToolError("limit must be 1-100")
        return client.list_bookmarks(query, limit, archived)

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def get_bookmark(match: str) -> dict:
        """Full detail for one bookmark, including notes and archive URL."""
        return client.get_bookmark(match)

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def check_url(url: str) -> dict:
        """Is this URL already bookmarked? Also returns the page's scraped
        title/description — useful before adding."""
        return client.check_url(url)

    @mcp.tool
    @_ld_errors
    def add_bookmark(url: str, title: str | None = None, description: str | None = None,
                     notes: str | None = None, tags: str | None = None,
                     unread: bool = False, shared: bool = False,
                     allow_new_tags: bool = False) -> dict:
        """Bookmark a URL. Omitted title/description are scraped from the page.
        `tags`: comma-separated, from the existing taxonomy; a tag nobody uses yet
        is refused (with suggestions) unless allow_new_tags=true, which needs the
        owner's explicit OK. If the URL is already bookmarked this UPDATES it
        (result has updated_existing=true)."""
        _guard_new_tags(tags, allow_new_tags)
        return client.add_bookmark(url, title, description, notes, tags, unread, shared)

    @mcp.tool
    @_ld_errors
    def edit_bookmark(match: str, url: str | None = None, title: str | None = None,
                      description: str | None = None, notes: str | None = None,
                      tags: str | None = None, unread: bool | None = None,
                      shared: bool | None = None, allow_new_tags: bool = False) -> dict:
        """Edit a bookmark. Only provided fields change. `tags` REPLACES all tags
        ("" clears); a tag nobody uses yet is refused (with suggestions) unless
        allow_new_tags=true, which needs the owner's explicit OK. Clearing text
        fields: description="", notes="". Returns the updated bookmark."""
        _guard_new_tags(tags, allow_new_tags)
        return client.edit_bookmark(match, url, title, description, notes, tags,
                                    unread, shared)

    @mcp.tool
    @_ld_errors
    def archive_bookmark(match: str) -> dict:
        """Move a bookmark to the archive (hidden from the active list, reversible)."""
        return client.archive_bookmark(match)

    @mcp.tool
    @_ld_errors
    def unarchive_bookmark(match: str) -> dict:
        """Restore an archived bookmark to the active list."""
        return client.unarchive_bookmark(match)

    @mcp.tool
    @_ld_errors
    def delete_bookmark(match: str, confirm: bool = False) -> dict:
        """Delete a bookmark permanently. Irreversible — confirm with the user first,
        then call again with confirm=true. (Consider archive_bookmark instead.)"""
        if not confirm:
            target = client.get_bookmark(match)
            raise ToolError(
                f"Refusing to delete {target['title']!r} [{target['id']}] without "
                "confirmation. Ask the user, then retry with confirm=true."
            )
        return client.delete_bookmark(match)

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def list_tags() -> dict:
        """Show all tags Linkding knows, including orphaned ones no bookmark uses.
        Filter bookmarks by tag with query `#tag`. For tagging, use
        get_review_guide's taxonomy instead (in-use tags with counts)."""
        return client.list_tags()

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def get_review_guide() -> dict:
        """Read this before reviewing bookmarks or proposing tags, titles or
        descriptions. Returns the owner's review rules (markdown) and the tag
        taxonomy: every tag in use on a bookmark, with its usage count, sorted by
        name. Prefer these tags; any tag not listed is a new tag. `rejected_tags`
        are new tags the owner turned down: never propose them."""
        counts = client.taxonomy()
        return {
            "rules": load_tagging_rules(),
            "taxonomy": {
                "count": len(counts),
                "tags": dict(sorted(counts.items(), key=lambda kv: kv[0].lower())),
            },
            "rejected_tags": sorted(store.rejected_tags()),
        }

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def propose_changes(match: str, reason: str, tags: str | list[str] | None = None,
                        title: str | None = None,
                        description: str | None = None) -> dict:
        """Propose changes to one bookmark for the owner to approve. Nothing is
        written to Linkding. Follow get_review_guide's rules.

        `tags`: the FULL tag list the bookmark should end with (comma-separated or
        a list); omit to leave tags alone. `title` / `description`: only when they
        need fixing; omit otherwise. `reason`: a short reason for each change.
        Tags not in the taxonomy are flagged as new in the result. Fails if the
        proposal changes nothing or the bookmark already has a pending proposal."""
        bookmark = client.find_bookmark(match)
        return store.propose(bookmark, client.taxonomy(), reason,
                             tags=parse_tags(tags), title=title, description=description)

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def next_review_batch(limit: int = 20) -> dict:
        """The next bookmarks to review, each with `reasons`: `new` (added since
        the last batch), `untagged` (no tags, or only `via-reddit`),
        `no_description`, `suspect_title` (bot wall / generic page name). New
        bookmarks come first (oldest first), then the backlog (newest first).
        Bookmarks with a pending proposal, or dismissed / rejected and unchanged
        since, are skipped. For each item call propose_changes, or
        dismiss_from_queue when nothing should change. Returning a new bookmark
        marks it as seen, so it won't be `new` again. `queue` gives totals."""
        if not 1 <= limit <= 100:
            raise ToolError("limit must be 1-100")
        active = client.all_bookmarks()
        excluded = store.excluded_ids({b["id"]: b.get("date_modified") for b in active})
        mark = store.get_state(NEW_SINCE)
        if mark is None:  # first run: everything already there is backlog, not new
            mark = datetime.now(timezone.utc).isoformat()
            store.set_state(NEW_SINCE, mark)
        since = _parse_ts(mark)

        new, backlog = [], []
        for b in active:
            if b["id"] in excluded:
                continue
            reasons = review.review_reasons(b)
            if _parse_ts(b.get("date_added")) > since:
                new.append((b, [review.NEW] + reasons))
            elif reasons:
                backlog.append((b, reasons))
        new.sort(key=lambda br: _parse_ts(br[0].get("date_added")))
        backlog.sort(key=lambda br: _parse_ts(br[0].get("date_added")), reverse=True)

        batch = (new + backlog)[:limit]
        shown_new = [b for b, r in batch if review.NEW in r]
        if shown_new:
            store.set_state(NEW_SINCE, max(b["date_added"] for b in shown_new))
        queue = {"total": len(new) + len(backlog), review.NEW: len(new)}
        for reason in (review.UNTAGGED, review.NO_DESCRIPTION, review.SUSPECT_TITLE):
            queue[reason] = sum(reason in r for _, r in new + backlog)
        return {"queue": queue, "shown": len(batch),
                "items": [review.queue_item(b, r) for b, r in batch]}

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def dismiss_from_queue(match: str, reason: str) -> dict:
        """Take a bookmark out of the review queue without proposing anything,
        e.g. its short title is actually right, or there is nothing to write a
        description from. It returns to the queue if the bookmark changes."""
        return store.dismiss(client.find_bookmark(match), reason)

    @mcp.tool(tags={PROPOSER})
    def pending_digest(limit: int = 30) -> str:
        """Every pending proposal as ready-to-post text, by proposal number:
        `#n title: changes`, proposals adding new tags first, newest first, at
        most `limit` lines plus the total pending count and a reply hint. End the
        review summary with this text verbatim."""
        if not 1 <= limit <= 100:
            raise ToolError("limit must be 1-100")
        pending, _ = store.list(PENDING, -1)  # SQLite LIMIT -1: no limit
        return digest.render(pending, store.pending_new_tags(), limit)

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def fetch_page_info(match: str) -> dict:
        """What a bookmarked page really is: its title, description, site and a
        text excerpt, for writing a description or fixing a bot-wall title.
        Uses Reddit/YouTube oEmbed where it applies, then the live page, then
        Linkding's snapshot, then the Internet Archive. `blocked: true` means
        every source returned a bot wall: don't take its title as real — fall
        back to the URL, or dismiss the bookmark. `attempts` shows what was tried."""
        b = client.find_bookmark(match)

        def snapshot():
            try:
                return client.latest_snapshot(b["id"])
            except LinkdingError:
                return None

        info = page.page_info(b.get("url", ""), fetch=fetch, snapshot=snapshot,
                              archive_url=b.get("web_archive_snapshot_url") or None)
        return {"bookmark": {"id": b["id"], "url": b.get("url", ""),
                             "title": review.effective_title(b)}, **info}

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def check_links(limit: int = 30) -> dict:
        """Check whether bookmarked links still load, least recently checked
        first, and keep the `dead` tag honest: two failed checks at least 7 days
        apart create a proposal adding `dead`; a `dead` bookmark that loads twice
        in a row gets one removing it. Bot protection (401/403/429/503) never
        counts as a failure. Takes a few seconds per host; run it once per review."""
        if not 1 <= limit <= 100:
            raise ToolError("limit must be 1-100")
        active = client.all_bookmarks()
        last = store.last_checked()
        batch = sorted(active, key=lambda b: (last.get(b["id"], ""), b["id"]))[:limit]
        results = linkcheck.check_all({b["id"]: b.get("url", "") for b in batch}, checker)
        now = datetime.now(timezone.utc)
        for bid, chk in results.items():
            store.record_check(bid, chk.outcome, now, chk.status, chk.error)

        taxonomy = client.taxonomy()
        proposed, failures = [], []
        for b in batch:
            chk = results[b["id"]]
            if chk.outcome == linkcheck.FAIL:
                failures.append({"id": b["id"], "url": b.get("url", ""),
                                 "status": chk.status, "error": chk.error})
            tags = list(b.get("tag_names") or [])
            history = store.check_history(b["id"])
            action = linkcheck.verdict(history, linkcheck.DEAD_TAG in tags)
            if action is None:
                continue
            if action == "add":
                target = tags + [linkcheck.DEAD_TAG]
                reason = f"link failed repeatedly: {linkcheck.describe(history)}"
            else:
                target = [t for t in tags if t != linkcheck.DEAD_TAG]
                reason = f"link loads again: {linkcheck.describe(history)}"
            try:
                p = store.propose(b, taxonomy, reason, tags=target)
                proposed.append({"proposal": p["id"], "id": b["id"], "action": action})
            except ProposalError:
                pass  # already has a pending proposal; the next run will retry
        summary = {o: sum(c.outcome == o for c in results.values())
                   for o in (linkcheck.OK, linkcheck.FAIL, linkcheck.BLOCKED)}
        return {"checked": len(results), **summary, "proposed": proposed,
                "failures": failures}

    # -- approver-only: deciding proposals (docs/adr/0001) --

    @mcp.tool
    @_ld_errors
    def list_proposals(status: str = PENDING, limit: int = 50) -> dict:
        """Proposals for the owner to decide, oldest first: each shows before→after
        for tags (added / removed / new), title and description, with the
        reviewer's reason. `new_tags` summarises new tags across all pending
        proposals and how many proposals use each — present those first, since
        approving a proposal approves its new tags. `status`: pending (default),
        approved, rejected or stale."""
        if not 1 <= limit <= 200:
            raise ToolError("limit must be 1-200")
        items, total = store.list(status, limit)
        return {"status": status, "total": total, "shown": len(items),
                "new_tags": store.pending_new_tags(), "proposals": items}

    @mcp.tool
    @_ld_errors
    def approve_proposals(ids: list[int]) -> dict:
        """Apply proposals to Linkding (only with the owner's say-so). Approving
        a proposal approves its new tags. A proposal whose bookmark changed since
        it was made is marked stale and skipped. Returns a result per id."""
        results = []
        for r in approvals.approve(ids):
            if r.outcome == APPROVED:
                results.append({"id": r.id, "status": APPROVED, "bookmark": r.bookmark})
            elif r.outcome in (STALE, NOT_PENDING):
                results.append({"id": r.id, "status": r.status, "note": r.note})
            else:  # not found, or Linkding failed
                results.append({"id": r.id, "status": "error", "error": r.note})
        summary: dict[str, int] = {}
        for r in results:
            summary[r["status"]] = summary.get(r["status"], 0) + 1
        return {"summary": summary, "results": results}

    @mcp.tool
    @_ld_errors
    def revise_proposal(id: int, tags: str | list[str] | None = None,
                        title: str | None = None,
                        description: str | None = None) -> dict:
        """Change a pending proposal before approving it, e.g. "approve, but use
        X instead of Y". Given fields replace the proposed values (`tags` is the
        full list); title="" / description="" drops that change; omitted fields
        are kept."""
        return approvals.revise(id, tags=parse_tags(tags), title=title,
                                description=description)

    @mcp.tool
    @_ld_errors
    def reject_proposals(ids: list[int], reason: str | None = None) -> dict:
        """Reject proposals; nothing is written to Linkding. The bookmarks stay out
        of the review queue until they change."""
        return {"results": [
            {"id": r.id, "status": r.status} if r.outcome == REJECTED
            else {"id": r.id, "status": "error", "error": r.note}
            for r in approvals.reject(ids, reason)]}

    @mcp.tool
    @_ld_errors
    def reject_tag(tag: str) -> dict:
        """Turn down a proposed new tag: it is removed from every pending proposal
        and can't be proposed again. Proposals left changing nothing are
        rejected. A tag already in use on a bookmark is refused."""
        return approvals.reject_tag(tag)

    # -- approvals from Matrix (docs/adr/0002) --

    def _post_text(messages: list[dict]) -> str:
        """What the review agent posts in the approval room."""
        def numbers(ids: list[int]) -> str:
            return " ".join(f"#{pid}" for pid in ids)

        lines = []
        for m in messages:
            if m["outcome"] == REFUSED:
                lines.append(f'Refused "{_one_line(m["text"])}": {m["error"]}. '
                             "Nothing from this message was applied.")
            for r in m.get("results", []):
                if r["outcome"] == command_messages.TAG_BANNED:
                    effects = [f"{what} {numbers(r[what])}"
                               for what in ("revised", "rejected") if r[what]]
                    lines.append(f"tag {r['tag']} banned: "
                                 + (", ".join(effects) or "no pending proposal used it"))
                    continue
                if r["outcome"] == command_messages.FAILED_PARTWAY:
                    lines.append(f'Failed partway through "{_one_line(m["text"])}": '
                                 f"{r['note']}. Check the pending proposals.")
                    continue
                if r["outcome"] == command_messages.NOTHING_PENDING:
                    lines.append("approve all: nothing was pending before your message")
                    continue
                if r["outcome"] == command_messages.LEFT_PENDING:
                    lines.append(f"{numbers(r['ids'])} left pending: created after "
                                 "your message")
                    continue
                what = {APPROVED: "approved", REJECTED: "rejected",
                        STALE: "stale, skipped",
                        ERROR: "failed, still pending; send the command again",
                        }.get(r["outcome"], "not applied")
                if r["outcome"] == APPROVED and r.get("revised"):
                    what = "revised, approved"
                if r.get("reason"):
                    what += f" ({_one_line(r['reason'], 60)})"
                line = f"#{r['id']} {what}: {_one_line(r['title'])}"
                if r.get("note"):
                    line += f" ({r['note']})"
                lines.append(line)
        # List items: Markdown would turn a line starting with "#41" into a
        # heading and run single-newline lines together (see digest.render).
        return "\n".join(f"- {line}" for line in lines) or "Nothing to apply."

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def apply_approval_commands() -> dict:
        """Apply the approval commands the owner wrote in the approval room
        (Matrix). Call this after each message the owner sends in the approval
        room, then post the returned `post` text there, verbatim. It takes no
        arguments because the server reads the owner's messages itself
        (docs/adr/0002): you decide when it looks, never what is applied, so
        don't summarise or relay the owner's words to any tool.

        The owner writes one command per line (verbs in any case, proposal
        numbers as 41 or #41):
          approve 41 42             approve those proposals
          approve all               every pending proposal created before the
                                    message was sent, except ones it rejects
          reject 43 44 not a guide  reject, with an optional reason; a reason
                                    with a number in it goes after a colon
                                    (reject 43 44: 3 broken links)
          no tag gizmos             ban a new tag: removed from every pending
                                    proposal, never proposed again (a tag
                                    already in use can't be banned)
          42 tags: homelab, linux   revise the proposal (as revise_proposal),
          42 title: New title       then approve it; lines for the same
          42 description: Text      proposal combine
        A message whose first line starts with one of these is a command
        message; anything else is chat and is skipped.

        Only the owner's own text messages from the last 24 hours count, each at
        most once. A command message is applied whole or refused whole: a line
        that doesn't parse, an unknown or already-decided proposal number, a
        proposal both approved and rejected, or a revision revise_proposal would
        refuse, refuses it, naming the line, and nothing is written. A proposal
        whose bookmark changed since it was made is reported stale and skipped.
        Returns `messages` (each new owner message: event_id, sent_at, text,
        outcome applied | refused | chat, and `results` or `error`) and `post`.
        Each result is a proposal (id, title, outcome approved | rejected |
        stale | error, and reason / revised / note), a tag ban (outcome
        tag_banned, tag, revised and rejected ids), what `approve all` left
        (nothing_pending; left_pending with the ids created after the message),
        or failed_partway when applying broke off (check the pending proposals).
        "Nothing to apply." is a normal result, e.g. after a chat message or a
        second call."""
        if approval_room is None:
            missing = missing_matrix_settings()
            raise ToolError("Matrix approvals not configured"
                            + (f": set {', '.join(missing)}" if missing else ""))
        now = datetime.now(timezone.utc)
        try:
            found = approval_room.owner_messages()
        except matrix.MatrixError as e:
            raise ToolError(f"couldn't read the approval room; nothing was applied: "
                            f"{e}") from e
        # The reader filters too; approving rests on these two checks, so they
        # are repeated here (docs/adr/0002).
        recent = sorted((m for m in found if m.sender == approval_room.owner
                         and now - matrix.WINDOW <= m.sent_at),
                        key=lambda m: m.sent_at)
        done = store.processed_messages(m.event_id for m in recent)
        messages = []
        for m in recent:
            if m.event_id in done:
                continue
            entry = {"event_id": m.event_id,
                     "sent_at": m.sent_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "text": m.body}
            error = planned = None
            try:
                parsed = commands.parse(m.body)
            except Exception as e:
                logger.exception("parsing approval message %s", m.event_id)
                parsed = commands.Refusal(1, _one_line(m.body),
                                          f"internal error: {type(e).__name__}: {e}")
            if parsed is None:
                outcome = CHAT
            elif isinstance(parsed, commands.Refusal):
                outcome, error = REFUSED, str(parsed)
            else:
                # The whole message is checked before anything is written.
                try:
                    planned = command_messages.plan(parsed, approvals)
                    outcome = APPLIED
                except command_messages.Refused as e:
                    outcome, error = REFUSED, str(e)
                except Exception as e:
                    # Refused, not raised: an error here would otherwise come
                    # back on every call and block the owner's later messages.
                    logger.exception("checking approval message %s", m.event_id)
                    outcome, error = REFUSED, f"internal error: {type(e).__name__}: {e}"
            # Recorded before anything is written, so a message is applied at
            # most once even if this call dies halfway or two calls overlap.
            if not store.record_message(m.event_id, outcome, error):
                continue
            entry["outcome"] = outcome
            if planned is not None:
                try:
                    entry["results"] = command_messages.apply(planned, m.sent_at,
                                                              approvals)
                except Exception as e:
                    # The message is recorded, so it won't be applied again:
                    # say that it broke off, and go on to the next message.
                    logger.exception("applying approval message %s", m.event_id)
                    entry["results"] = [{"outcome": command_messages.FAILED_PARTWAY,
                                         "note": f"{type(e).__name__}: {e}"}]
            elif outcome == REFUSED:
                entry["error"] = error
            messages.append(entry)
        return {"messages": messages, "post": _post_text(messages)}

    @mcp.tool(tags={PROPOSER})
    @_ld_errors
    def list_snapshots(match: str) -> dict:
        """Archival snapshots for a bookmark: local HTML snapshots (assets) and the
        Internet Archive URL when available."""
        return client.list_snapshots(match)

    return mcp


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    server = create_server()
    server.run(
        transport="http",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        path=os.environ.get("MCP_PATH", "/mcp"),
    )


if __name__ == "__main__":
    main()
