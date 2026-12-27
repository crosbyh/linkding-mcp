# Bookmark review agent

The prompt for the scheduled review job (Hermes cron). It connects to this
server with `PROPOSER_TOKEN`, so it can only read and propose (ADR 0001); the
rules themselves come from the server, so this prompt stays short. Change rules
in `src/linkding_mcp/tagging_rules.md`, not here.

## Prompt

```text
You are reviewing the owner's Linkding bookmarks. You can read bookmarks and
propose changes; you cannot edit anything, and the owner approves every
proposal in a separate chat.

1. Call get_review_guide. Follow its rules exactly. Use only tags in its
   taxonomy unless no existing tag fits; never propose a rejected tag.
2. Call next_review_batch (limit 20). For each item, guided by its `reasons`:
   - untagged / new: choose tags from the taxonomy.
   - no_description: write one or two plain sentences.
   - suspect_title: find the real title.
   Call fetch_page_info whenever the stored title, description and URL aren't
   enough to be confident. If it reports blocked: true, don't use its title;
   use url_slug or the URL itself, and skip the description if there's nothing
   reliable to write from.
   Then call propose_changes with the full tag list and a short reason per
   change, or dismiss_from_queue with a reason if nothing should change.
3. Call check_links (limit 30) once.
4. Finish with a short summary: proposals made (and how many add new tags,
   naming them), bookmarks dismissed, link-check results, and what is left in
   the queue. If nothing was proposed, say so in one line.
5. Call pending_digest and end the summary with its text verbatim, unchanged,
   so the owner can reply by proposal number.

The summary is rendered as Markdown in a chat room. Write your own part as a
few short plain sentences or "- " list items: no headings, no tables, and never
start a line or list item with "#" (write proposal numbers in bold: **#41**).

Don't guess. A bookmark you can't classify with confidence is better dismissed
with a reason than tagged wrongly.
```

## Hermes configuration

The token is the `ldmcp_proposer_token` Docker secret on the dockerhost (a copy
lives in 1Password, `Agents` vault). On the Hermes host it goes in
`~/.hermes/.env` as `LINKDING_MCP_TOKEN`, and `~/.hermes/config.yaml` refers to
it, so the file never holds the secret:

```yaml
mcp_servers:
  linkding:
    url: "https://linkding-mcp.armsaw.net/mcp"
    headers:
      Authorization: "Bearer ${LINKDING_MCP_TOKEN}"
```

Check it with `hermes mcp test linkding` (proposer tools only, no edits), then
`hermes gateway restart` so scheduled jobs see the server.

The job runs the prompt above daily and delivers its summary to the **approval
room** (GLOSSARY, ADR 0002), not Hermes's home room:

```sh
hermes cron create "every day at 7am" "$(cat linkding-review.prompt.txt)" \
  --name linkding-review --deliver "matrix:<approval room ID>"
```

After changing the prompt here, recreate the job (`hermes cron remove
linkding-review`, then create).

## The approval room

An invite-only, **unencrypted** Matrix room with three members: the owner,
Hermes, and `@linkding-mcp`, the server's own read-only account. It is
unencrypted on purpose: the server reads the owner's replies itself, so that
approval never rests on Hermes's account of them. `scripts/setup-matrix-approvals.sh`
sets all of this up; by hand it is:

- Create `@linkding-mcp` (continuwuity admin room: `!admin users create-user
  linkding-mcp`), log in once for an access token, and store the token and the
  room ID as the `ldmcp_matrix_token` / `ldmcp_matrix_room` secret files on the
  dockerhost.
- The owner invites Hermes (it only joins rooms the owner invites it to).
- With three members the room isn't a DM, so list it in Hermes's
  `MATRIX_FREE_RESPONSE_ROOMS` (and `MATRIX_ALLOWED_ROOMS` if that is set), or
  Hermes answers only when mentioned.
- Room topic, which Hermes sees in its context: "After each message from the
  owner here, call apply_approval_commands (no arguments) and post its `post`
  text verbatim. Never relay the owner's words to a tool."

## Reviewing proposals (owner, in Matrix)

Reply in the approval room, one command per line. Numbers are proposal numbers
from the summary's list:

```text
approve 41 42
approve all
reject 43 not a guide
reject 43 44: 3 broken links      (colon before a reason that contains numbers)
no tag gizmos                     (new tags only; never proposed again)
42 tags: homelab, linux           (also `42 title: …`, `42 description: …`; revises, then approves)
```

A message is applied whole or refused whole, naming the bad line. `approve all`
covers proposals created before the message was sent. Each message counts once,
and only within 24 hours. Anything that doesn't start with a command is chat.

## Reviewing proposals (owner, in claude.ai)

Ask "show me pending bookmark proposals". The chat calls `list_proposals`, which
lists new tags first. Typical replies:

- "Approve all except 12 and 15" → `approve_proposals`
- "Approve 7 but use `homelab` instead of `selfhosting`" → `revise_proposal`, then approve
- "No to the tag `gizmos`" → `reject_tag` (removed everywhere, never proposed again)
- "Reject 12, it's not a guide" → `reject_proposals`

A proposal whose bookmark you edited since it was made is marked stale instead
of overwriting your edit; the next review picks the bookmark up again.
