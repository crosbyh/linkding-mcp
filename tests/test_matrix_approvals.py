"""apply_approval_commands: approving from the Matrix approval room (ADR 0002),
through the MCP tool with a fake approval room and a fake Linkding."""

import re
from datetime import datetime, timedelta, timezone

import markdown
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
              "MATRIX_APPROVAL_ROOM", "MATRIX_APPROVAL_ROOM_FILE", "MATRIX_OWNER")
TOOL = "apply_approval_commands"


def plain(post: str) -> str:
    """The post without its Markdown: list markers and bold proposal numbers."""
    return re.sub(r"^- (?:\*\*(#\d+)\*\*)?", r"\1", post, flags=re.M)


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
    assert plain(out["post"]) == f"#{a} approved: Reddit - Dive into anything"


async def test_several_numbers_hash_form_and_lines(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    c = (await propose(server, match="3", reason="r", description="better"))["id"]
    room.say(f"Approve #{a} {b}\n\napprove #{c} {a}")
    out = await call(server, TOOL)
    assert [bid for bid, _ in fake.patches] == [1, 2, 3]
    assert [r["id"] for r in out["messages"][0]["results"]] == [a, b, c]
    assert plain(out["post"]).count("approved") == 3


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
    assert plain(out["post"]).startswith("Refused") and "no proposal #999" in plain(out["post"])
    assert "Nothing from this message was applied" in plain(out["post"])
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
    assert len(plain(out["post"]).splitlines()) == 2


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
    stale_line, approved_line = plain(out["post"]).splitlines()
    assert stale_line.startswith(f"#{a} stale, skipped") and "changed" in stale_line
    assert approved_line.startswith(f"#{b} approved")


async def test_chat_is_recorded_and_left_out_of_the_post(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    eid = room.say(f"what is {a} about? reject 2 maybe")
    out = await call(server, TOOL)
    assert [(m["event_id"], m["outcome"]) for m in out["messages"]] == [(eid, "chat")]
    assert plain(out["post"]) == "Nothing to apply."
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
    assert "still pending" in plain(out["post"]) and "Linkding is down" in plain(out["post"])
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


# -- the rest of the grammar (#31) --

def made(monkeypatch, **ago):
    """Proposals created from now on are stamped this long ago."""
    when = (datetime.now(timezone.utc) - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr("linkding_mcp.proposals._now", lambda: when)


async def three_proposals(server):
    a, b = await two_proposals(server)
    c = (await propose(server, match="3", reason="r", description="better"))["id"]
    return a, b, c


def nothing_written(store, fake, *ids):
    return fake.patches == [] and all(store.get(i)["status"] == "pending" for i in ids)


async def refused(server, store, eid):
    """The one message of this call was refused; returns its error."""
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "refused" and "results" not in msg
    assert plain(out["post"]).startswith("Refused") and msg["error"] in plain(out["post"])
    assert store.message_record(eid)["outcome"] == "refused"
    assert await call(server, TOOL) == {"messages": [], "post": "Nothing to apply."}
    return msg["error"]


async def test_approve_all_approves_everything_pending(env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    a, b, c = await three_proposals(server)
    room.say("Approve ALL")
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "applied"
    assert [(r["id"], r["outcome"]) for r in msg["results"]] == \
        [(a, "approved"), (b, "approved"), (c, "approved")]
    assert [bid for bid, _ in fake.patches] == [1, 2, 3]
    assert plain(out["post"]).splitlines() == [
        f"#{a} approved: Reddit - Dive into anything", f"#{b} approved: B tool",
        f"#{c} approved: C"]


async def test_approve_all_never_covers_a_proposal_created_after_the_message(
        env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    before = (await propose(server, match="1", reason="r", title="Ice for macOS"))["id"]
    made(monkeypatch, minutes=29)
    after = (await propose(server, match="2", reason="r", tags="software"))["id"]
    made(monkeypatch, minutes=30)                      # the very second it was sent
    same_second = (await propose(server, match="3", reason="r", description="x"))["id"]
    room.say("approve all", minutes=30)
    out = await call(server, TOOL)
    assert [bid for bid, _ in fake.patches] == [1]
    assert store.get(before)["status"] == "approved"
    assert store.get(after)["status"] == store.get(same_second)["status"] == "pending"
    assert out["messages"][0]["results"][-1] == {"outcome": "left_pending",
                                                 "ids": [after, same_second]}
    assert plain(out["post"]).splitlines() == [
        f"#{before} approved: Reddit - Dive into anything",
        f"#{after} #{same_second} left pending: created after your message"]


async def test_approve_all_with_nothing_pending_is_a_normal_result(env):
    server, store, fake, room = env
    eid = room.say("approve all")
    out = await call(server, TOOL)
    [msg] = out["messages"]
    assert msg["outcome"] == "applied" and msg["results"] == [{"outcome": "nothing_pending"}]
    assert plain(out["post"]) == "approve all: nothing was pending before your message"
    assert store.message_record(eid)["outcome"] == "applied"
    assert (await call(server, TOOL))["messages"] == []


async def test_approve_all_leaves_out_what_the_message_rejects(env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    a, b, c = await three_proposals(server)
    room.say(f"approve all\nreject {b}")
    await call(server, TOOL)
    assert [store.get(i)["status"] for i in (a, b, c)] == \
        ["approved", "rejected", "approved"]
    assert [bid for bid, _ in fake.patches] == [1, 3]


async def test_reject_with_a_reason(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"reject {b} not a guide")
    out = await call(server, TOOL)
    assert out["messages"][0]["results"] == [
        {"id": b, "outcome": "rejected", "title": "B tool", "reason": "not a guide"}]
    assert plain(out["post"]) == f"#{b} rejected (not a guide): B tool"
    assert store.get(b)["status"] == "rejected" and nothing_written(store, fake, a)
    listed = await call(server, "list_proposals", status="rejected")
    assert [p["id"] for p in listed["proposals"]] == [b]


async def test_reject_several_without_a_reason(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"REJECT #{a} {b}")
    out = await call(server, TOOL)
    assert store.get(a)["status"] == store.get(b)["status"] == "rejected"
    assert fake.patches == []
    assert plain(out["post"]).splitlines() == [f"#{a} rejected: Reddit - Dive into anything",
                                        f"#{b} rejected: B tool"]


async def test_no_tag_bans_the_tag_everywhere(env):
    server, store, fake, room = env
    only_tag = (await propose(server, match="2", reason="r", tags="gizmos"))["id"]
    mixed = (await propose(server, match="1", reason="r", title="Ice for macOS",
                           tags="via-reddit, software, gizmos"))["id"]
    room.say("No Tag #Gizmos")
    out = await call(server, TOOL)
    assert out["messages"][0]["results"] == [
        {"outcome": "tag_banned", "tag": "gizmos", "revised": [mixed],
         "rejected": [only_tag]}]
    assert plain(out["post"]) == f"tag gizmos banned: revised #{mixed}, rejected #{only_tag}"
    assert store.get(only_tag)["status"] == "rejected"
    left = store.get(mixed)
    assert left["status"] == "pending"
    assert left["changes"]["tags"]["after"] == ["via-reddit", "software"]
    assert fake.patches == []
    assert "rejected these tags" in await call_err(
        server, "propose_changes", match="3", reason="r", tags="software, gizmos")


async def test_no_tag_that_nothing_uses(env):
    server, store, fake, room = env
    room.say("no tag gizmos")
    out = await call(server, TOOL)
    assert plain(out["post"]) == "tag gizmos banned: no pending proposal used it"
    assert (await call(server, "get_review_guide"))["rejected_tags"] == ["gizmos"]


async def test_revising_tags_writes_the_revised_tags_to_linkding(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"{a} tags: via-reddit, Homelab")
    out = await call(server, TOOL)
    assert fake.patches == [(1, {"title": "Ice for macOS",
                                 "tag_names": ["via-reddit", "homelab"]})]
    assert out["messages"][0]["results"] == [
        {"id": a, "outcome": "approved", "title": "Reddit - Dive into anything",
         "revised": ["tags"]}]
    assert plain(out["post"]) == f"#{a} revised, approved: Reddit - Dive into anything"
    assert store.get(a)["status"] == "approved" and store.get(b)["status"] == "pending"


async def test_revision_lines_for_one_proposal_combine(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"#{a} title: Ice: a menu bar manager\n{a} TAGS: via-reddit, macos\n"
             f"#{a} Description: Hides menu bar icons.\napprove {a}")
    out = await call(server, TOOL)
    assert fake.patches == [(1, {"title": "Ice: a menu bar manager",
                                 "description": "Hides menu bar icons.",
                                 "tag_names": ["via-reddit", "macos"]})]
    [result] = out["messages"][0]["results"]
    assert result["revised"] == ["description", "tags", "title"]
    assert plain(out["post"]).count("\n") == 0


async def test_an_empty_title_keeps_the_bookmarks_title(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    room.say(f"{a} title:")
    await call(server, TOOL)
    assert fake.patches == [(1, {"tag_names": ["via-reddit", "software"]})]


async def test_a_revision_that_revise_would_refuse_refuses_the_message(env):
    server, store, fake, room = env
    a, b, c = await three_proposals(server)
    await call(server, "reject_tag", tag="gizmos")
    for body, why in ((f"approve {a}\n{c} description:", "changes nothing"),
                      (f"{b} title: Better\n{a} tags: software, gizmos",
                       "rejected these tags")):
        error = await refused(server, store, room.say(body))
        assert why in error and 'line 2 "' in error
    assert nothing_written(store, fake, a, b, c)
    assert "title" not in store.get(b)["changes"]      # the valid revision wasn't kept


async def test_a_mixed_message_is_applied_whole(env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    a = (await propose(server, match="1", reason="r", title="Ice for macOS",
                       tags="via-reddit, software, gizmos"))["id"]
    b = (await propose(server, match="2", reason="r", tags="gizmos"))["id"]
    c = (await propose(server, match="3", reason="r", description="better"))["id"]
    fake.items[4] = {"id": 4, "url": "https://d.example", "title": "D", "description": "",
                     "tag_names": [], "date_modified": stamp()}
    d = (await propose(server, match="4", reason="r", tags="software"))["id"]
    room.say(f"reject {c} fine as it is\n\nno tag gizmos\n#{d} tags: software, linux\n"
             f"{d} title: D for Linux\nAPPROVE all")
    out = await call(server, TOOL)
    assert [store.get(i)["status"] for i in (a, b, c, d)] == \
        ["approved", "rejected", "rejected", "approved"]
    assert fake.patches == [
        (4, {"title": "D for Linux", "tag_names": ["software", "linux"]}),
        (1, {"title": "Ice for macOS", "tag_names": ["via-reddit", "software"]})]
    assert plain(out["post"]).splitlines() == [
        f"#{c} rejected (fine as it is): C",
        f"tag gizmos banned: revised #{a}, rejected #{b}",
        f"#{d} revised, approved: D",
        f"#{a} approved: Reddit - Dive into anything"]


@pytest.mark.parametrize("body,line,why", [
    ("reject {a} bad\n{b} tags homelab\napprove {c}", 2, "not a command"),
    ("approve {a}\nreject\napprove {c}", 2, "at least one proposal number"),
    ("no tag gizmos\n{b} tags: one two", 2, "separate tags with commas"),
    ("{a} title: T\napprove everything", 2, '"everything" is not a proposal number'),
    ("approve of this?", 1, '"of" is not a proposal number'),
    ("reject {a} bad\nreject 999", 2, "no proposal #999"),
    ("{a} title: T\n999 tags: x", 2, "no proposal #999"),
    ("approve {a} {b}\nreject {b}", 2, "#{b} is approved on line 1"),
    ("reject {b}\n\napprove {a} {b}", 3, "#{b} is rejected on line 1"),
    ("reject {b} bad\n{b} title: T", 2, "#{b} is rejected on line 1"),
    ("{b} title: T\nreject {a} {b}", 2, "#{b} is approved on line 1"),
    ("{a} title: One\napprove {b}\n{a} title: Two", 3, "title is already given on line 1"),
    ("reject {a} bad\nreject {a} {b} worse", 2, "different reason"),
    ("no tag gizmos\n{a} tags: software, gizmos", 2, "line 1 bans the tag gizmos"),
    ("approve {gizmo}\nno tag gizmos", 1, "would change nothing once gizmos is banned"),
])
async def test_a_bad_or_contradictory_line_refuses_the_message_and_writes_nothing(
        env, body, line, why):
    server, store, fake, room = env
    a, b, c = await three_proposals(server)
    fake.items[4] = {"id": 4, "url": "https://d.example", "title": "D", "description": "",
                     "tag_names": [], "date_modified": stamp()}
    gizmo = (await propose(server, match="4", reason="r", tags="gizmos"))["id"]
    ids = {"a": a, "b": b, "c": c, "gizmo": gizmo}
    error = await refused(server, store, room.say(body.format(**ids)))
    assert error.startswith(f'line {line} "') and why.format(**ids) in error
    assert nothing_written(store, fake, a, b, c, gizmo)
    assert (await call(server, "get_review_guide"))["rejected_tags"] == []
    assert "title" in store.get(a)["changes"] and "title" not in store.get(b)["changes"]


async def test_rejecting_a_non_pending_proposal_refuses_the_message(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    await call(server, "approve_proposals", ids=[a])
    error = await refused(server, store, room.say(f"reject {b}\nreject {a} oops"))
    assert f"#{a} is approved, not pending" in error
    assert store.get(b)["status"] == "pending"


async def test_a_ban_strips_the_tag_from_a_proposal_the_message_revises(env):
    server, store, fake, room = env
    a = (await propose(server, match="1", reason="r",
                       tags="via-reddit, software, gizmos"))["id"]
    room.say(f"{a} title: Ice for macOS\nno tag gizmos")
    out = await call(server, TOOL)
    assert fake.patches == [(1, {"title": "Ice for macOS",
                                 "tag_names": ["via-reddit", "software"]})]
    assert plain(out["post"]).splitlines() == [
        "tag gizmos banned: no pending proposal used it",
        f"#{a} revised, approved: Reddit - Dive into anything"]


async def test_the_same_approval_twice_in_a_message_is_fine(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"reject {b} no\nreject {b} no\napprove {a}\n{a} title: T\napprove {a}")
    out = await call(server, TOOL)
    assert [(r["id"], r["outcome"]) for r in out["messages"][0]["results"]] == \
        [(b, "rejected"), (a, "approved")]
    assert len(fake.patches) == 1


@pytest.mark.parametrize("body", ["no thanks", "42 is my favourite number", "no",
                                  "rejected, sorry", "#1 looks wrong"])
async def test_chat_that_looks_a_bit_like_a_command_is_skipped_silently(env, body):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    eid = room.say(body)
    out = await call(server, TOOL)
    assert [(m["event_id"], m["outcome"]) for m in out["messages"]] == [(eid, "chat")]
    assert "error" not in out["messages"][0] and plain(out["post"]) == "Nothing to apply."
    assert nothing_written(store, fake, a, b)
    assert await call(server, TOOL) == {"messages": [], "post": "Nothing to apply."}


async def test_a_stale_revised_proposal_is_reported_not_applied(env):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    fake.items[1]["date_modified"] = stamp()
    room.say(f"{a} title: Ice")
    out = await call(server, TOOL)
    assert fake.patches == [] and store.get(a)["status"] == "stale"
    assert plain(out["post"]).startswith(f"#{a} stale, skipped")


async def test_linkding_down_while_checking_a_revision_refuses_the_message(
        env, monkeypatch):
    server, store, fake, room = env
    a, _ = await two_proposals(server)
    eid = room.say(f"{a} tags: via-reddit, homelab")

    def down(*args, **kwargs):
        raise LinkdingError("Linkding is down")

    monkeypatch.setattr(fake, "taxonomy", down)
    error = await refused(server, store, eid)
    assert "Linkding is down" in error and "send the message again" in error
    assert store.get(a)["changes"]["tags"]["after"] == ["via-reddit", "software"]


def test_the_digest_hint_shows_forms_the_parser_accepts():
    from linkding_mcp import commands, digest

    forms = digest.HINT.removeprefix("Reply: ").split(" · ")
    assert len(forms) == 5
    for form in forms:
        assert isinstance(commands.parse(form), list), form


async def test_a_revision_that_fails_after_the_check_stops_before_any_decision(env):
    """Only reachable if a proposal changes between the check and the write."""
    from linkding_mcp import command_messages, commands
    from linkding_mcp.approvals import Approvals

    server, store, fake, room = env
    a, b = await two_proposals(server)
    approvals = Approvals(fake, store)
    planned = command_messages.plan(
        commands.parse(f"reject {b}\nno tag gizmos\n{a} title: T"), approvals)
    store.decide(a, "rejected")                        # decided in claude.ai meanwhile
    results = command_messages.apply(planned, datetime.now(timezone.utc), approvals)
    assert [(r["id"], r["outcome"]) for r in results] == [(a, "error")]
    assert "nothing from this message was approved or rejected" in results[0]["note"]
    assert store.get(b)["status"] == "pending" and fake.patches == []
    assert store.rejected_tags() == set()


# -- review fixes --

async def test_a_reject_reason_with_numbers_needs_a_colon(env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    a, b = await two_proposals(server)
    error = await refused(server, store, room.say(f"reject {a} {b}, spam\napprove all"))
    assert "put a colon before a reason" in error and nothing_written(store, fake, a, b)
    room.say(f"reject {a} {b}: 3 broken links")
    out = await call(server, TOOL)
    assert store.get(a)["status"] == store.get(b)["status"] == "rejected"
    assert plain(out["post"]).startswith(f"#{a} rejected (3 broken links)")


async def test_a_tag_already_in_use_cannot_be_banned(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    error = await refused(server, store,
                          room.say(f"approve {b}\nNo tag VIA-REDDIT\napprove {a}"))
    assert error.startswith('line 2 "') and "via-reddit is an existing tag" in error
    assert nothing_written(store, fake, a, b)
    assert store.get(a)["changes"]["tags"]["after"] == ["via-reddit", "software"]
    assert (await call(server, "get_review_guide"))["rejected_tags"] == []
    # the claude.ai tool refuses it too
    assert "existing tag, not a new one" in await call_err(server, "reject_tag",
                                                           tag="#Via-Reddit")
    assert store.rejected_tags() == set()


async def test_a_huge_proposal_number_is_refused_and_blocks_nothing(env):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say("approve 99999999999999999999", minutes=3)
    room.say("approve \u0661", minutes=2)
    room.say(f"approve {a}", minutes=1)
    out = await call(server, TOOL)
    assert [m["outcome"] for m in out["messages"]] == ["refused", "refused", "applied"]
    assert store.get(a)["status"] == "approved" and store.get(b)["status"] == "pending"
    assert (await call(server, TOOL))["messages"] == []


async def test_an_unexpected_error_checking_a_message_refuses_only_that_message(
        env, monkeypatch):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    real = store.target

    def target(pid):
        if pid == b:
            raise OverflowError("boom")
        return real(pid)

    monkeypatch.setattr(store, "target", target)
    bad = room.say(f"approve {b}", minutes=2)
    room.say(f"approve {a}", minutes=1)
    out = await call(server, TOOL)
    first, second = out["messages"]
    assert first["outcome"] == "refused" and "internal error" in first["error"]
    assert "boom" in first["error"] and "internal error" in plain(out["post"])
    assert second["outcome"] == "applied" and store.get(a)["status"] == "approved"
    assert store.message_record(bad)["outcome"] == "refused"
    assert [m["outcome"] for m in (await call(server, TOOL))["messages"]] == []


async def test_an_unexpected_error_while_applying_is_reported_not_swallowed(
        env, monkeypatch):
    server, store, fake, room = env
    a, b = await two_proposals(server)
    real = store.decide

    def decide(pid, status, note=None):
        if pid == b:
            raise RuntimeError("disk full")
        return real(pid, status, note)

    monkeypatch.setattr(store, "decide", decide)
    room.say(f"reject {a}\nreject {b}", minutes=2)
    room.say(f"approve {a}", minutes=1)                # refused: a is rejected by then
    out = await call(server, TOOL)
    first, second = out["messages"]
    assert first["outcome"] == "applied"
    assert first["results"] == [{"outcome": "failed_partway",
                                 "note": "RuntimeError: disk full"}]
    assert plain(out["post"]).splitlines()[0] == (
        f'Failed partway through "reject {a} reject {b}": RuntimeError: disk full. '
        "Check the pending proposals.")
    assert second["outcome"] == "refused" and store.get(a)["status"] == "rejected"
    assert (await call(server, TOOL))["messages"] == []


async def test_a_vertical_separator_does_not_start_a_new_command(env, monkeypatch):
    server, store, fake, room = env
    made(monkeypatch, hours=1)
    a, b = await two_proposals(server)
    room.say(f"{a} title: x\u2028approve all")
    await call(server, TOOL)
    assert fake.patches == [(1, {"title": "x\u2028approve all",
                                 "tag_names": ["via-reddit", "software"]})]
    assert store.get(b)["status"] == "pending"


async def test_a_late_revision_failure_says_which_revisions_were_written(env):
    from linkding_mcp import command_messages, commands
    from linkding_mcp.approvals import Approvals

    server, store, fake, room = env
    a, b, c = await three_proposals(server)
    approvals = Approvals(fake, store)
    planned = command_messages.plan(
        commands.parse(f"{a} title: T\n{c} title: U\n{b} title: V"), approvals)
    store.decide(c, "rejected")
    [result] = command_messages.apply(planned, datetime.now(timezone.utc), approvals)
    assert (result["id"], result["outcome"]) == (c, "error")
    assert f"#{a} was revised and is still pending" in result["note"]
    assert f"#{b}" not in result["note"]
    assert "nothing from this message was approved or rejected" in result["note"]
    assert store.get(a)["changes"]["title"]["after"] == "T" and fake.patches == []
    assert "title" not in store.get(b)["changes"]


def test_room_id_can_come_from_a_file(env, monkeypatch, tmp_path):
    from linkding_mcp.server import build_approval_room

    room_file = tmp_path / "room"
    room_file.write_text("!r:example.com\n")
    monkeypatch.setenv("MATRIX_HOMESERVER", "https://matrix.invalid")
    monkeypatch.setenv("MATRIX_ACCESS_TOKEN", "t")
    monkeypatch.setenv("MATRIX_APPROVAL_ROOM_FILE", str(room_file))
    monkeypatch.setenv("MATRIX_OWNER", OWNER)
    room = build_approval_room()
    assert (room.room_id, room.owner) == ("!r:example.com", OWNER)


async def test_post_is_a_markdown_list_so_matrix_clients_dont_render_headings(env):
    """Python-Markdown, which Hermes uses, makes "#41" a heading even in a list."""
    server, store, fake, room = env
    a, b = await two_proposals(server)
    room.say(f"approve {a} {b}")
    out = await call(server, TOOL)
    html = markdown.markdown(out["post"], extensions=["nl2br", "sane_lists"])
    assert "<h1>" not in html
    assert html.count("<li><strong>#") == 2
