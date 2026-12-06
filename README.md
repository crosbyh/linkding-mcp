# linkding-mcp

An [MCP](https://modelcontextprotocol.io) server for **[Linkding](https://linkding.link)**
bookmarks and web archival, designed to work as a
[claude.ai / Claude Desktop custom connector](https://support.claude.com/en/articles/11175166)
— so Claude can search, add, tag, archive, and delete your bookmarks (and inspect
their archival snapshots) from the web or desktop app.

Talks to Linkding's REST API with a personal API token. Targets Linkding v1.31+
(token auth, limit/offset pagination, assets API for HTML snapshots). Built with
[FastMCP](https://gofastmcp.com); authentication uses GitHub OAuth via FastMCP's
OAuth proxy, restricted to an allowlist of GitHub usernames.

## Tools

| Tool | Description |
|---|---|
| `list_bookmarks` | Search/list, newest first; Linkding query syntax (`#tag`, `!unread`, …) |
| `get_bookmark` | Full detail for one bookmark, including notes and archive URL |
| `check_url` | Is a URL already bookmarked? Returns scraped page metadata too |
| `add_bookmark` | Bookmark a URL — title/description/notes/tags; upserts by URL |
| `edit_bookmark` | Change url / title / description / notes / tags / unread / shared |
| `archive_bookmark` / `unarchive_bookmark` | Move to/from the archive (reversible) |
| `delete_bookmark` | Permanent delete; requires `confirm=true` |
| `list_tags` | Show all tags |
| `list_snapshots` | Archival snapshots: local HTML assets + Internet Archive URL |
| `get_review_guide` | Bookmark review rules + in-use tags with counts |
| `propose_changes` | Propose tags / title / description for one bookmark; nothing is written until the owner approves |
| `next_review_batch` | The next bookmarks to review (new, untagged, no description, suspect title), with reasons and queue totals |
| `dismiss_from_queue` | Leave a bookmark alone; it returns to the queue only if it changes |
| `fetch_page_info` | A page's real title / description / excerpt, via Reddit or YouTube oEmbed, the live page, Linkding's snapshot or the Internet Archive; flags bot walls |
| `pending_digest` | Every pending proposal as ready-to-post text (`#n title: changes`, new tags first) with the total and a reply hint; ends the review summary |
| `apply_approval_commands` | Apply the approval commands (`approve 41 42`, `approve all`, `reject 43 reason`, `no tag gizmos`, `42 tags: a, b`; see [Approval commands](#approval-commands)) the owner wrote in the Matrix approval room. No arguments: the server reads the room itself and acts only on the owner's own messages, under 24 hours old, each once. Returns per-message results and text to post back |
| `check_links` | Check links least-recently-checked first; repeated failures a week apart propose `dead`, recovered links propose removing it |
| `list_proposals` | Pending (or approved / rejected / stale) proposals as before→after diffs, with a summary of new tags |
| `approve_proposals` | Apply proposals to Linkding; ones whose bookmark changed since are marked stale |
| `revise_proposal` | Adjust a pending proposal before approving it |
| `reject_proposals` | Reject proposals; nothing is written |
| `reject_tag` | Turn down a new tag everywhere; it can't be proposed again |

The review tools work as a pair of roles: a review agent (connecting with `PROPOSER_TOKEN`) can read bookmarks, take items from the review queue and propose changes; only the owner can approve them: in chat (GitHub login), or by replying in the Matrix approval room, which the server reads itself (`docs/adr/0002-matrix-approvals-verified-by-server.md`). See `docs/adr/0001-approval-enforced-by-identity.md` and the rules in `src/linkding_mcp/tagging_rules.md`. The scheduled review job, its Hermes config and the approval workflow in chat are in [`docs/review-agent.md`](docs/review-agent.md).

### Approval commands

What the owner can reply in the approval room. One command per line, blank lines
ignored, verbs in any case, proposal numbers written `41` or `#41`:

| Command | Effect |
|---|---|
| `approve 41 42` | Approve those proposals |
| `approve all` | Approve every pending proposal created before the message was sent (never one created after), except ones the same message rejects |
| `reject 43 44 not a guide` | Reject; the text after the numbers is an optional reason. A reason with a number or `#` in it needs a colon first: `reject 43 44: 3 broken links` |
| `no tag gizmos` | Ban a new tag (one already in use on a bookmark is refused): removed from every pending proposal (those left changing nothing are rejected) and never proposed again |
| `42 tags: homelab, linux` | Revise the proposal's full tag list, then approve it |
| `42 title: New title` / `42 description: Text` | Revise, then approve. Empty text keeps the bookmark's current title / description. Several lines for one proposal combine |

A message is a **command message** when its first line starts with `approve`,
`reject`, `no tag`, or a number followed by `tags:` / `title:` / `description:`.
Anything else ("no thanks", "42 is my favourite number") is chat and is skipped.
A command message is applied whole or not at all: it is checked completely before
anything is written, and a line that doesn't parse, an unknown or already-decided
proposal number, a proposal both approved and rejected, or a revision
`revise_proposal` would refuse, refuses the message, naming the line and the
reason. Refused and chat messages are reported once.

Bookmarks are matched by numeric id, exact URL, or title/URL substring; ambiguous
matches return candidates so the model can retry with an id. Adding a URL that is
already bookmarked updates the existing bookmark (Linkding upserts by URL); omitted
title/description are scraped from the page.

## Setup

### 1. Linkding API token

In Linkding: **Settings → Integrations → REST API**. Copy the token into
`LINKDING_API_TOKEN` (or a secret file via `LINKDING_API_TOKEN_FILE`).

### 2. GitHub OAuth app (connector authentication)

1. <https://github.com/settings/developers> → **OAuth Apps → New OAuth App**.
2. **Authorization callback URL**: `https://linkding-mcp.example.com/auth/callback`
   (your `MCP_BASE_URL` + `/auth/callback`).
3. Register, generate a client secret, and set `GITHUB_CLIENT_ID` /
   `GITHUB_CLIENT_SECRET` / `ALLOWED_GITHUB_USERS`.

Leaving the client ID/secret unset runs the server **unauthenticated** — local
testing only.

### 3. Configuration reference

| Variable | Required | Description |
|---|---|---|
| `LINKDING_URL` | yes | Linkding base URL, e.g. `https://links.example.com` |
| `LINKDING_API_TOKEN` | yes | API token (or `LINKDING_API_TOKEN_FILE`) |
| `TZ` | no | Timezone for date display |
| `MCP_BASE_URL` | with auth | Public URL of this server |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | with auth | OAuth app credentials (or `_FILE`) |
| `ALLOWED_GITHUB_USERS` | with auth | Comma-separated GitHub logins allowed in |
| `CONSENT_MODE` | no | `external` (default), `true`, `remember`, `false` — see below |
| `ALLOWED_CLIENT_REDIRECT_URIS` | no | Redirect-URI patterns clients may register (default: claude.ai callback + localhost) |
| `PROPOSER_TOKEN` | no | Static bearer token (≥32 chars) for a review agent. It gets the **proposer** role: read tools and `propose_changes` only (or `PROPOSER_TOKEN_FILE`) |
| `MATRIX_HOMESERVER` | for Matrix approvals | Homeserver base URL, e.g. `https://matrix.example.com` |
| `MATRIX_ACCESS_TOKEN` | for Matrix approvals | Access token of the server's own read-only Matrix account (or `MATRIX_ACCESS_TOKEN_FILE`) |
| `MATRIX_APPROVAL_ROOM` / `MATRIX_APPROVAL_ROOM_FILE` | for Matrix approvals | Room ID of the unencrypted approval room, e.g. `!abc:example.com` |
| `MATRIX_OWNER` | for Matrix approvals | The owner's Matrix ID, e.g. `@you:example.com`. Only this sender's messages can approve. All four `MATRIX_*` settings are needed, or `apply_approval_commands` answers "Matrix approvals not configured" |
| `HOST` / `PORT` / `MCP_PATH` | no | Bind address (`0.0.0.0`), port (`8000`), path (`/mcp`) |
| `FASTMCP_HOME` | no | OAuth client-registration storage (`/data` in Docker) |
| `PROPOSALS_DB` | no | Proposal database path (default `$DATA_DIR` or `$FASTMCP_HOME` + `/proposals.db`, i.e. `/data/proposals.db` in Docker) |

### 4. Run it

See [`compose.example.yml`](compose.example.yml). Expose it publicly at
`MCP_BASE_URL` through your reverse proxy; optionally restrict ingress to Anthropic's
egress range (`160.79.104.0/21`). Persist `/data` or connected clients must
re-authorize after every restart.

### 5. Verify, then connect Claude

```bash
npx @modelcontextprotocol/inspector   # → https://linkding-mcp.example.com/mcp
```

Then claude.ai (or Claude Desktop) → **Settings → Connectors → Add custom connector**
with the same URL. You'll land on GitHub's authorize page; approve, and the tools
appear. Ask Claude: *"what did I bookmark about docker?"*

### Why `CONSENT_MODE=external` is the default

FastMCP's built-in consent page (as of 3.4.4) regenerates its CSRF token on every GET
of the consent URL. Browsers and claude.ai routinely prefetch that URL, invalidating
the token the visible page holds, so submitting the form fails with **"Invalid or
expired consent token"**. `external` skips that page and delegates consent to GitHub's
own authorization screen. The client redirect-URI allowlist (claude.ai + localhost by
default) prevents the classic risk of a consent-less flow — an arbitrary
dynamically-registered client silently capturing an authorization code.

## Failure modes

- **401 from Linkding** → the API token is wrong or was revoked; copy it again from
  Settings → Integrations → REST API.
- **GitHub login succeeds but tools are denied** → your login isn't in
  `ALLOWED_GITHUB_USERS` (check logs for `denied authenticated GitHub user`).
- **Connector breaks after a redeploy** → `/data` wasn't persisted, or the GitHub
  client secret changed (registration storage is keyed to it). Re-add the connector.
- **`list_snapshots` shows no local snapshots** → Linkding's HTML snapshots require
  `LD_ENABLE_SNAPSHOTS=True` on the Linkding instance; the Internet Archive URL only
  appears when Linkding's web-archive integration is enabled.

## Development

```bash
uv sync
uv run pytest
```

## License

MIT
