# 1. Approval is enforced by identity, not by instructions

Date: 2026-12-05. Status: accepted.

## Context

A scheduled agent will review bookmarks and suggest tags, titles and
descriptions. The owner wants every change, and especially every new tag, to
wait for their approval in chat. An instruction in a prompt ("don't edit, only
propose") is not enforcement: a confused or misbehaving agent can still call
`edit_bookmark`.

## Decision

The server gives each connection a role based on how it authenticated:

- **Approver**: the owner via the claude.ai connector (GitHub OAuth, allowlisted
  login). Gets every tool, including edits and approving proposals.
- **Proposer**: a review agent (e.g. Hermes) authenticating with its own static
  bearer token. Gets the tools tagged `proposer` in `server.py`: read tools,
  `propose_changes`, and tools that write only the proposal store's own
  bookkeeping (`next_review_batch` advances the "new since" mark,
  `dismiss_from_queue` records a dismissal, `check_links` records link checks
  and files `dead` proposals). It cannot edit bookmarks or approve anything, so
  its changes can only reach Linkding through an approved proposal.

Approving a proposal approves everything in it, including any new tags, which
the proposal lists explicitly.

## Consequences

- The line is "never writes to Linkding", not "never writes". A misbehaving
  proposer can at worst dismiss bookmarks from the queue or skip new ones; it
  can't change a bookmark. Dismissals lapse when the bookmark changes.

- The review agent needs a separate token, deployed as a Docker secret.
- Direct edits by the approver still add new tags only after an explicit
  `allow_new_tags=true`, mirroring `delete_bookmark`'s `confirm=true`, so a chat
  session can't add one by accident.
- Proposals persist in SQLite under `/data`, alongside the OAuth state.
