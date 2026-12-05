import itertools

import pytest

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalError, ProposalStore
from linkding_mcp.server import create_server

_tick = itertools.count(1)


def stamp():
    return f"2026-12-05T10:00:{next(_tick):02d}Z"


class StatefulFake(LinkdingClient):
    """A tiny Linkding: PATCH applies the body and bumps date_modified."""

    def __init__(self):
        super().__init__("https://links.example.com", "tk")
        self.items = {
            1: {"id": 1, "url": "https://a.example", "title": "Reddit - Dive into anything",
                "description": "", "tag_names": ["via-reddit"], "date_modified": stamp()},
            2: {"id": 2, "url": "https://b.example", "title": "B tool", "description": "",
                "tag_names": [], "date_modified": stamp()},
            3: {"id": 3, "url": "https://c.example", "title": "C", "description": "d",
                "tag_names": ["software"], "date_modified": stamp()},
        }
        self.patches = []

    def _request(self, method, path, body=None, params=None):
        if method == "GET" and path in ("/bookmarks/", "/bookmarks/archived/"):
            items = list(self.items.values()) if path == "/bookmarks/" else []
            return {"count": len(items), "results": items}
        if path.startswith("/bookmarks/"):
            bid = int(path.strip("/").rsplit("/", 1)[1])
            if bid not in self.items:
                from linkding_mcp.linkding import NotFoundError
                raise NotFoundError(f"not found: {method} {path}")
            if method == "GET":
                return dict(self.items[bid])
            if method == "PATCH":
                self.patches.append((bid, body))
                self.items[bid] = {**self.items[bid], **body, "date_modified": stamp()}
                return dict(self.items[bid])
        raise AssertionError(f"unexpected request: {method} {path}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
                "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    fake = StatefulFake()
    store = ProposalStore(tmp_path / "p.db")
    return create_server(fake, store), store, fake


async def call(server, tool, **args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool(tool, args)).data


async def call_err(server, tool, **args):
    from fastmcp import Client

    async with Client(server) as c:
        res = await c.call_tool(tool, args, raise_on_error=False)
    assert res.is_error
    return res.content[0].text


async def propose(server, **args):
    return await call(server, "propose_changes", **args)


async def test_approve_applies_only_changed_fields(env):
    server, store, fake = env
    p = await propose(server, match="1", reason="mac app; bot-wall title",
                      tags="via-reddit, software, menubar", title="Ice for macOS")
    out = await call(server, "approve_proposals", ids=[p["id"]])
    assert out["summary"] == {"approved": 1}
    assert fake.patches == [(1, {"title": "Ice for macOS",
                                 "tag_names": ["via-reddit", "software", "menubar"]})]
    assert store.get(p["id"])["status"] == "approved"
    # the approved new tag is now part of the taxonomy
    guide = await call(server, "get_review_guide")
    assert "menubar" in guide["taxonomy"]["tags"]


async def test_stale_and_partial_batch(env):
    server, store, fake = env
    p1 = await propose(server, match="1", reason="r", tags="via-reddit, software")
    p2 = await propose(server, match="2", reason="r", tags="software")
    fake.items[1]["date_modified"] = stamp()           # owner edited it meanwhile
    out = await call(server, "approve_proposals", ids=[p1["id"], p2["id"], 999])
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id[p1["id"]]["status"] == "stale"
    assert by_id[p2["id"]]["status"] == "approved"
    assert by_id[999]["status"] == "error"
    assert [b for b, _ in fake.patches] == [2]
    # approving again is a no-op
    again = await call(server, "approve_proposals", ids=[p2["id"]])
    assert again["results"][0]["status"] == "approved" and len(fake.patches) == 1


async def test_deleted_bookmark_goes_stale(env):
    server, store, fake = env
    p = await propose(server, match="2", reason="r", tags="software")
    del fake.items[2]
    out = await call(server, "approve_proposals", ids=[p["id"]])
    assert out["results"][0]["status"] == "stale"


async def test_revise_then_approve(env):
    server, store, fake = env
    p = await propose(server, match="1", reason="r", tags="via-reddit, softwares",
                      title="Ice for macOS")
    r = await call(server, "revise_proposal", id=p["id"], tags="via-reddit, software",
                   title="")
    assert r["changes"]["tags"]["new"] == [] and "title" not in r["changes"]
    await call(server, "approve_proposals", ids=[p["id"]])
    assert fake.patches == [(1, {"tag_names": ["via-reddit", "software"]})]


async def test_revise_to_nothing_or_after_decision_fails(env):
    server, store, fake = env
    p = await propose(server, match="3", reason="r", description="better")
    assert "changes nothing" in await call_err(server, "revise_proposal", id=p["id"],
                                               description="")
    await call(server, "reject_proposals", ids=[p["id"]], reason="fine as is")
    assert "not pending" in await call_err(server, "revise_proposal", id=p["id"],
                                           title="x")


async def test_reject_tag_cascades_and_sticks(env):
    server, store, fake = env
    only_tag = await propose(server, match="2", reason="r", tags="gizmos")
    mixed = await propose(server, match="1", reason="r", tags="via-reddit, software, gizmos",
                          title="Ice for macOS")
    listing = await call(server, "list_proposals")
    assert listing["new_tags"] == {"gizmos": 2} and listing["total"] == 2

    out = await call(server, "reject_tag", tag="#Gizmos")
    assert out == {"tag": "gizmos", "revised": [mixed["id"]], "rejected": [only_tag["id"]]}
    m = store.get(mixed["id"])
    assert m["changes"]["tags"]["after"] == ["via-reddit", "software"]
    assert m["changes"]["tags"]["new"] == [] and m["status"] == "pending"
    assert store.get(only_tag["id"])["status"] == "rejected"

    assert "rejected these tags" in await call_err(server, "propose_changes", match="3",
                                                   reason="r", tags="software, gizmos")
    guide = await call(server, "get_review_guide")
    assert guide["rejected_tags"] == ["gizmos"]


async def test_reject_tag_keeps_title_only_proposal(env):
    server, store, fake = env
    p = await propose(server, match="1", reason="r", tags="via-reddit, gizmos",
                      title="Ice for macOS")
    await call(server, "reject_tag", tag="gizmos")
    left = store.get(p["id"])
    assert left["status"] == "pending" and set(left["changes"]) == {"title"}


async def test_list_by_status(env):
    server, store, fake = env
    p = await propose(server, match="2", reason="r", tags="software")
    await call(server, "reject_proposals", ids=[p["id"]], reason="nah")
    assert (await call(server, "list_proposals"))["total"] == 0
    rejected = await call(server, "list_proposals", status="rejected")
    assert [x["id"] for x in rejected["proposals"]] == [p["id"]]


def test_store_reject_tag_needs_a_tag(tmp_path):
    with pytest.raises(ProposalError):
        ProposalStore(tmp_path / "p.db").reject_tag(" # ")
