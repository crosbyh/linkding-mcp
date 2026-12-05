import threading
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from linkding_mcp import linkcheck
from linkding_mcp.linkcheck import BLOCKED, FAIL, OK, Check, check_all, verdict
from linkding_mcp.linkding import LinkdingClient
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import create_server

NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def hist(*items):
    """hist(("fail", 10), ("ok", 3)) -> history with checks N days ago, oldest first."""
    return [{"outcome": o, "checked_at": NOW - timedelta(days=d), "status": None,
             "error": None} for o, d in items]


@pytest.mark.parametrize("history,tagged,expected", [
    (hist((FAIL, 8), (FAIL, 0)), False, "add"),
    (hist((FAIL, 7), (FAIL, 0)), False, "add"),              # exactly 7 days
    (hist((FAIL, 3), (FAIL, 0)), False, None),               # too close together
    (hist((FAIL, 0)), False, None),                          # one strike
    (hist((FAIL, 9), (OK, 5), (FAIL, 0)), False, None),      # success resets
    (hist((FAIL, 9), (BLOCKED, 5), (FAIL, 0)), False, "add"),  # blocked ignored
    (hist((BLOCKED, 9), (BLOCKED, 0)), False, None),         # bot walls never count
    (hist((FAIL, 9), (FAIL, 0)), True, None),                # already dead
    (hist((FAIL, 9), (OK, 1), (OK, 0)), True, "remove"),
    (hist((OK, 1), (BLOCKED, 0)), True, None),
    ([], True, None),
])
def test_verdict(history, tagged, expected):
    assert verdict(history, tagged) == expected


def test_check_all_serialises_each_host():
    active, peak, lock = {}, {}, threading.Lock()

    def checker(url):
        host = url.split("/")[2]
        with lock:
            active[host] = active.get(host, 0) + 1
            peak[host] = max(peak.get(host, 0), active[host])
        with lock:
            active[host] -= 1
        return Check(OK, 200)

    urls = {i: f"https://h{i % 3}.example/{i}" for i in range(9)}
    results = check_all(urls, checker, delay=0)
    assert set(results) == set(urls)
    assert all(v == 1 for v in peak.values())


CHALLENGE = b"<html><head><title>Just a moment...</title></head><body>cf_chl_</body></html>"
OUTAGE = b"<html><head><title>503 Service Unavailable</title></head><body>down</body></html>"
PAGE = b"<html><head><title>Real page</title></head><body>hello</body></html>"


@pytest.mark.parametrize("status,body,expected", [
    (200, PAGE, OK),
    (200, CHALLENGE, BLOCKED),       # challenge served with 200 isn't "loads"
    (404, b"", FAIL),
    (410, b"", FAIL),
    (500, b"", FAIL),
    (403, PAGE, BLOCKED),            # refusals never count, whatever the body
    (429, b"", BLOCKED),
    (503, CHALLENGE, BLOCKED),
    (503, b"", BLOCKED),             # bare 503: can't tell, so don't count it
    (503, OUTAGE, FAIL),             # a real outage page counts
])
def test_http_check_classification(monkeypatch, status, body, expected):
    monkeypatch.setattr(linkcheck, "_open", lambda url: (status, body))
    chk = linkcheck.http_check("https://x.example/")
    assert (chk.outcome, chk.status) == (expected, status)


def test_http_check_transport_error(monkeypatch):
    def fake_open(url):
        raise urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(linkcheck, "_open", fake_open)
    chk = linkcheck.http_check("https://gone.example/")
    assert chk.outcome == FAIL and "not known" in chk.error


class Library(LinkdingClient):
    def __init__(self, items):
        super().__init__("https://links.example.com", "tk")
        self.items = items

    def _request(self, method, path, body=None, params=None):
        assert method == "GET", "check_links must not write to Linkding"
        if path == "/bookmarks/":
            return {"count": len(self.items), "results": self.items}
        if path == "/bookmarks/archived/":
            return {"count": 0, "results": []}
        raise AssertionError(path)


def bm(id, tags=("software",)):
    return {"id": id, "url": f"https://site{id}.example/", "title": f"Site {id}",
            "description": "", "tag_names": list(tags),
            "date_modified": "2026-01-01T00:00:00Z"}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PROPOSER_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(linkcheck, "PER_HOST_DELAY", 0)

    def make(items, outcomes):
        store = ProposalStore(tmp_path / "p.db")
        checked = []

        def checker(url):
            checked.append(url)
            return outcomes.get(url, Check(OK, 200))

        server = create_server(Library(items), store, checker=checker)
        return server, store, checked

    return make


async def run(server, **args):
    from fastmcp import Client

    async with Client(server) as c:
        return (await c.call_tool("check_links", args)).data


async def test_second_strike_a_week_later_proposes_dead(setup):
    server, store, _ = setup([bm(1), bm(2)], {
        "https://site1.example/": Check(FAIL, 404),
        "https://site2.example/": Check(BLOCKED, 403)})
    week_ago = datetime.now(timezone.utc) - timedelta(days=8)
    store.record_check(1, FAIL, week_ago, 404)
    store.record_check(2, BLOCKED, week_ago, 403)
    out = await run(server)
    assert (out["checked"], out["ok"], out["fail"], out["blocked"]) == (2, 0, 1, 1)
    assert out["proposed"] == [{"proposal": 1, "id": 1, "action": "add"}]
    p = store.get(1)
    assert p["changes"]["tags"]["after"] == ["software", "dead"]
    assert "404" in p["reason"]
    assert out["failures"] == [{"id": 1, "url": "https://site1.example/",
                                "status": 404, "error": None}]


async def test_first_strike_only_records(setup):
    server, store, _ = setup([bm(1)], {"https://site1.example/": Check(FAIL, None, "DNS")})
    out = await run(server)
    assert out["proposed"] == [] and len(store.check_history(1)) == 1


async def test_dead_bookmark_that_loads_again(setup):
    server, store, _ = setup([bm(1, tags=("software", "dead"))], {})
    store.record_check(1, OK, datetime.now(timezone.utc) - timedelta(days=30), 200)
    out = await run(server)
    assert out["proposed"][0]["action"] == "remove"
    assert store.get(out["proposed"][0]["proposal"])["changes"]["tags"]["after"] == \
        ["software"]


async def test_least_recently_checked_first(setup):
    server, store, checked = setup([bm(1), bm(2), bm(3)], {})
    store.record_check(1, OK, datetime.now(timezone.utc) - timedelta(days=1))
    store.record_check(3, OK, datetime.now(timezone.utc) - timedelta(days=5))
    await run(server, limit=2)
    assert checked == ["https://site2.example/", "https://site3.example/"]


async def test_pending_proposal_is_left_alone(setup):
    server, store, _ = setup([bm(1)], {"https://site1.example/": Check(FAIL, 404)})
    store.propose(bm(1), {"software": 1}, "r", tags=["software", "linux"])
    store.record_check(1, FAIL, datetime.now(timezone.utc) - timedelta(days=8), 404)
    out = await run(server)
    assert out["proposed"] == [] and out["fail"] == 1
