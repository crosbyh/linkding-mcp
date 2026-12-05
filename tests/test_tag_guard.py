import pytest

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import create_server, suggest_tags

KNOWN = {"selfhosted", "software", "homeassistant", "homeautomation", "macos", "linux"}


def test_suggest_tags():
    assert suggest_tags("selfhost", KNOWN)[0] == "selfhosted"        # prefix
    assert suggest_tags("homeassitant", KNOWN)[0] == "homeassistant"  # typo
    assert suggest_tags("macOS", KNOWN) == ["macos"]
    assert suggest_tags("quantumbaking", KNOWN) == []


class Fake(LinkdingClient):
    def __init__(self):
        super().__init__("https://links.example.com", "tk")
        self.writes = []

    def _request(self, method, path, body=None, params=None):
        if method == "GET" and path == "/bookmarks/":
            return {"count": 1, "results": [{"id": 1, "url": "https://a.example",
                                             "title": "A", "tag_names": sorted(KNOWN)}]}
        if method == "GET" and path == "/bookmarks/archived/":
            return {"count": 0, "results": []}
        if method == "GET" and path == "/bookmarks/1/":
            return {"id": 1, "url": "https://a.example", "title": "A", "tag_names": []}
        if method == "GET" and path == "/bookmarks/check/":
            return {"bookmark": None, "metadata": {}}
        self.writes.append((method, path, body))
        return {"id": 1, "url": "https://a.example", "title": "A",
                "tag_names": (body or {}).get("tag_names", [])}


@pytest.fixture
def server(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PROPOSER_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    fake = Fake()
    return create_server(fake, ProposalStore(tmp_path / "p.db")), fake


async def call(server, tool, **args):
    from fastmcp import Client

    async with Client(server) as c:
        return await c.call_tool(tool, args, raise_on_error=False)


@pytest.mark.parametrize("tool,args", [
    ("edit_bookmark", {"match": "1"}),
    ("add_bookmark", {"url": "https://new.example"}),
])
async def test_known_tags_pass_unknown_refused_flag_allows(server, tool, args):
    srv, fake = server
    ok = await call(srv, tool, **args, tags="Linux, #macos")
    assert not ok.is_error and len(fake.writes) == 1

    refused = await call(srv, tool, **args, tags="linux, selfhost")
    assert refused.is_error and len(fake.writes) == 1
    msg = refused.content[0].text
    assert "selfhost" in msg and "selfhosted" in msg and "allow_new_tags" in msg

    allowed = await call(srv, tool, **args, tags="linux, selfhost", allow_new_tags=True)
    assert not allowed.is_error and len(fake.writes) == 2


async def test_clearing_tags_is_not_guarded(server):
    srv, fake = server
    res = await call(srv, "edit_bookmark", match="1", tags="")
    assert not res.is_error and fake.writes[-1][2] == {"tag_names": []}
