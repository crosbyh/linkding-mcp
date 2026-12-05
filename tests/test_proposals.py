import pytest

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalError, ProposalStore, normalize_tags
from linkding_mcp.server import create_server

TAXONOMY = {"software": 5, "macos": 3, "via-reddit": 2, "guides": 1}


def bookmark(**over):
    b = {"id": 7, "url": "https://www.reddit.com/r/macapps/comments/abc/x/",
         "title": "Reddit - Dive into anything", "description": "",
         "tag_names": ["via-reddit"], "date_modified": "2026-11-30T12:00:00Z"}
    return {**b, **over}


@pytest.fixture
def store(tmp_path):
    return ProposalStore(tmp_path / "p.db")


def test_normalize_tags():
    assert normalize_tags(["MacOS", "#software", " macos ", "", "Guides"]) == \
        ["macos", "software", "guides"]


def test_proposal_records_diff_and_new_tags(store):
    p = store.propose(bookmark(), TAXONOMY, "mac app; title was a bot wall",
                      tags=["via-reddit", "software", "macos", "menubar"],
                      title="Ice: a menu bar manager for macOS")
    assert p["status"] == "pending" and p["bookmark"]["id"] == 7
    t = p["changes"]["tags"]
    assert t["added"] == ["software", "macos", "menubar"]
    assert t["removed"] == [] and t["new"] == ["menubar"]
    assert p["changes"]["title"] == {"before": "Reddit - Dive into anything",
                                     "after": "Ice: a menu bar manager for macOS"}
    assert "description" not in p["changes"]
    assert p["base_modified"] == "2026-11-30T12:00:00Z"


def test_new_tag_check_is_case_insensitive(store):
    p = store.propose(bookmark(), {"Software": 1, "via-reddit": 1}, "app",
                      tags=["via-reddit", "software"])
    assert p["changes"]["tags"]["new"] == []


def test_dropped_tags_reported(store):
    p = store.propose(bookmark(tag_names=["via-reddit", "macos", "guides"]), TAXONOMY,
                      "not a guide", tags=["via-reddit", "macos"])
    assert p["changes"]["tags"]["removed"] == ["guides"]


def test_one_pending_proposal_per_bookmark(store):
    first = store.propose(bookmark(), TAXONOMY, "r", tags=["via-reddit", "software"])
    with pytest.raises(ProposalError, match=f"pending proposal #{first['id']}"):
        store.propose(bookmark(), TAXONOMY, "r", tags=["via-reddit", "macos"])
    # other bookmarks are unaffected
    store.propose(bookmark(id=8), TAXONOMY, "r", tags=["software"])
    assert store.pending_bookmark_ids() == {7, 8}


@pytest.mark.parametrize("kwargs", [
    {},                                              # nothing proposed
    {"tags": ["VIA-REDDIT"]},                        # same tags, other case/order
    {"title": "Reddit - Dive into anything"},        # same title
    {"tags": ["via-reddit"], "description": ""},     # blank description
])
def test_no_op_or_blank_is_rejected(store, kwargs):
    with pytest.raises(ProposalError):
        store.propose(bookmark(), TAXONOMY, "r", **kwargs)
    assert store.pending_bookmark_ids() == set()


def test_reason_required(store):
    with pytest.raises(ProposalError, match="reason"):
        store.propose(bookmark(), TAXONOMY, "  ", tags=["software"])


def test_store_survives_restart(tmp_path):
    path = tmp_path / "nested" / "p.db"
    p = ProposalStore(path).propose(bookmark(), TAXONOMY, "r", tags=["software"])
    reopened = ProposalStore(path)
    assert reopened.get(p["id"]) == p
    assert reopened.pending_bookmark_ids() == {7}


class OneBookmarkFake(LinkdingClient):
    def __init__(self):
        super().__init__("https://links.example.com", "tk_test")
        self.writes = []

    def _request(self, method, path, body=None, params=None):
        if method != "GET":
            self.writes.append((method, path))
            raise AssertionError("propose_changes must not write to Linkding")
        if path == "/bookmarks/7/":
            return bookmark()
        if path in ("/bookmarks/", "/bookmarks/archived/"):
            items = [bookmark(tag_names=["software", "macos", "via-reddit"])] if path == "/bookmarks/" else []
            return {"count": len(items), "results": items}
        raise AssertionError(f"unexpected request: {method} {path}")


@pytest.fixture
def mcp(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    fake = OneBookmarkFake()
    return create_server(fake, ProposalStore(tmp_path / "p.db")), fake


async def test_propose_changes_tool(mcp):
    from fastmcp import Client

    server, fake = mcp
    async with Client(server) as c:
        res = await c.call_tool("propose_changes", {
            "match": "7", "reason": "mac app", "tags": "via-reddit, software, menubar"})
        assert res.data["changes"]["tags"]["new"] == ["menubar"]
        err = await c.call_tool("propose_changes",
                                {"match": "7", "reason": "again", "tags": "software"},
                                raise_on_error=False)
    assert err.is_error and "already has pending proposal" in err.content[0].text
    assert fake.writes == []
