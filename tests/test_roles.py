"""Proposer/approver roles (docs/adr/0001), checked over real HTTP."""

import socket
import threading
import time

import pytest
import uvicorn

from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import (
    PROPOSER, PROPOSER_CLIENT_ID, ProposerTokenVerifier, _access_check, build_auth,
    create_server, is_proposer,
)

TOKEN = "p" * 40
PROPOSER_TOOLS = {"list_bookmarks", "get_bookmark", "check_url", "list_tags",
                  "list_snapshots", "get_review_guide", "propose_changes",
                  "next_review_batch", "dismiss_from_queue", "fetch_page_info",
                  "check_links", "pending_digest", "apply_approval_commands"}
AUTH_ENV = ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
            "ALLOWED_GITHUB_USERS", "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE")


class Tok:
    def __init__(self, client_id="some-client", claims=None):
        self.client_id, self.claims, self.scopes = client_id, claims or {}, []


class Ctx:
    def __init__(self, token, tags=()):
        self.token = token
        self.component = type("Tool", (), {"tags": set(tags)})()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in AUTH_ENV:
        monkeypatch.delenv(var, raising=False)


async def test_verifier_accepts_only_its_token():
    v = ProposerTokenVerifier(TOKEN)
    tok = await v.verify_token(TOKEN)
    assert tok is not None and is_proposer(tok)
    assert await v.verify_token(TOKEN + "x") is None
    assert await v.verify_token("") is None


def test_access_check_roles():
    check = _access_check({"crosbyh"})
    proposer = Tok(PROPOSER_CLIENT_ID, {"role": PROPOSER})
    approver = Tok(claims={"login": "CrosbyH"})
    assert check(Ctx(proposer, tags={PROPOSER}))
    assert not check(Ctx(proposer))                       # untagged = approver-only
    assert check(Ctx(approver)) and check(Ctx(approver, tags={PROPOSER}))
    assert not check(Ctx(Tok(claims={"login": "mallory"}), tags={PROPOSER}))
    # a GitHub token claiming the role but with another client_id is not a proposer
    assert not check(Ctx(Tok(claims={"role": PROPOSER}), tags={PROPOSER}))


def test_build_auth_modes(monkeypatch):
    from fastmcp.server.auth import MultiAuth

    assert build_auth() == (None, [])
    monkeypatch.setenv("PROPOSER_TOKEN", TOKEN)
    auth, mw = build_auth()
    assert isinstance(auth, ProposerTokenVerifier) and len(mw) == 1
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    monkeypatch.setenv("MCP_BASE_URL", "https://mcp.example.com")
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "crosbyh")
    auth, _ = build_auth()
    assert isinstance(auth, MultiAuth)
    monkeypatch.delenv("PROPOSER_TOKEN")
    auth, _ = build_auth()
    assert not isinstance(auth, MultiAuth)                # GitHub only, as before


def test_short_token_rejected(monkeypatch):
    monkeypatch.setenv("PROPOSER_TOKEN", "short")
    with pytest.raises(SystemExit):
        build_auth()


def test_every_tool_is_classified():
    """Guards against a tool being tagged proposer by accident: the proposer
    set here must be changed deliberately alongside the code."""
    import asyncio

    server = create_server(LinkdingClient("https://links.example.com", "tk"),
                           ProposalStore(":memory:"))
    tools = asyncio.run(server.list_tools())
    assert {t.name for t in tools if PROPOSER in t.tags} == PROPOSER_TOOLS


class NoWritesFake(LinkdingClient):
    def __init__(self):
        super().__init__("https://links.example.com", "tk")
        self.writes = []

    def _request(self, method, path, body=None, params=None):
        if method != "GET":
            self.writes.append((method, path))
            return {}
        return {"count": 0, "results": []}


@pytest.fixture(params=["proposer-only", "github+proposer"])
def http_server(request, monkeypatch, tmp_path):
    """The real app on a random localhost port, in proposer-only auth mode and
    in production's mode (GitHub OAuth for the approver + proposer token)."""
    monkeypatch.setenv("PROPOSER_TOKEN", TOKEN)
    if request.param == "github+proposer":
        monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
        monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
        monkeypatch.setenv("MCP_BASE_URL", "https://mcp.example.com")
        monkeypatch.setenv("ALLOWED_GITHUB_USERS", "crosbyh")
        monkeypatch.setenv("FASTMCP_HOME", str(tmp_path))
    fake = NoWritesFake()
    app = create_server(fake, ProposalStore(tmp_path / "p.db")).http_app(path="/mcp")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "server didn't start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp", fake
    server.should_exit = True
    thread.join(5)


async def test_proposer_over_http_sees_and_calls_only_its_tools(http_server):
    from fastmcp import Client

    url, fake = http_server
    async with Client(url, auth=TOKEN) as c:
        names = {t.name for t in await c.list_tools()}
        assert names == PROPOSER_TOOLS
        res = await c.call_tool("list_bookmarks", {})
        assert res.data["total"] == 0
        err = await c.call_tool("edit_bookmark", {"match": "1", "tags": "x"},
                                raise_on_error=False)
        assert err.is_error
    assert fake.writes == []


async def test_wrong_or_missing_token_is_refused(http_server):
    import httpx

    url, _ = http_server
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient() as h:
        r = await h.post(url, json=body, headers=headers)
        assert r.status_code == 401
        r = await h.post(url, json=body,
                         headers={**headers, "Authorization": "Bearer " + "q" * 40})
        assert r.status_code == 401
