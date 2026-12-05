"""Page info for reviews: the real title, a description and a text excerpt,
even when Linkding scraped a bot wall.

Sources, tried in order until one isn't blocked:
  Reddit posts  -> Reddit oEmbed (the JSON API refuses anonymous clients)
  YouTube       -> YouTube oEmbed
  anything else -> the live page
  then          -> Linkding's newest HTML snapshot, then the Internet Archive copy

Network access goes through a ``fetch(url) -> Response`` callable so tests can
substitute fixtures.
"""

from __future__ import annotations

import gzip
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser

TIMEOUT = 15
MAX_BYTES = 2_000_000
EXCERPT_CHARS = 1500
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"

REDDIT_POST = re.compile(r"^https?://([a-z0-9-]+\.)?reddit\.com/r/([^/]+)/comments/", re.I)
YOUTUBE = re.compile(r"^https?://((www|m|music)\.)?(youtube\.com/(watch|shorts/|live/)|youtu\.be/)",
                     re.I)

# Strong signs of a bot wall / challenge page in a title or body.
BLOCK_TITLES = re.compile(
    r"\b(just a moment|attention required|making sure you'?re not a bot|robot or human"
    r"|are you a robot|access denied|please wait for verification|verify you are human"
    r"|security check)\b", re.I)
BLOCK_MARKERS = ("cf-challenge", "challenge-platform", "cf_chl_", "g-recaptcha",
                 "h-captcha", "px-captcha", "_incapsula_", "perimeterx")


@dataclass
class Response:
    status: int
    body: bytes
    content_type: str = ""
    error: str | None = None  # transport failure (DNS, refused, timeout)


Fetch = Callable[[str], Response]


def http_fetch(url: str) -> Response:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return Response(resp.status, resp.read(MAX_BYTES),
                            resp.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as e:
        return Response(e.code, e.read(MAX_BYTES), e.headers.get("Content-Type", ""))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        return Response(0, b"", error=str(reason))


class _PageParser(HTMLParser):
    """Collects <title>, description/OG meta, and visible text."""

    SKIP = {"script", "style", "noscript", "template", "svg", "head", "nav", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.meta: dict[str, str] = {}
        self._in_title = False
        self._skip = 0
        self._text: list[str] = []
        self._chars = 0

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            a = dict(attrs)
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("description", "og:title", "og:description", "og:site_name",
                       "twitter:title", "twitter:description") and a.get("content"):
                self.meta.setdefault(key, (a.get("content") or "").strip())
        if tag in self.SKIP:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip or self._chars > EXCERPT_CHARS * 2:
            return
        text = " ".join(data.split())
        if len(text) > 1:
            self._text.append(text)
            self._chars += len(text)

    def excerpt(self) -> str:
        return " ".join(self._text)[:EXCERPT_CHARS]


def _decode(body: bytes) -> str:
    if body[:2] == b"\x1f\x8b":  # Linkding serves snapshots gzipped
        body = gzip.decompress(body)
    return body.decode("utf-8", "replace")


def looks_blocked(status: int, title: str, html: str) -> bool:
    if BLOCK_TITLES.search(title or ""):
        return True
    head = html[:20000].lower()
    if any(m in head for m in BLOCK_MARKERS):
        return True
    return status in (401, 403, 429, 503) and len(html) < 50000 and not title


def parse_html(html: str) -> dict:
    p = _PageParser()
    try:
        p.feed(html)
    except Exception:  # malformed markup: keep what was parsed
        pass
    m = p.meta
    return {
        "title": " ".join((m.get("og:title") or m.get("twitter:title") or p.title).split()),
        "description": m.get("og:description") or m.get("description")
        or m.get("twitter:description") or None,
        "site": m.get("og:site_name"),
        "excerpt": p.excerpt() or None,
    }


def _from_html(source: str, resp: Response) -> dict:
    html = _decode(resp.body)
    info = parse_html(html)
    raw_title = info["title"]
    return {"source": source, "status": resp.status,
            "blocked": looks_blocked(resp.status, raw_title, html), **info}


def _oembed(source: str, endpoint: str, url: str, fetch: Fetch) -> dict | None:
    resp = fetch(f"{endpoint}?format=json&url={urllib.parse.quote(url, safe='')}")
    if resp.status != 200:
        return None
    try:
        data = json.loads(_decode(resp.body))
    except ValueError:
        return None
    if not data.get("title"):
        return None
    return {"source": source, "status": 200, "blocked": False,
            "title": data["title"].strip(), "author": data.get("author_name"),
            "description": None, "site": data.get("provider_name"), "excerpt": None}


def url_slug(url: str) -> str | None:
    """A readable hint from the URL path, for pages blocked everywhere:
    '/model/1147703-fancy-ergonomic-footrest' -> 'fancy ergonomic footrest'."""
    parts = [p for p in urllib.parse.urlparse(url).path.split("/") if p]
    for part in reversed(parts):
        words = re.sub(r"\.(html?|php|aspx?)$", "", urllib.parse.unquote(part))
        words = re.sub(r"^\d+[-_]", "", words)
        words = " ".join(re.split(r"[-_+]+", words)).strip()
        if len(words.split()) >= 2:
            return words
    return None


def page_info(url: str, fetch: Fetch = http_fetch,
              snapshot: Callable[[], bytes | None] | None = None,
              archive_url: str | None = None) -> dict:
    """Best available info for ``url``; ``attempts`` lists what was tried."""
    attempts: list[dict] = []
    result: dict | None = None

    reddit = REDDIT_POST.match(url)
    if reddit:
        result = _oembed("reddit", "https://www.reddit.com/oembed", url, fetch)
        if result:
            result["subreddit"] = reddit.group(2)
        attempts.append({"source": "reddit", "ok": bool(result)})
    elif YOUTUBE.match(url):
        result = _oembed("youtube", "https://www.youtube.com/oembed", url, fetch)
        attempts.append({"source": "youtube", "ok": bool(result)})

    def good(r: dict | None) -> bool:
        return bool(r) and not r["blocked"] and bool(r.get("title") or r.get("excerpt"))

    if not good(result):
        resp = fetch(url)
        if resp.error:
            attempts.append({"source": "page", "ok": False, "error": resp.error})
        else:
            live = _from_html("page", resp)
            attempts.append({"source": "page", "ok": good(live), "status": resp.status,
                             "blocked": live["blocked"]})
            if good(live) or result is None:
                result = live

    if not good(result) and snapshot:
        body = snapshot()
        if body:
            snap = _from_html("snapshot", Response(200, body))
            attempts.append({"source": "snapshot", "ok": good(snap),
                             "blocked": snap["blocked"]})
            if good(snap):
                result = snap
        else:
            attempts.append({"source": "snapshot", "ok": False, "error": "none available"})

    if not good(result) and archive_url:
        resp = fetch(archive_url)
        if not resp.error:
            ia = _from_html("internet_archive", resp)
            attempts.append({"source": "internet_archive", "ok": good(ia),
                             "status": resp.status, "blocked": ia["blocked"]})
            if good(ia):
                result = ia
        else:
            attempts.append({"source": "internet_archive", "ok": False, "error": resp.error})

    if result is None:
        result = {"source": None, "status": None, "blocked": False, "title": None,
                  "description": None, "site": None, "excerpt": None}
    if result["blocked"] or not result.get("title"):
        result["url_slug"] = url_slug(url)
    result["attempts"] = attempts
    return result
