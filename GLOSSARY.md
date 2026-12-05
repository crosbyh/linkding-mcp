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
