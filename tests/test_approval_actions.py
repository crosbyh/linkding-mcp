"""Approval actions called directly, without an MCP tool (the Matrix path, #30)."""

import pytest

from linkding_mcp.approvals import Approvals
from linkding_mcp.proposals import ProposalStore

from test_approvals import StatefulFake, stamp


@pytest.fixture
def actions(tmp_path):
    fake = StatefulFake()
    store = ProposalStore(tmp_path / "p.db")
    taxonomy = {"software": 1, "via-reddit": 1}
    return Approvals(fake, store), store, fake, taxonomy


def test_approve_reports_each_outcome(actions):
    approvals, store, fake, tax = actions
    ok = store.propose(fake.items[2], tax, "r", tags=["software"])
    stale = store.propose(fake.items[1], tax, "r", title="Ice for macOS")
    done = store.propose(fake.items[3], tax, "r", description="better")
    store.decide(done["id"], "rejected")
    fake.items[1]["date_modified"] = stamp()

    out = {r.id: r for r in approvals.approve([ok["id"], stale["id"], done["id"], 999])}

    assert (out[ok["id"]].outcome, out[ok["id"]].bookmark["tags"]) == ("approved", ["software"])
    assert out[stale["id"]].outcome == "stale"
    assert (out[done["id"]].outcome, out[done["id"]].status) == ("not_pending", "rejected")
    assert out[999].outcome == "not_found"
    assert fake.patches == [(2, {"tag_names": ["software"]})]


def test_approve_can_clear_all_tags(actions):
    approvals, store, fake, tax = actions
    p = store.propose(fake.items[3], tax, "wrong tag", tags=[])
    [r] = approvals.approve([p["id"]])
    assert r.outcome == "approved" and fake.patches == [(3, {"tag_names": []})]


def test_reject_reports_each_outcome(actions):
    approvals, store, fake, tax = actions
    p = store.propose(fake.items[2], tax, "r", tags=["software"])
    out = approvals.reject([p["id"], p["id"], 999], "not a guide")
    assert [r.outcome for r in out] == ["rejected", "not_pending", "not_found"]
    assert out[1].status == "rejected"
    assert fake.patches == []
