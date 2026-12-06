"""apply_approval_commands: approving from the Matrix approval room (ADR 0002),
through the MCP tool with a fake approval room and a fake Linkding."""

from datetime import datetime, timedelta, timezone

import pytest

from linkding_mcp.linkding import LinkdingError
from linkding_mcp.matrix import MatrixError, Message
from linkding_mcp.page import Response
from linkding_mcp.proposals import ProposalStore
from linkding_mcp.server import create_server
from test_approvals import StatefulFake, call, call_err, propose, stamp

OWNER = "@owner:example.com"
HERMES = "@hermes:example.com"
MATRIX_ENV = ("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_ACCESS_TOKEN_FILE",
              "MATRIX_APPROVAL_ROOM", "MATRIX_OWNER")
TOOL = "apply_approval_commands"


class FakeRoom:
    """An approval room holding canned messages. Unlike the real reader it
    returns whatever it is given, so the server's own checks are exercised."""

    owner = OWNER

    def __init__(self):
        self.messages, self.error, self._n = [], None, 0

    def say(self, body, sender=OWNER, **ago):
        self._n += 1
        when = datetime.now(timezone.utc) - timedelta(**(ago or {"seconds": 60 - self._n}))
        self.messages.append(Message(f"$e{self._n}", sender, when, body))
        return f"$e{self._n}"

    def owner_messages(self):
        if self.error:
            raise self.error
        return list(self.messages)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "MCP_BASE_URL",
                "PROPOSER_TOKEN", "PROPOSER_TOKEN_FILE", *MATRIX_ENV):
        monkeypatch.delenv(var, raising=False)
    fake, room = StatefulFake(), FakeRoom()
    store = ProposalStore(tmp_path / "p.db")
    return create_server(fake, store, approval_room=room), store, fake, room


async def two_proposals(server):
    p1 = await propose(server, match="1", reason="r", tags="via-reddit, software",
                       title="Ice for macOS")
    p2 = await propose(server, match="2", reason="r", tags="software")
    return p1["id"], p2["id"]


