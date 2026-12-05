import gzip
import json

import pytest

from linkding_mcp import page
from linkding_mcp.page import Response, page_info, parse_html, url_slug

CLOUDFLARE = (b'<!DOCTYPE html><html><head><title>Just a moment...</title></head>'
              b'<body><div id="challenge-platform">Checking your browser</div></body></html>')

REAL_PAGE = b"""<html><head><title>Ice - Menu bar manager</title>
<meta name="description" content="Ice is a powerful menu bar manager for macOS.">
<meta property="og:site_name" content="Ice">
<script>var junk = 1;</script></head>
<body><nav>Home Docs</nav><h1>Ice</h1><p>Hide, show and rearrange menu bar items.</p></body></html>"""


class Fixtures:
    """fetch() serving canned responses by URL prefix; records requested URLs."""

    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def __call__(self, url):
        self.urls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return Response(0, b"", error="no route")


def oembed(**data):
    return Response(200, json.dumps(data).encode(), "application/json")


def test_parse_html_prefers_og_and_skips_scripts_and_nav():
    info = parse_html(REAL_PAGE.decode())
    assert info["title"] == "Ice - Menu bar manager"
    assert info["description"] == "Ice is a powerful menu bar manager for macOS."
    assert info["site"] == "Ice"
    assert "junk" not in info["excerpt"] and "Docs" not in info["excerpt"]
    assert "rearrange menu bar items" in info["excerpt"]


def test_reddit_uses_oembed():
    url = "https://www.reddit.com/r/DarkTable/comments/1tvoz0k/_/opieuar/?context=1"
    f = Fixtures({"https://www.reddit.com/oembed": oembed(
        title="What are your most used modules?", author_name="someone",
        provider_name="reddit")})
    info = page_info(url, fetch=f)
    assert info["source"] == "reddit" and not info["blocked"]
    assert info["title"] == "What are your most used modules?"
    assert info["subreddit"] == "DarkTable" and info["author"] == "someone"
    assert len(f.urls) == 1  # the blocked live page isn't fetched at all


def test_youtube_uses_oembed():
    f = Fixtures({"https://www.youtube.com/oembed": oembed(
        title="Some video", author_name="A channel", provider_name="YouTube")})
    info = page_info("https://youtube.com/watch?v=jIE4MtBWdE8&si=x", fetch=f)
    assert (info["source"], info["title"], info["author"]) == \
        ("youtube", "Some video", "A channel")


def test_oembed_failure_falls_back_to_page():
    url = "https://youtu.be/abc"
    f = Fixtures({"https://www.youtube.com/oembed": Response(404, b""),
                  url: Response(200, REAL_PAGE, "text/html")})
    info = page_info(url, fetch=f)
    assert info["source"] == "page" and info["title"] == "Ice - Menu bar manager"


def test_normal_page():
    url = "https://icemenubar.app/"
    info = page_info(url, fetch=Fixtures({url: Response(200, REAL_PAGE)}))
    assert info["source"] == "page" and not info["blocked"]
    assert "url_slug" not in info


def test_cloudflare_falls_back_to_gzipped_snapshot():
    url = "https://www.printables.com/model/1-footrest"
    f = Fixtures({url: Response(403, CLOUDFLARE, "text/html")})
    info = page_info(url, fetch=f, snapshot=lambda: gzip.compress(REAL_PAGE))
    assert info["source"] == "snapshot" and info["title"] == "Ice - Menu bar manager"
    assert [(a["source"], a["ok"]) for a in info["attempts"]] == \
        [("page", False), ("snapshot", True)]


def test_internet_archive_after_blocked_snapshot():
    url = "https://www.walmart.com/ip/Mainstays-Table/1"
    ia = "https://web.archive.org/web/2023/" + url
    f = Fixtures({ia: Response(200, REAL_PAGE),
                  url: Response(200, b"<title>Robot or human?</title>")})
    info = page_info(url, fetch=f, snapshot=lambda: CLOUDFLARE, archive_url=ia)
    assert info["source"] == "internet_archive"
    assert [a["source"] for a in info["attempts"]] == ["page", "snapshot", "internet_archive"]


def test_blocked_everywhere_reports_blocked_with_slug():
    url = "https://www.printables.com/model/1147703-fancy-ergonomic-footrest/comments"
    f = Fixtures({"https://": Response(403, CLOUDFLARE)})
    info = page_info(url, fetch=f, snapshot=lambda: None,
                     archive_url="https://web.archive.org/web/1/" + url)
    assert info["blocked"] and info["title"] == "Just a moment..."
    assert info["url_slug"] == "fancy ergonomic footrest"


def test_unreachable_page():
    info = page_info("https://gone.example/", fetch=Fixtures({}))
    assert info["source"] is None and info["attempts"][0]["error"] == "no route"


@pytest.mark.parametrize("status,html,blocked", [
    (200, "<title>Attention Required! | Cloudflare</title>", True),
    (200, "<title>Fine</title><div class='g-recaptcha'></div>", True),
    (403, "", True),                                          # bare refusal
    (403, "<title>Members only</title>", False),             # real page, just gated
    (200, "<title>Security checklist for homelabs</title>", False),
])
def test_looks_blocked(status, html, blocked):
    assert page.looks_blocked(status, parse_html(html)["title"], html) is blocked


@pytest.mark.parametrize("url,slug", [
    ("https://x.com/blog/how_to-do-things.html", "how to do things"),
    ("https://example.com/", None),
    ("https://example.com/p/42", None),
])
def test_url_slug(url, slug):
    assert url_slug(url) == slug


async def test_fetch_page_info_tool_survives_snapshot_errors(tmp_path, monkeypatch):
    from fastmcp import Client

    from linkding_mcp.linkding import LinkdingClient, LinkdingError
    from linkding_mcp.proposals import ProposalStore
    from linkding_mcp.server import create_server

    for var in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PROPOSER_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    url = "https://www.printables.com/model/1147703-fancy-ergonomic-footrest"

    class Fake(LinkdingClient):
        def _request(self, method, path, body=None, params=None):
            assert method == "GET"
            if path == "/bookmarks/3538/":
                return {"id": 3538, "url": url, "title": "Just a moment...",
                        "web_archive_snapshot_url": ""}
            raise LinkdingError("assets API down")

    server = create_server(Fake("https://links.example.com", "tk"),
                           ProposalStore(tmp_path / "p.db"),
                           fetch=Fixtures({url: Response(403, CLOUDFLARE)}))
    async with Client(server) as c:
        info = (await c.call_tool("fetch_page_info", {"match": "3538"})).data
    assert info["bookmark"] == {"id": 3538, "url": url, "title": "Just a moment..."}
    assert info["blocked"] and info["url_slug"] == "fancy ergonomic footrest"
    assert info["attempts"][-1] == {"source": "snapshot", "ok": False,
                                    "error": "none available"}
