import pytest

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.server import _access_check, create_server


class DummyToken:
    def __init__(self, login):
        self.claims = {"login": login}


class Ctx:
    def __init__(self, token, tags=()):
        self.token = token
        self.component = type("Tool", (), {"tags": set(tags)})()


def test_allowlist_check():
    check = _access_check({"crosbyh"})
    assert check(Ctx(DummyToken("crosbyh")))
    assert not check(Ctx(DummyToken("mallory")))
    assert not check(Ctx(None))


@pytest.fixture
def server(monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
                "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    return create_server(LinkdingClient("https://links.example.com", "tk_test"))


async def test_tools_registered(server):
    from fastmcp import Client

    async with Client(server) as client:
        tools = {t.name for t in await client.list_tools()}
    assert tools == {
        "list_bookmarks", "get_bookmark", "check_url", "add_bookmark",
        "edit_bookmark", "archive_bookmark", "unarchive_bookmark",
        "delete_bookmark", "list_tags", "list_snapshots", "get_review_guide",
        "propose_changes", "next_review_batch", "dismiss_from_queue",
        "list_proposals", "approve_proposals", "revise_proposal", "reject_proposals",
        "reject_tag", "fetch_page_info", "check_links", "pending_digest",
        "apply_approval_commands",
    }


async def test_delete_requires_confirm(server, monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    def fake_get_bookmark(self, match):
        return {"id": 7, "url": "https://old.example.com", "title": "Old page",
                "description": None, "notes": None, "tags": [], "unread": False,
                "shared": False, "archived": False, "archive_url": None,
                "added": "2026-01-01"}

    monkeypatch.setattr(LinkdingClient, "get_bookmark", fake_get_bookmark)
    async with Client(server) as client:
        with pytest.raises(ToolError, match="confirm"):
            await client.call_tool("delete_bookmark", {"match": "old"})


async def test_list_limit_validated(server):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    async with Client(server) as client:
        with pytest.raises(ToolError, match="limit"):
            await client.call_tool("list_bookmarks", {"limit": 0})
