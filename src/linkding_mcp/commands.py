"""Approval commands: parsing what the owner writes in the approval room.

Pure: message text in, commands or a refusal out; nothing here reads Matrix or
touches proposals. See GLOSSARY.md (Approval command) and docs/adr/0002.

One command per line, blank lines ignored, verbs case-insensitive, proposal
numbers written 41 or #41:

  approve <n> [<n>…]            approve those proposals
  approve all                   approve every pending proposal
  reject <n> [<n>…] [reason…]   the reason is the text after the numbers
  no tag <tag>                  ban a tag
  <n> tags: <tag>, <tag>…       revise the proposal, then approve it
  <n> title: <text>             (an empty title/description keeps the
  <n> description: <text>        bookmark's current one, as revise does)

A message is a **command message** iff its first non-blank line starts with
`approve`, `reject`, `no tag`, or a number followed by `tags:` / `title:` /
`description:`. Anything else is chat (``parse`` returns None). A command
message parses whole or is refused whole, naming the first bad line and why.

To add a verb, write a ``_parse_<verb>(rest) -> Command`` that raises
``_Bad(reason)`` and register it in ``VERBS``.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from dataclasses import dataclass

NUMBER = re.compile(r"#?(\d+)")
REVISION = re.compile(r"#?(\d+)\s+(tags?|title|description)\s*:(.*)", re.I | re.S)


@dataclass(frozen=True)
class Approve:
    ids: tuple[int, ...]


@dataclass(frozen=True)
class ApproveAll:
    pass


@dataclass(frozen=True)
class Reject:
    ids: tuple[int, ...]
    reason: str | None = None


@dataclass(frozen=True)
class NoTag:
    tag: str


@dataclass(frozen=True)
class Revise:
    """One revised field of a proposal, which is then approved."""
    id: int
    field: str                    # tags | title | description
    value: str | tuple[str, ...]  # a tuple of tags, else text


Command = Approve | ApproveAll | Reject | NoTag | Revise


@dataclass(frozen=True)
class Refusal:
    """Why a command message can't be applied: the first bad line."""
    line_no: int  # 1-based, counting blank lines
    line: str
    reason: str

    def __str__(self) -> str:
        return f'line {self.line_no} "{self.line}": {self.reason}'


@dataclass(frozen=True)
class Line:
    """A command and the line it was written on."""
    no: int  # 1-based, counting blank lines
    text: str
    command: Command

    def refusal(self, reason: str) -> Refusal:
        return Refusal(self.no, self.text, reason)


class _Bad(Exception):
    pass


def _tag(text: str) -> str:
    return text.strip().lstrip("#").strip().lower()


def _leading_numbers(words: list[str]) -> list[int]:
    ids: list[int] = []
    for word in words:
        m = NUMBER.fullmatch(word)
        if not m:
            break
        ids.append(int(m.group(1)))
    return ids


def _parse_approve(rest: str) -> Approve | ApproveAll:
    words = rest.split()
    if not words:
        raise _Bad("approve needs at least one proposal number, e.g. approve 41 42")
    if "all" in (w.lower() for w in words):
        if len(words) > 1:
            raise _Bad("approve all takes nothing else on its line")
        return ApproveAll()
    ids = _leading_numbers(words)
    if len(ids) < len(words):
        raise _Bad(f'"{words[len(ids)]}" is not a proposal number')
    return Approve(tuple(dict.fromkeys(ids)))


def _parse_reject(rest: str) -> Reject:
    words = rest.split()
    ids = _leading_numbers(words)
    if not ids:
        raise _Bad("reject needs at least one proposal number, e.g. reject 43 not a guide")
    reason = rest.split(None, len(ids))[len(ids)] if len(words) > len(ids) else ""
    reason = reason.strip().lstrip("-–—:").strip()
    return Reject(tuple(dict.fromkeys(ids)), reason or None)


def _parse_no_tag(rest: str) -> NoTag:
    tag = _tag(rest)
    if not tag:
        raise _Bad("no tag needs a tag, e.g. no tag gizmos")
    if "," in tag or len(tag.split()) > 1:
        raise _Bad("one tag per line, e.g. no tag gizmos")
    return NoTag(tag)


def _parse_revision(number: str, field: str, text: str) -> Revise:
    field = "tags" if field.lower() == "tag" else field.lower()
    if field != "tags":
        return Revise(int(number), field, text.strip())
    tags = tuple(dict.fromkeys(t for t in map(_tag, text.split(",")) if t))
    if not tags:
        raise _Bad("tags needs at least one tag, e.g. 42 tags: homelab, linux")
    for tag in tags:
        if len(tag.split()) > 1:
            raise _Bad(f'"{tag}" is not one tag; separate tags with commas')
    return Revise(int(number), "tags", tags)


VERBS: dict[str, Callable[[str], Command]] = {
    "approve": _parse_approve, "reject": _parse_reject, "no tag": _parse_no_tag}


def _line_parser(line: str) -> Callable[[], Command] | None:
    """The parser for a line, or None when the line doesn't start with a command."""
    m = REVISION.fullmatch(line)
    if m:
        return functools.partial(_parse_revision, *m.groups())
    words = line.split()
    for n in (2, 1):  # "no tag" before "no"
        parser = VERBS.get(" ".join(words[:n]).lower()) if len(words) >= n else None
        if parser:
            return functools.partial(
                parser, line.split(None, n)[n] if len(words) > n else "")
    return None


def parse(text: str) -> list[Line] | Refusal | None:
    """The commands of a command message, each with its line; a Refusal when one
    of its lines doesn't parse; or None when the message is chat."""
    lines = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1)
             if line.strip()]
    if not lines or _line_parser(lines[0][1]) is None:
        return None
    commands: list[Line] = []
    for n, line in lines:
        parser = _line_parser(line)
        if parser is None:
            return Refusal(n, line, "not a command")
        try:
            commands.append(Line(n, line, parser()))
        except _Bad as e:
            return Refusal(n, line, str(e))
    return commands
