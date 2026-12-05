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

Don't guess. A bookmark you can't classify with confidence is better dismissed
with a reason than tagged wrongly.
```

## Hermes configuration

`~/.hermes/config.yaml` on the Hermes host:

```yaml
mcp_servers:
  linkding:
    url: "https://linkding-mcp.armsaw.net/mcp"
    headers:
      Authorization: "Bearer <PROPOSER_TOKEN>"
```

The token is the same value as the `ldmcp_proposer_token` Docker secret on the
dockerhost. Keep it in 1Password (`Agents` vault) rather than in the file where
Hermes' secret injection allows.

Schedule the prompt above as a daily Hermes cron job. Its summary is the
notification: when it says proposals are waiting, open a claude.ai chat with the
Linkding connector and ask to review pending proposals.

## Reviewing proposals (owner, in claude.ai)

Ask "show me pending bookmark proposals". The chat calls `list_proposals`, which
lists new tags first. Typical replies:

- "Approve all except 12 and 15" → `approve_proposals`
- "Approve 7 but use `homelab` instead of `selfhosting`" → `revise_proposal`, then approve
- "No to the tag `gizmos`" → `reject_tag` (removed everywhere, never proposed again)
- "Reject 12, it's not a guide" → `reject_proposals`

A proposal whose bookmark you edited since it was made is marked stale instead
of overwriting your edit; the next review picks the bookmark up again.
