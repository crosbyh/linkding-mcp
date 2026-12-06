"""Approval commands: parsing what the owner writes in the approval room.

Pure: message text in, commands or a refusal out; nothing here reads Matrix or
touches proposals. See GLOSSARY.md (Approval command) and docs/adr/0002.

A message is a **command message** iff its first word is a command verb;
anything else is chat (``parse`` returns None). A command message is one
command per line, blank lines ignored, verbs case-insensitive, and it parses
whole or is refused whole, naming the first bad line and why.

Forms so far:
  approve <n> [<n>…]      proposal numbers written 41 or #41

To add a form, write a ``_parse_<verb>(rest) -> Command`` that raises
``_Bad(reason)`` and register it in ``VERBS``. Forms that don't start with a
fixed verb (``42 tags: …``) need a second check in ``_line_parser``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

NUMBER = re.compile(r"#?(\d+)")


@dataclass(frozen=True)
class Approve:
    ids: tuple[int, ...]


Command = Approve  # becomes a union as forms are added


@dataclass(frozen=True)
class Refusal:
    """Why a command message can't be applied: the first bad line."""
    line_no: int  # 1-based, counting blank lines
    line: str
    reason: str

    def __str__(self) -> str:
        return f'line {self.line_no} "{self.line}": {self.reason}'


class _Bad(Exception):
    pass


def _parse_approve(rest: str) -> Approve:
    words = rest.split()
    if not words:
        raise _Bad("approve needs at least one proposal number, e.g. approve 41 42")
    ids: list[int] = []
    for word in words:
        m = NUMBER.fullmatch(word)
        if not m:
            if word.lower() == "all":
                raise _Bad("approve all isn't supported yet; list the proposal numbers")
            raise _Bad(f'"{word}" is not a proposal number')
        if int(m.group(1)) not in ids:
            ids.append(int(m.group(1)))
    return Approve(tuple(ids))


VERBS: dict[str, Callable[[str], Command]] = {"approve": _parse_approve}


def _line_parser(line: str) -> tuple[Callable[[str], Command], str] | None:
    """The parser for a line and the text after its verb, or None when the line
    doesn't start with a command."""
    words = line.split(None, 1)
    parser = VERBS.get(words[0].lower()) if words else None
    return (parser, words[1] if len(words) > 1 else "") if parser else None


def parse(text: str) -> list[Command] | Refusal | None:
    """Commands for a command message, a Refusal when one of its lines doesn't
    parse, or None when the message is chat."""
    lines = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1)
             if line.strip()]
    if not lines or _line_parser(lines[0][1]) is None:
        return None
    commands: list[Command] = []
    for n, line in lines:
        found = _line_parser(line)
        if found is None:
            return Refusal(n, line, "not a command")
        parser, rest = found
        try:
            commands.append(parser(rest))
        except _Bad as e:
            return Refusal(n, line, str(e))
    return commands
