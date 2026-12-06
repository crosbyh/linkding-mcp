# Glossary

**Taxonomy**: the set of tags currently in use on at least one bookmark, with
their counts. Computed from bookmarks, not from Linkding's `/api/tags/`, which
also lists orphaned tags that no bookmark uses.

**New tag**: a tag not in the taxonomy. It reaches Linkding only through an
approved proposal.

**Review**: an agent pass over bookmarks that need attention, producing
proposals.

**Review queue**: the bookmarks a review should look at: added since the last
review, untagged (including tagged only `via-reddit`), missing a description, or
with a suspect title. Excludes bookmarks with a pending proposal, and bookmarks
dismissed or rejected and unchanged since.

**Dismissal**: a review's decision to leave a bookmark alone (e.g. its short title
is right). Lasts until the bookmark changes.

**Proposal**: one bookmark's proposed end state (tags, and title/description
where they need fixing) with a reason per change. Pending until the owner
approves, edits or rejects it; approval applies it to Linkding.

**Proposer**: the identity a review agent connects as. It can read bookmarks and
write proposals, but cannot edit bookmarks.

**Approver**: the owner, in chat. Can approve or reject proposals and edit
bookmarks directly.

**Tagging rules**: `src/linkding_mcp/tagging_rules.md`, served to agents by the
server.

**Approval room**: the unencrypted Matrix room where review summaries arrive and
the owner replies to approve. The server reads the owner's replies there itself,
so it never relies on the review agent's account of what the owner said.
_Avoid_: home room (Hermes's general room, which is encrypted)

**Approval command**: a line the owner writes in the approval room that approves,
rejects, revises or bans a tag, e.g. `approve 41 42`, `reject 43 not a guide`,
`no tag gizmos`, `42 tags: homelab, linux`. A message whose first word is a
command is a **command message**; the server applies it whole or not at all.
Anything else in the room is chat.

**Proposal number**: the `#41` that identifies a proposal in summaries and
approval commands. Not a bookmark ID.
_Avoid_: bookmark number, item number
