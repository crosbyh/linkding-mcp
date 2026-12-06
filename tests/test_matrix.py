"""The Matrix reader against canned homeserver /messages responses."""

import json
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from linkding_mcp import matrix
from linkding_mcp.matrix import ApprovalRoom, MatrixError, Message
from linkding_mcp.page import Response

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
HOME = "https://matrix.example.com"
ROOM = "!room/1:example.com"
OWNER = "@owner:example.com"
HERMES = "@hermes:example.com"


def ago(**delta):
    return NOW - timedelta(**delta)


def event(eid, when, body="approve 41", sender=OWNER, type="m.room.message", **content):
    return {"event_id": eid, "sender": sender, "type": type,
            "origin_server_ts": int(when.timestamp() * 1000),
            "content": {"msgtype": "m.text", "body": body, **content}}


def page(events, end=None):
    data = {"start": "s", "chunk": events}
    if end:
        data["end"] = end
    return Response(200, json.dumps(data).encode(), "application/json")


class Homeserver:
    """get() serving /messages pages keyed by the `from` token (None = first
    page); records each request's URL and headers."""

    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def __call__(self, url, headers):
        self.requests.append((url, headers))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        return self.pages[query.get("from", [None])[0]]


def room(pages):
    hs = Homeserver(pages)
    return ApprovalRoom(HOME + "/", "sekrit", ROOM, OWNER, get=hs), hs


def test_owner_messages_oldest_first_with_an_authenticated_request():
    r, hs = room({None: page([event("$b", ago(minutes=1), "approve 42"),
                              event("$a", ago(hours=2), "approve #41")])})
    assert r.owner_messages(NOW) == [
        Message("$a", OWNER, ago(hours=2), "approve #41"),
        Message("$b", OWNER, ago(minutes=1), "approve 42")]
    url, headers = hs.requests[0]
    assert url.startswith(HOME + "/_matrix/client/v3/rooms/%21room%2F1%3Aexample.com"
                          "/messages?")
    assert "dir=b" in url and "limit=" in url and "from=" not in url
    assert headers == {"Authorization": "Bearer sekrit"}
    assert r.owner_messages(NOW)[0].sent_at.tzinfo is not None


def test_pages_backwards_until_past_the_cutoff():
    r, hs = room({
        None: page([event("$c", ago(hours=1))], end="t1"),
        "t1": page([event("$b", ago(hours=23))], end="t2"),
        "t2": page([event("$a", ago(hours=23, minutes=59)),
                    event("$old", ago(hours=24, minutes=1))], end="t3"),
        "t3": page([event("$ancient", ago(days=3))]),
    })
    assert [m.event_id for m in r.owner_messages(NOW)] == ["$a", "$b", "$c"]
    assert len(hs.requests) == 3                       # t3 is never asked for
    assert "from=t1" in hs.requests[1][0] and "from=t2" in hs.requests[2][0]


def test_stops_when_the_room_has_no_more_history():
    r, hs = room({None: page([event("$b", ago(hours=1))], end="t1"),
                  "t1": page([event("$a", ago(hours=2))])})
    assert [m.event_id for m in r.owner_messages(NOW)] == ["$a", "$b"]
    assert len(hs.requests) == 2


def test_a_homeserver_that_keeps_paging_is_an_error():
    r, _ = room({None: page([], end="t1"), "t1": page([], end="t2"),
                 "t2": page([], end="t1")})
    with pytest.raises(MatrixError, match="pages"):
        r.owner_messages(NOW)


def test_keeps_only_the_owners_text_messages():
    r, _ = room({None: page([
        event("$other", ago(minutes=1), sender=HERMES),
        event("$image", ago(minutes=2), msgtype="m.image"),
        event("$notice", ago(minutes=3), msgtype="m.notice"),
        event("$reaction", ago(minutes=4), type="m.reaction"),
        event("$member", ago(minutes=5), type="m.room.member"),
        {"event_id": "$redacted", "sender": OWNER, "type": "m.room.message",
         "origin_server_ts": int(ago(minutes=6).timestamp() * 1000), "content": {}},
        {"event_id": "$no-ts", "sender": OWNER, "type": "m.room.message",
         "content": {"msgtype": "m.text", "body": "approve 1"}},
        event("$ok", ago(minutes=7)),
    ])})
    assert [m.event_id for m in r.owner_messages(NOW)] == ["$ok"]


def test_edits_are_ignored():
    edit = event("$edit", ago(minutes=1), "* approve 42", **{
        "m.new_content": {"msgtype": "m.text", "body": "approve 42"},
        "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig"}})
    relation_only = event("$edit2", ago(minutes=2), "* approve 43", **{
        "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig"}})
    r, _ = room({None: page([edit, relation_only,
                             event("$orig", ago(minutes=5), "approve 41")])})
    assert [(m.event_id, m.body) for m in r.owner_messages(NOW)] == \
        [("$orig", "approve 41")]


def test_a_reply_loses_its_quoted_fallback():
    reply = event("$r", ago(minutes=1),
                  "> <@hermes:example.com> 2 pending proposals.\n> #41 Ice: +menubar\n\n"
                  "approve 41",
                  **{"m.relates_to": {"m.in_reply_to": {"event_id": "$summary"}}})
    quote = event("$q", ago(minutes=2), "> not a reply, just a quote\n\napprove 41")
    r, _ = room({None: page([reply, quote])})
    assert [m.body for m in r.owner_messages(NOW)] == \
        ["> not a reply, just a quote\n\napprove 41", "approve 41"]


@pytest.mark.parametrize("response,expected", [
    (Response(401, b'{"errcode": "M_UNKNOWN_TOKEN", "error": "Invalid token"}'),
     "401.*M_UNKNOWN_TOKEN"),
    (Response(403, b'{"errcode": "M_FORBIDDEN", "error": "not in room"}'), "403"),
    (Response(404, b"<html>nope</html>"), "404"),
    (Response(302, b""), "302"),
    (Response(0, b"", error="connection refused"), "connection refused"),
    (Response(200, b"<html>a proxy page</html>"), "not JSON"),
    (Response(200, b'{"errcode": "M_WAT"}'), "chunk"),
])
def test_failures_raise_matrix_error(response, expected):
    r, _ = room({None: response})
    with pytest.raises(MatrixError, match=expected) as e:
        r.owner_messages(NOW)
    assert "sekrit" not in str(e.value)


def test_a_failure_on_a_later_page_raises_too():
    r, _ = room({None: page([event("$a", ago(hours=1))], end="t1"),
                 "t1": Response(502, b"bad gateway")})
    with pytest.raises(MatrixError, match="502"):
        r.owner_messages(NOW)


def test_http_get_sends_headers_and_reports_statuses_and_transport_errors(monkeypatch):
    seen = {}

    class Opener:
        def __init__(self, outcome):
            self.outcome = outcome

        def open(self, req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            raise self.outcome

    def opener(outcome):
        monkeypatch.setattr(matrix.urllib.request, "build_opener",
                            lambda *handlers: Opener(outcome))

    opener(urllib.error.HTTPError("u", 403, "Forbidden", {}, None))
    resp = matrix.http_get(HOME + "/x", {"Authorization": "Bearer t"})
    assert (resp.status, resp.error, seen["auth"]) == (403, None, "Bearer t")
    opener(urllib.error.URLError("name not known"))
    resp = matrix.http_get(HOME + "/x", {})
    assert (resp.status, resp.error) == (0, "name not known")


def test_http_get_does_not_follow_redirects():
    handler = matrix._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil/") is None
