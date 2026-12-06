"""Matrix reader: the owner's recent text messages in the approval room.

The server reads the approval room itself, as its own read-only Matrix account,
so approvals rest on what the owner wrote and not on the review agent's account
of it (docs/adr/0002). ``ApprovalRoom.owner_messages()`` is the whole interface:
it pages the room's history backwards to the 24-hour cutoff and returns the
owner's ``m.text`` messages, oldest first. Edits are ignored, so an edited
message counts as it was first sent. Any HTTP or transport failure raises
MatrixError.

Network access goes through a ``get(url, headers) -> Response`` callable so
tests can serve canned ``/messages`` responses.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .page import Response

TIMEOUT = 15
MAX_BYTES = 2_000_000
PAGE_SIZE = 100
MAX_PAGES = 50
WINDOW = timedelta(hours=24)  # messages older than this are never acted on

Get = Callable[[str, dict[str, str]], Response]


class MatrixError(Exception):
    """The approval room couldn't be read (HTTP status, transport, bad reply)."""


@dataclass(frozen=True)
class Message:
    event_id: str
    sender: str
    sent_at: datetime  # the homeserver's origin_server_ts, timezone-aware (UTC)
    body: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would carry the access token to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_get(url: str, headers: dict[str, str]) -> Response:
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            return Response(resp.status, resp.read(MAX_BYTES),
                            resp.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        return Response(e.code, e.read(MAX_BYTES), e.headers.get("Content-Type", ""))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return Response(0, b"", error=str(getattr(e, "reason", e)))


def _own_text(content: dict) -> str:
    """The message body without the quoted fallback a reply may start with
    (``> <@user> …`` lines, then a blank line)."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    relates = content.get("m.relates_to")
    if isinstance(relates, dict) and relates.get("m.in_reply_to"):
        lines = body.split("\n")
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        if lines and not lines[0].strip():
            lines.pop(0)
        body = "\n".join(lines)
    return body


def _is_edit(content: dict) -> bool:
    relates = content.get("m.relates_to")
    return ("m.new_content" in content
            or (isinstance(relates, dict) and relates.get("rel_type") == "m.replace"))


class ApprovalRoom:
    def __init__(self, homeserver: str, token: str, room_id: str, owner: str,
                 get: Get = http_get):
        self.homeserver = homeserver.rstrip("/")
        self.room_id = room_id
        self.owner = owner
        self._token = token
        self._get = get

    def owner_messages(self, now: datetime | None = None) -> list[Message]:
        """The owner's text messages from the last 24 hours, oldest first."""
        cutoff = (now or datetime.now(timezone.utc)) - WINDOW
        found: dict[str, Message] = {}
        token: str | None = None
        for _ in range(MAX_PAGES):
            data = self._page(token)
            chunk = data.get("chunk")
            if not isinstance(chunk, list):
                raise MatrixError("unexpected reply from the homeserver (no chunk)")
            past_cutoff = False
            for event in chunk:
                sent_at = self._sent_at(event)
                if sent_at is None:
                    continue
                if sent_at < cutoff:
                    past_cutoff = True
                    continue
                msg = self._message(event, sent_at)
                if msg and msg.event_id not in found:
                    found[msg.event_id] = msg
            end = data.get("end")
            if past_cutoff or not end or end == token:
                return sorted(found.values(), key=lambda m: m.sent_at)
            token = end
        raise MatrixError(f"more than {MAX_PAGES} pages of room history in 24 hours; "
                          "giving up")

    def _page(self, token: str | None) -> dict:
        params = {"dir": "b", "limit": str(PAGE_SIZE)}
        if token:
            params["from"] = token
        url = (f"{self.homeserver}/_matrix/client/v3/rooms/"
               f"{urllib.parse.quote(self.room_id, safe='')}/messages?"
               + urllib.parse.urlencode(params))
        resp = self._get(url, {"Authorization": f"Bearer {self._token}"})
        if resp.error:
            raise MatrixError(f"couldn't reach the homeserver: {resp.error}")
        if resp.status != 200:
            raise MatrixError(f"homeserver returned HTTP {resp.status}"
                              + self._errcode(resp.body))
        try:
            data = json.loads(resp.body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise MatrixError("unexpected reply from the homeserver (not JSON)")
        return data

    @staticmethod
    def _errcode(body: bytes) -> str:
        try:
            data = json.loads(body)
            return f" ({data['errcode']}: {data.get('error', '')})"[:200]
        except (ValueError, KeyError, TypeError):
            return ""

    @staticmethod
    def _sent_at(event) -> datetime | None:
        ts = event.get("origin_server_ts") if isinstance(event, dict) else None
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return None
        try:
            return datetime.fromtimestamp(ts / 1000, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    def _message(self, event: dict, sent_at: datetime) -> Message | None:
        content = event.get("content")
        if (event.get("type") != "m.room.message" or event.get("sender") != self.owner
                or not isinstance(content, dict) or content.get("msgtype") != "m.text"
                or _is_edit(content) or not isinstance(event.get("event_id"), str)):
            return None
        return Message(event["event_id"], event["sender"], sent_at, _own_text(content))
