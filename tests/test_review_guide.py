import pytest

from linkding_mcp.linkding import LinkdingClient, load_tagging_rules
from linkding_mcp.server import create_server

ACTIVE = [
    {"id": 1, "url": "https://a.example", "title": "A", "tag_names": ["software", "macos"]},
    {"id": 2, "url": "https://b.example", "title": "B", "tag_names": ["software"]},
    {"id": 3, "url": "https://c.example", "title": "C", "tag_names": []},
]
ARCHIVED = [
    {"id": 4, "url": "https://d.example", "title": "D", "tag_names": ["dead", "Software-Old"]},
]


class TaxonomyFake(LinkdingClient):
    """Pages bookmarks honouring limit/offset; /tags/ includes an orphan."""

    def __init__(self):
        super().__init__("https://links.example.com", "tk_test")
        self.calls = []

    def _request(self, method, path, body=None, params=None):
        self.calls.append((method, path))
        params = params or {}
        source = {"/bookmarks/": ACTIVE, "/bookmarks/archived/": ARCHIVED}.get(path)
        if method == "GET" and source is not None:
            # cap pages at 2 like a server enforcing a max limit, to force paging
            off, lim = params.get("offset", 0), min(params.get("limit", 100), 2)
            return {"count": len(source), "results": source[off:off + lim]}
        if method == "GET" and path == "/tags/":
            names = ["software", "macos", "dead", "Software-Old", "orphan"]
            return {"count": len(names), "results": [{"name": n} for n in names]}
        if method == "GET" and path == "/bookmarks/1/":
            return dict(ACTIVE[0])
        if method == "PATCH":
            return {**ACTIVE[0], **body}
        raise AssertionError(f"unexpected request: {method} {path}")

    def bookmark_reads(self):
        return [c for c in self.calls if c[1] in ("/bookmarks/", "/bookmarks/archived/")]


@pytest.fixture
def client():
    return TaxonomyFake()


def test_taxonomy_counts_active_and_archived_across_pages(client):
    assert client.taxonomy() == {"software": 2, "macos": 1, "dead": 1, "Software-Old": 1}
    assert len(client.bookmark_reads()) == 3  # two active pages + one archived


def test_taxonomy_excludes_orphaned_tags(client):
    assert "orphan" not in client.taxonomy()
    assert "orphan" in client.list_tags()["tags"]


def test_taxonomy_is_cached(client):
    client.taxonomy()
    n = len(client.bookmark_reads())
    client.taxonomy()
    assert len(client.bookmark_reads()) == n


def test_taxonomy_refreshes_after_expiry(client):
    client.taxonomy()
    n = len(client.bookmark_reads())
    client.taxonomy(max_age=0)
    assert len(client.bookmark_reads()) == 2 * n


def test_write_invalidates_taxonomy(client):
    client.taxonomy()
    n = len(client.bookmark_reads())
    client.edit_bookmark("1", tags="software,newtag")
    client.taxonomy()
    assert len(client.bookmark_reads()) == 2 * n


def test_rules_load_from_installed_package():
    rules = load_tagging_rules()
    assert rules.startswith("# Bookmark review rules")
    assert "via-reddit" in rules


async def test_get_review_guide_tool(client, monkeypatch):
    from fastmcp import Client

    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    async with Client(create_server(client)) as mcp:
        res = await mcp.call_tool("get_review_guide", {})
    data = res.data
    assert data["rules"] == load_tagging_rules()
    assert data["taxonomy"]["count"] == 4
    # sorted case-insensitively by name
    assert list(data["taxonomy"]["tags"]) == ["dead", "macos", "software", "Software-Old"]
    assert data["taxonomy"]["tags"]["software"] == 2
