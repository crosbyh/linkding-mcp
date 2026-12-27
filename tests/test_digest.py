import markdown
import pytest

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import create_server

HINT = "Reply: approve all · approve 41 42 · reject 43 reason · no tag gizmos · 42 tags: a, b"


class Fake(LinkdingClient):
    """Read-only Linkding with a fixed set of bookmarks."""

    def __init__(self, n=6):
        super().__init__("https://links.example.com", "tk")
        self.items = {
            i: {"id": i, "url": f"https://{i}.example", "title": f"Page {i}",
                "description": "", "tag_names": ["misc"],
                "date_modified": "2026-12-01T00:00:00Z"}
            for i in range(1, n + 1)
        }
        self.items[1]["title"] = "Just a moment..."
        self.items[2]["tag_names"] = ["software"]

    def _request(self, method, path, body=None, params=None):
        if method == "GET" and path in ("/bookmarks/", "/bookmarks/archived/"):
            items = list(self.items.values()) if path == "/bookmarks/" else []
            return {"count": len(items), "results": items}
        if method == "GET" and path.startswith("/bookmarks/"):
            return dict(self.items[int(path.strip("/").rsplit("/", 1)[1])])
        raise AssertionError(f"unexpected request: {method} {path}")


@pytest.fixture
def server(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
                "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    return create_server(Fake(), ProposalStore(tmp_path / "p.db"))


async def call(server, tool, **args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool(tool, args, raise_on_error=False))


async def digest(server, **args) -> str:
    res = await call(server, "pending_digest", **args)
    assert not res.is_error, res.content[0].text
    return res.data


async def propose(server, **args) -> int:
    res = await call(server, "propose_changes", **args)
    assert not res.is_error, res.content[0].text
    return res.data["id"]


async def test_nothing_pending_is_one_line(server):
    assert await digest(server) == "No pending proposals."


async def test_lists_every_pending_proposal_new_tags_first(server):
    title = await propose(server, match="1", reason="bot wall", title="Real title")
    tags = await propose(server, match="2", reason="r", tags="software, homelab-x")
    desc = await propose(server, match="3", reason="r", tags="software",
                         description="A tool.")
    gizmo = await propose(server, match="4", reason="r", tags="gizmos, misc")
    # Markdown for Matrix: list items with bold numbers (text starting "#41" would
    # render as a heading) and blank lines between the head, the list and the hint.
    assert await digest(server) == "\n".join([
        "4 pending proposals. New tags: gizmos (1), homelab-x (1).",
        "",
        f"- **#{gizmo}** Page 4: +gizmos (new)",
        f"- **#{tags}** Page 2: +homelab-x (new)",
        f"- **#{desc}** Page 3: +software -misc · +description",
        f'- **#{title}** Just a moment...: "Just a moment..." → "Real title"',
        "",
        HINT,
    ])


async def test_covers_older_proposals_and_caps_at_limit_with_total(server):
    ids = [await propose(server, match=str(i), reason="r", tags="software")
           for i in (3, 4, 5, 6)]
    out = (await digest(server, limit=2)).splitlines()
    assert out[0] == "4 pending proposals, newest 2 shown."
    assert out[2].startswith(f"- **#{ids[3]}** ") and out[3].startswith(f"- **#{ids[2]}** ")
    assert out[4:] == ["", HINT]


async def test_decided_proposals_drop_out(server):
    pid = await propose(server, match="3", reason="r", tags="software")
    res = await call(server, "reject_proposals", ids=[pid])
    assert not res.is_error
    assert await digest(server) == "No pending proposals."


async def test_changed_description_and_long_titles_stay_compact(server, tmp_path):
    fake = Fake()
    fake.items[3]["description"] = "old"
    fake.items[3]["title"] = "x" * 100
    srv = create_server(fake, ProposalStore(tmp_path / "q.db"))
    pid = await propose(srv, match="3", reason="r", description="better")
    line = (await digest(srv)).splitlines()[2]
    assert line == f"- **#{pid}** {'x' * 59}…: ~description"


@pytest.mark.parametrize("limit", [0, 101])
async def test_limit_is_validated(server, limit):
    res = await call(server, "pending_digest", limit=limit)
    assert res.is_error and "limit must be 1-100" in res.content[0].text


async def test_digest_renders_without_headings(server):
    """Python-Markdown, which Hermes uses, makes "#41" a heading even in a list."""
    pid = await propose(server, match="3", reason="r", tags="software")
    html = markdown.markdown(await digest(server), extensions=["nl2br", "sane_lists"])
    assert "<h1>" not in html and f"<li><strong>#{pid}</strong> " in html
