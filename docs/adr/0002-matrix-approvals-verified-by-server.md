# 2. Approvals from Matrix are verified by the server

Date: 2026-12-06. Status: accepted. Extends ADR 0001.

The owner wants to approve proposals by replying to the review summary in
Matrix, where it arrives, rather than in a claude.ai chat. The review agent
(Hermes) relays those replies, but it holds only the proposer token, and ADR 0001
requires approval to rest on the owner's identity, not on an agent's account of
it. So the server never takes the command text from Hermes. Hermes only asks the
server to look (`apply_approval_commands`), and the server reads the
**approval room** itself, as its own read-only Matrix account
(`@linkding-mcp`). It acts only on messages whose sender is the configured owner,
in the configured room, under 24 hours old, and not already applied. It parses
them with a strict grammar, and a message that starts like a command but doesn't
parse is refused whole.

## Considered options

- **Give Hermes approver tools in chat sessions.** Free-form replies and little
  work, but enforcement would move into Hermes's configuration and judgement.
- **Server checks only message metadata, Hermes supplies the text.** This works
  in an encrypted room (sender and time are visible, content isn't), but Hermes
  would decide what the owner meant, so it amounts to the option above.
- **Server runs its own end-to-end-encrypted client.** Full verification inside
  an encrypted room, at the cost of a crypto store, key sharing and a sync loop
  in the MCP server.
- **Approval web page linked from Matrix.** Strict, but it isn't a reply.

## Consequences

- The approval room is **unencrypted**, on purpose: the server must read message
  bodies. It is invite-only (owner, Hermes, `@linkding-mcp`) on the self-hosted
  homeserver. Hermes's general home room stays encrypted.
- Hermes passes no event ID (Matrix doesn't expose one to its agent), so the
  server finds unapplied owner messages itself; Hermes only decides *when* it
  looks, never *what* is applied.
- `approve all` covers proposals created before the owner's message was sent,
  never ones created after.
- Approving in claude.ai keeps working unchanged.