async def test_approve_applies_the_proposal_to_linkding(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    eid = room.say(f"approve {a}")
    out = await call(server, TOOL)
    assert fake.patches == [(1, {"title": "Ice for macOS",
                                 "tag_names": ["via-reddit", "software"]})]
    assert store.get(a)["status"] == "approved" and store.get(b)["status"] == "pending"
    [msg] = out["messages"]
    assert (msg["event_id"], msg["text"], msg["outcome"]) == (eid, f"approve {a}", "applied")
    assert datetime.fromisoformat(msg["sent_at"]).tzinfo is not None
    assert [(r["id"], r["outcome"]) for r in msg["results"]] == [(a, "approved")]
    assert out["post"] == f"#{a} approved: Reddit - Dive into anything"


async def test_several_numbers_hash_form_and_lines(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    c = (await propose(server, match="3", reason="r", description="better"))["id"]
    room.say(f"Approve #{a} {b}\n\napprove #{c} {a}")
    out = await call(server, TOOL)
    assert [bid for bid, _ in fake.patches] == [1, 2, 3]
    assert [r["id"] for r in out["messages"][0]["results"]] == [a, b, c]
    assert out["post"].count("approved") == 3


async def test_a_second_call_applies_nothing(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    room.say(f"approve {a}")
    await call(server, TOOL)
    again = await call(server, TOOL)
    assert again == {"messages": [], "post": "Nothing to apply."}
    assert len(fake.patches) == 1


async def test_processed_messages_survive_a_restart(env, tmp_path):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    room.say(f"approve {a}")
    await call(server, TOOL)
    restarted = create_server(fake, ProposalStore(tmp_path / "p.db"), approval_room=room)
    assert (await call(restarted, TOOL))["messages"] == []
    assert len(fake.patches) == 1


async def test_only_the_owners_messages_count(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {a}", sender=HERMES)
    room.say(f"approve {b}", sender="@OWNER:example.com")
    out = await call(server, TOOL)
    assert out == {"messages": [], "post": "Nothing to apply."}
    assert fake.patches == [] and store.get(a)["status"] == "pending"


async def test_messages_older_than_24_hours_are_ignored(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {a}", hours=24, minutes=1)
    room.say(f"approve {b}", hours=23, minutes=58)
    out = await call(server, TOOL)
    assert [r["id"] for m in out["messages"] for r in m["results"]] == [b]
    assert store.get(a)["status"] == "pending" and [x for x, _ in fake.patches] == [2]


async def test_messages_are_applied_oldest_first(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {b}", minutes=1)
    room.say(f"approve {a}", minutes=5)
    out = await call(server, TOOL)
    assert [m["text"] for m in out["messages"]] == [f"approve {a}", f"approve {b}"]
    assert [bid for bid, _ in fake.patches] == [1, 2]


async def test_unknown_number_refuses_the_whole_message(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {a} 999\napprove {b}")
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "refused" and "no proposal #999" in msg["error"]
    assert "results" not in msg
    assert fake.patches == []
    assert store.get(a)["status"] == store.get(b)["status"] == "pending"
    assert out["post"].startswith("Refused") and "no proposal #999" in out["post"]
    assert "Nothing from this message was applied" in out["post"]
    # reported once, not on every later call
    assert await call(server, TOOL) == {"messages": [], "post": "Nothing to apply."}


async def test_non_pending_number_refuses_the_whole_message(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    await call(server, "reject_proposals", ids=[a], reason="no")
    room.say(f"approve {b} {a}")
    out = await call(server, TOOL)
    assert out["messages"][0]["outcome"] == "refused"
    assert f"#{a} is rejected, not pending" in out["messages"][0]["error"]
    assert fake.patches == [] and store.get(b)["status"] == "pending"


async def test_a_line_that_does_not_parse_refuses_the_whole_message(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {a}\napprove {b} please")
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "refused"
    assert f'line 2 "approve {b} please"' in msg["error"] and '"please"' in msg["error"]
    assert fake.patches == []


async def test_a_refusal_does_not_stop_later_messages(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say("approve 999", minutes=3)
    room.say(f"approve {a}", minutes=2)
    out = await call(server, TOOL)
    assert [m["outcome"] for m in out["messages"]] == ["refused", "applied"]
    assert store.get(a)["status"] == "approved"
    assert len(out["post"].splitlines()) == 2


async def test_stale_proposal_is_reported_not_applied(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    fake.items[1]["date_modified"] = stamp()           # the owner edited it meanwhile
    room.say(f"approve {a} {b}")
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "applied"
    assert [(r["id"], r["outcome"]) for r in msg["results"]] == \
        [(a, "stale"), (b, "approved")]
    assert [bid for bid, _ in fake.patches] == [2]
    assert store.get(a)["status"] == "stale"
    stale_line, approved_line = out["post"].splitlines()
    assert stale_line.startswith(f"#{a} stale, skipped") and "changed" in stale_line
    assert approved_line.startswith(f"#{b} approved")


async def test_chat_is_recorded_and_left_out_of_the_post(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    eid = room.say(f"what is {a} about? reject 2 maybe")
    out = await call(server, TOOL)
    assert [(m["event_id"], m["outcome"]) for m in out["messages"]] == [(eid, "chat")]
    assert out["post"] == "Nothing to apply."
    assert fake.patches == [] and store.message_record(eid)["outcome"] == "chat"
    assert (await call(server, TOOL))["messages"] == []


async def test_nothing_to_apply_in_an_empty_room(env):
    server, *_ = env
    assert await call(server, TOOL) == {"messages": [], "post": "Nothing to apply."}


async def test_matrix_read_failure_is_an_error_and_records_nothing(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    eid = room.say(f"approve {a}")
    room.error = MatrixError("homeserver returned HTTP 502")
    err = await call_err(server, TOOL)
    assert "approval room" in err and "502" in err
    assert fake.patches == [] and store.message_record(eid) is None
    room.error = None                                  # the next call picks it up
    out = await call(server, TOOL)
    assert out["messages"][0]["outcome"] == "applied"
    assert store.message_record(eid)["outcome"] == "applied"


async def test_linkding_failure_is_reported_and_the_proposal_stays_pending(env, monkeypatch):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    room.say(f"approve {a}")

    def down(*args, **kwargs):
        raise LinkdingError("Linkding is down")

    monkeypatch.setattr(fake, "edit_bookmark", down)
    out = await call(server, TOOL)
    assert out["messages"][0]["results"][0]["outcome"] == "error"
    assert "still pending" in out["post"] and "Linkding is down" in out["post"]
    assert store.get(a)["status"] == "pending"


@pytest.mark.parametrize("unset", ["MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN",
                                   "MATRIX_APPROVAL_ROOM", "MATRIX_OWNER", None])
async def test_missing_matrix_settings_is_a_tool_error(env, monkeypatch, tmp_path, unset):
    settings = {"MATRIX_HOMESERVER": "https://matrix.invalid", "MATRIX_ACCESS_TOKEN": "t",
                "MATRIX_APPROVAL_ROOM": "!r:example.com", "MATRIX_OWNER": OWNER}
    for name, value in settings.items():
        if unset and name != unset:
            monkeypatch.setenv(name, value)
    server = create_server(StatefulFake(), ProposalStore(tmp_path / "q.db"))
    err = await call_err(server, TOOL)
    assert "Matrix approvals not configured" in err
    for name in settings:
        assert (name in err) == (unset is None or name == unset)


def test_settings_build_the_reader_with_the_token_from_a_file(env, monkeypatch, tmp_path):
    from linkding_mcp.server import build_approval_room

    assert build_approval_room() is None
    secret = tmp_path / "token"
    secret.write_text("sekrit\n")
    monkeypatch.setenv("MATRIX_HOMESERVER", "https://matrix.invalid/")
    monkeypatch.setenv("MATRIX_ACCESS_TOKEN_FILE", str(secret))
    monkeypatch.setenv("MATRIX_APPROVAL_ROOM", "!r:example.com")
    monkeypatch.setenv("MATRIX_OWNER", OWNER)
    seen = []
    room = build_approval_room()
    room._get = lambda url, headers: (seen.append((url, headers))
                                      or Response(200, b'{"chunk": []}'))
    assert (room.owner, room.room_id) == (OWNER, "!r:example.com")
    assert room.owner_messages() == []
    assert seen[0][0].startswith("https://matrix.invalid/_matrix/client/v3/rooms/%21r")
    assert seen[0][1] == {"Authorization": "Bearer sekrit"}


def test_store_records_each_message_once(tmp_path):
    store = ProposalStore(tmp_path / "p.db")
    assert store.record_message("$a", "refused", "no proposal #9") is True
    assert store.record_message("$a", "applied") is False
    assert store.record_message("$b", "chat") is True
    assert store.processed_messages(["$a", "$b", "$c"]) == {"$a", "$b"}
    assert store.processed_messages([]) == set()
    rec = store.message_record("$a")
    assert (rec["outcome"], rec["error"]) == ("refused", "no proposal #9")
    assert rec["processed_at"] and store.message_record("$c") is None
    with pytest.raises(ValueError):
        store.record_message("$d", "approved")
