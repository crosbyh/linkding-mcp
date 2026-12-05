import pytest

from linkding_mcp import review
from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import NEW_SINCE, create_server


@pytest.mark.parametrize("title,url", [
    ("Reddit - Dive into anything", "https://www.reddit.com/r/x/comments/1/y/"),
    ("Reddit - The heart of the internet", "https://reddit.com/r/x/"),
    ("Reddit - Please wait for verification", "https://reddit.com/r/x/"),
    ("- YouTube", "https://www.youtube.com/watch?v=1"),
    ("Making sure you're not a bot!", "https://example.org/a"),
    ("Robot or human?", "https://www.walmart.com/ip/1"),
    ("Just a moment...", "https://example.org/a"),
    ("[no title]", "https://example.org/a"),
    ("HOME", "https://sites.google.com/view/x"),
    ("Amazon.com", "https://www.amazon.com/dp/B01"),
    ("etsy.com", "https://www.etsy.com/listing/1"),
    ("", "https://example.org/a"),
])
def test_suspect_titles(title, url):
    assert review.is_suspect_title(title, url)


@pytest.mark.parametrize("title,url", [
    ("Helix", "https://helix-editor.com/"),
    ("UTM", "https://getutm.app/faq/"),
    ("Home Assistant dashboards that don't suck", "https://example.org/ha"),
    ("Reddit is down again", "https://news.example.com/x"),
    ("Git", "https://git-scm.com/book/en/v2"),
    ("Ladybird", "https://ladybird.org/"),           # project homepage, site name
    ("Printables", "https://www.printables.com/model/1"),
])
def test_ordinary_titles_not_suspect(title, url):
    assert not review.is_suspect_title(title, url)


def test_via_reddit_only_counts_as_untagged():
    assert review.is_untagged({"tag_names": []})
    assert review.is_untagged({"tag_names": ["via-reddit"]})
    assert not review.is_untagged({"tag_names": ["via-reddit", "macos"]})


def test_scraped_description_counts():
    b = {"id": 1, "url": "https://ok.example/a", "title": "Fine title", "tag_names": ["x"],
         "description": "", "website_description": "scraped"}
    assert review.review_reasons(b) == []


def bm(id, added, tags=("macos",), title="A perfectly good title", description="desc",
       modified=None):
    return {"id": id, "url": f"https://site{id}.example/page", "title": title,
            "description": description, "tag_names": list(tags),
            "date_added": added, "date_modified": modified or added}


LIBRARY = [
    bm(1, "2026-01-01T00:00:00Z"),                                 # fine: never queued
    bm(2, "2026-02-01T00:00:00Z", tags=()),                        # untagged
    bm(3, "2026-03-01T00:00:00Z", tags=("via-reddit",),
       title="Reddit - Dive into anything"),                       # untagged + title
    bm(4, "2026-04-01T00:00:00.5Z", description=""),               # no description
    bm(5, "2026-12-02T00:00:00Z"),                                 # new, otherwise fine
    bm(6, "2026-12-01T00:00:00Z", tags=()),                        # new + untagged
]


class LibraryFake(LinkdingClient):
    def __init__(self, items):
        super().__init__("https://links.example.com", "tk")
        self.items = items

    def _request(self, method, path, body=None, params=None):
        if method == "GET" and path == "/bookmarks/":
            off, lim = (params or {}).get("offset", 0), (params or {}).get("limit", 100)
            return {"count": len(self.items), "results": self.items[off:off + lim]}
        if method == "GET" and path == "/bookmarks/archived/":
            return {"count": 0, "results": []}
        if method == "GET" and path.startswith("/bookmarks/"):
            bid = int(path.strip("/").rsplit("/", 1)[1])
            return next(dict(b) for b in self.items if b["id"] == bid)
        raise AssertionError(f"unexpected request: {method} {path}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
                "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    store = ProposalStore(tmp_path / "p.db")
    store.set_state(NEW_SINCE, "2026-11-30T00:00:00Z")
    fake = LibraryFake([dict(b) for b in LIBRARY])
    return create_server(fake, store), store, fake


async def call(server, tool, **args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool(tool, args)).data


async def test_batch_order_reasons_and_totals(env):
    server, _, _ = env
    out = await call(server, "next_review_batch")
    assert [i["id"] for i in out["items"]] == [6, 5, 4, 3, 2]  # new oldest-first, then backlog newest-first
    reasons = {i["id"]: i["reasons"] for i in out["items"]}
    assert reasons[6] == ["new", "untagged"]
    assert reasons[5] == ["new"]
    assert reasons[3] == ["untagged", "suspect_title"]
    assert reasons[4] == ["no_description"]
    assert out["queue"] == {"total": 5, "new": 2, "untagged": 3,
                            "no_description": 1, "suspect_title": 1}


async def test_new_marked_seen_only_when_shown(env):
    server, store, _ = env
    out = await call(server, "next_review_batch", limit=1)
    assert [i["id"] for i in out["items"]] == [6]
    assert store.get_state(NEW_SINCE) == "2026-12-01T00:00:00Z"
    out = await call(server, "next_review_batch", limit=1)
    assert out["items"][0]["id"] == 5 and "new" in out["items"][0]["reasons"]
    out = await call(server, "next_review_batch")
    assert 5 not in [i["id"] for i in out["items"]]          # fine, and no longer new
    assert out["items"][0] == {**out["items"][0], "id": 6, "reasons": ["untagged"]}


async def test_first_run_treats_existing_bookmarks_as_backlog(tmp_path, monkeypatch):
    monkeypatch.delenv("PROPOSER_TOKEN", raising=False)
    store = ProposalStore(tmp_path / "p.db")
    server = create_server(LibraryFake([dict(b) for b in LIBRARY]), store)
    out = await call(server, "next_review_batch")
    assert out["queue"]["new"] == 0 and store.get_state(NEW_SINCE)


async def test_pending_dismissed_and_rejected_are_excluded(env):
    server, store, fake = env
    store.propose(fake.items[1], {}, "r", tags=["linux"])               # 2: pending
    await call(server, "dismiss_from_queue", match="4", reason="no page text")  # 4: dismissed
    p = store.propose(fake.items[2], {}, "r", tags=["via-reddit", "x"])  # 3: rejected
    with store._db() as conn:
        conn.execute("UPDATE proposals SET status='rejected' WHERE id=?", (p["id"],))
    out = await call(server, "next_review_batch")
    assert {i["id"] for i in out["items"]} == {5, 6}


async def test_changed_bookmark_returns_to_queue(env):
    server, _, fake = env
    await call(server, "dismiss_from_queue", match="4", reason="fine")
    fake.items[3]["date_modified"] = "2026-12-04T00:00:00Z"
    out = await call(server, "next_review_batch")
    assert 4 in [i["id"] for i in out["items"]]


async def test_dismiss_requires_reason(env):
    from fastmcp import Client

    server, _, _ = env
    async with Client(server) as c:
        res = await c.call_tool("dismiss_from_queue", {"match": "4", "reason": " "},
                                raise_on_error=False)
    assert res.is_error
