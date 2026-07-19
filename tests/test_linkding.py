import pytest

from linkding_mcp.linkding import (
    AmbiguousMatchError,
    LinkdingClient,
    NotFoundError,
    fmt_date,
    parse_tags,
)


def test_fmt_date(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    assert fmt_date(None) is None
    assert fmt_date("2026-07-15T09:00:00Z") == "2026-07-15"


def test_parse_tags():
    assert parse_tags(None) is None
    assert parse_tags("") == []
    assert parse_tags("homelab, docker , #selfhosted") == ["homelab", "docker", "selfhosted"]
    assert parse_tags(["a", " b "]) == ["a", "b"]


BOOKMARKS = [
    {"id": 1, "url": "https://linkding.link", "title": "Linkding docs",
     "description": "manual", "notes": "", "tag_names": ["selfhosted"],
     "unread": False, "shared": False, "is_archived": False,
     "web_archive_snapshot_url": "https://web.archive.org/web/1/https://linkding.link",
     "date_added": "2026-01-05T10:00:00Z"},
    {"id": 2, "url": "https://docs.docker.com/compose/", "title": "Compose docs",
     "description": "", "notes": "check profiles", "tag_names": ["docker"],
     "unread": True, "shared": False, "is_archived": False,
     "web_archive_snapshot_url": "", "date_added": "2026-02-01T10:00:00Z"},
]

ARCHIVED = [
    {"id": 3, "url": "https://old.example.com", "title": "Old docs page",
     "description": "", "notes": "", "tag_names": [], "unread": False,
     "shared": False, "is_archived": True, "web_archive_snapshot_url": "",
     "date_added": "2025-06-01T10:00:00Z"},
]

ASSETS = [
    {"id": 7, "asset_type": "snapshot", "status": "complete",
     "display_name": "HTML snapshot from 2026-01-05", "content_type": "text/html",
     "date_created": "2026-01-05T10:01:00Z"},
]


def _search(items, q):
    q = (q or "").lower()
    return [b for b in items
            if q in b["title"].lower() or q in b["url"].lower()
            or q in b["description"].lower() or q in b["notes"].lower()]


class FakeClient(LinkdingClient):
    """Intercepts _request; records write calls."""

    def __init__(self):
        super().__init__("https://links.example.com", "tk_test")
        self.calls = []

    def _request(self, method, path, body=None, params=None):
        self.calls.append((method, path, body))
        params = params or {}
        if method == "GET" and path == "/bookmarks/":
            hits = _search(BOOKMARKS, params.get("q", ""))
            return {"count": len(hits), "results": hits[:params.get("limit", 100)]}
        if method == "GET" and path == "/bookmarks/archived/":
            hits = _search(ARCHIVED, params.get("q", ""))
            return {"count": len(hits), "results": hits[:params.get("limit", 100)]}
        if method == "GET" and path == "/bookmarks/check/":
            for b in BOOKMARKS + ARCHIVED:
                if b["url"] == params.get("url"):
                    return {"bookmark": dict(b), "metadata": {}}
            return {"bookmark": None,
                    "metadata": {"title": "Scraped title", "description": "Scraped desc"}}
        if method == "GET" and path.endswith("/assets/"):
            return {"count": len(ASSETS), "results": ASSETS}
        if method == "GET" and path.startswith("/bookmarks/"):
            bid = int(path.strip("/").rsplit("/", 1)[1])
            for b in BOOKMARKS + ARCHIVED:
                if b["id"] == bid:
                    return dict(b)
            raise NotFoundError(f"not found: GET {path}")
        if method == "GET" and path == "/tags/":
            return {"count": 2, "results": [{"id": 1, "name": "selfhosted"},
                                            {"id": 2, "name": "docker"}]}
        if method == "POST" and path == "/bookmarks/":
            return {"id": 99, "tag_names": body.get("tag_names", []),
                    "date_added": "2026-07-19T00:00:00Z", **body}
        if method == "PATCH":
            bid = int(path.strip("/").rsplit("/", 1)[1])
            base = next(b for b in BOOKMARKS + ARCHIVED if b["id"] == bid)
            return {**base, **body}
        if method == "POST" and (path.endswith("/archive/") or path.endswith("/unarchive/")):
            return None
        if method == "DELETE":
            return None
        raise AssertionError(f"unexpected request: {method} {path}")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    return FakeClient()


def test_list_bookmarks(client):
    out = client.list_bookmarks()
    assert out["total"] == 2 and out["shown"] == 2
    b = out["bookmarks"][0]
    assert b["title"] == "Linkding docs" and b["tags"] == ["selfhosted"]
    assert b["archive_url"].startswith("https://web.archive.org")
    assert client.list_bookmarks(archived=True)["bookmarks"][0]["archived"] is True


def test_find_bookmark(client):
    assert client.find_bookmark("2")["id"] == 2                       # numeric id
    assert client.find_bookmark("#1")["id"] == 1                      # #-prefixed
    assert client.find_bookmark("https://old.example.com")["id"] == 3  # exact URL
    assert client.find_bookmark("compose")["id"] == 2                 # title/url substring
    assert client.find_bookmark("old docs")["id"] == 3                # archived reachable
    with pytest.raises(NotFoundError):
        client.find_bookmark("zzz")
    with pytest.raises(NotFoundError):
        client.find_bookmark("https://never.bookmarked.example")
    with pytest.raises(AmbiguousMatchError):
        client.find_bookmark("docs")  # matches all three


def test_check_url(client):
    hit = client.check_url("https://linkding.link")
    assert hit["bookmarked"] and hit["bookmark"]["id"] == 1
    miss = client.check_url("https://new.example.com")
    assert not miss["bookmarked"] and miss["page_title"] == "Scraped title"


def test_add_bookmark_builds_body(client):
    out = client.add_bookmark("https://new.example.com", title="New",
                              tags="a, b", unread=True)
    assert out["id"] == 99 and out["updated_existing"] is False
    method, path, body = client.calls[-1]
    assert (method, path) == ("POST", "/bookmarks/")
    assert body["title"] == "New" and body["tag_names"] == ["a", "b"]
    assert body["unread"] is True and body["shared"] is False


def test_add_existing_url_flags_upsert(client):
    out = client.add_bookmark("https://linkding.link")
    assert out["updated_existing"] is True


def test_edit_patches_only_changes(client):
    out = client.edit_bookmark("compose", notes="", tags="")
    method, path, body = client.calls[-1]
    assert (method, path) == ("PATCH", "/bookmarks/2/")
    assert body == {"notes": "", "tag_names": []}
    assert out["notes"] is None and out["tags"] == []


def test_edit_without_changes_skips_patch(client):
    client.edit_bookmark("compose")
    assert not any(m == "PATCH" for m, _, _ in client.calls)


def test_archive_unarchive_delete(client):
    assert client.archive_bookmark("compose")["archived"] is True
    assert client.calls[-1][:2] == ("POST", "/bookmarks/2/archive/")
    assert client.unarchive_bookmark("old docs")["archived"] is False
    assert client.calls[-1][:2] == ("POST", "/bookmarks/3/unarchive/")
    assert client.delete_bookmark("compose")["deleted"] is True
    assert client.calls[-1][0] == "DELETE"


def test_list_tags(client):
    assert client.list_tags() == {"count": 2, "tags": ["docker", "selfhosted"]}


def test_list_snapshots(client):
    out = client.list_snapshots("linkding docs")
    assert out["internet_archive_url"].startswith("https://web.archive.org")
    snap = out["snapshots"][0]
    assert snap["id"] == 7 and snap["type"] == "snapshot" and snap["status"] == "complete"
