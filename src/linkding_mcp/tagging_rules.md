# Bookmark review rules

These rules govern how an agent proposes tags, titles and descriptions for the
owner's Linkding bookmarks. The server serves this file to agents verbatim, so it
is the single source of truth: change the rules here, not in agent prompts.

## Every change is a proposal

- Never edit a bookmark directly during a review. Write a proposal; the owner
  approves, edits or rejects it in chat, and only approval writes to Linkding.
- One proposal per bookmark, covering everything you would change on it: the
  full tag list you want it to end with, and a title and/or description only
  where they need fixing.
- Give a short reason for each change. The owner reads these to decide quickly.

## Tags

- **Use the existing taxonomy.** The allowed tags are the ones currently in use
  on bookmarks, with their counts. Prefer a well-used tag over a rare
  near-synonym.
- **New tags need approval.** You may propose a tag that does not exist yet,
  but flag it as new and say why no existing tag fits. Do not invent a new tag
  when an existing one is close enough.
- **Lowercase, hyphenated, singular concept** (`homeassistant`, `nintendo-switch`).
  Never turn the words of a page title into tags.
- **Keep existing tags** unless one is plainly wrong. Say so in the reason when
  you drop one.
- Aim for roughly 2–5 tags. A bookmark should be findable by its topic and, where
  relevant, by its platform and what kind of thing it is.

### Tags with special meaning

| Tag | Rule |
|---|---|
| `software` | A broad first-pass filter. Add it to anything that is a program, app or tool you can install or run, alongside the specific tags. |
| `articles`, `guides`, `bestof`, `inspiration` | The kind of page. Add whenever it fits: an essay or post (`articles`), a how-to (`guides`), a curated best-of list (`bestof`), something saved for ideas (`inspiration`). |
| `via-reddit` | Provenance, not topic: set by the workflow that imports Reddit saves. Keep it where present; never add it yourself. A bookmark whose only tag is `via-reddit` counts as untagged. |
| `dead` | The link no longer loads. Propose it only from repeated failed link checks, never from one failure, and never because of bot protection (refusals, rate limits and challenge pages are not dead). |

## Titles

Propose a new title only when the current one is wrong, typically because
Linkding scraped a bot wall or a generic page name, for example:

- Reddit placeholders: "Reddit - Dive into anything", "Reddit - The heart of the
  internet", "Reddit - Please wait for verification", "Reddit"
- "- YouTube", "Making sure you're not a bot!", "Robot or human?", "[no title]",
  "Just a moment...", "Access denied"
- A generic page name or bare domain that says nothing about the page: "Home",
  "index", "Amazon.com". (A project homepage titled with the project's name, like
  "Ladybird", is fine; dismiss it from the queue.)

Get the real title from the page itself (for Reddit, the post title; for YouTube,
the video title), falling back to the URL slug. Keep the page's own wording; don't
editorialise. For Reddit posts, use the post title as-is.

Leave a title alone when it is merely long, informal or oddly cased.

## Descriptions

- Fill in a description only when it is empty.
- One or two plain sentences saying what the page is and why it is useful, in
  your own words. Use the page's meta description if it already does that.
- No marketing language, no "This page…" openers.

## What not to do

- Don't change URLs, notes, read/unread or sharing state.
- Don't archive or delete anything.
- Don't propose changes to a bookmark that already has a pending proposal.
