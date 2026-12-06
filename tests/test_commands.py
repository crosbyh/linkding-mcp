"""Approval-command parsing (GLOSSARY: Approval command)."""

import pytest

from linkding_mcp.commands import Approve, Refusal, parse


@pytest.mark.parametrize("text,expected", [
    ("approve 41", [Approve((41,))]),
    ("approve 41 42", [Approve((41, 42))]),
    ("approve #41 42", [Approve((41, 42))]),
    ("  APPROVE   #41  ", [Approve((41,))]),
    ("Approve\t41", [Approve((41,))]),
    ("approve 41 41 #41", [Approve((41,))]),
    ("\n\napprove 41\n\nApprove 42 43\n", [Approve((41,)), Approve((42, 43))]),
    ("approve 41\r\napprove 42", [Approve((41,)), Approve((42,))]),
])
def test_command_messages(text, expected):
    assert parse(text) == expected


@pytest.mark.parametrize("text", [
    "", "  \n ", "thanks!", "what is 41 about?", "please approve 41", "approved 41",
    "approve: 41", "41", "#41 approve",
    # forms #31 adds; chat until then
    "reject 43 not a guide", "no tag gizmos", "42 tags: homelab, linux",
])
def test_chat_is_not_a_command_message(text):
    assert parse(text) is None


@pytest.mark.parametrize("text,line_no,line,reason", [
    ("approve", 1, "approve", "at least one proposal number"),
    ("approve of this, nice work", 1, "approve of this, nice work", '"of" is not a'),
    ("approve 41, 42", 1, "approve 41, 42", '"41," is not a proposal number'),
    ("approve 41 -2", 1, "approve 41 -2", '"-2" is not a proposal number'),
    ("approve #", 1, "approve #", "not a proposal number"),
    ("approve all", 1, "approve all", "isn't supported yet"),
    ("approve 41\n\nthanks!", 3, "thanks!", "not a command"),
    ("approve 41\nreject 42", 2, "reject 42", "not a command"),
    ("approve 41\n  approve 4x  \napprove", 2, "approve 4x", '"4x"'),
])
def test_a_bad_line_refuses_the_message(text, line_no, line, reason):
    refusal = parse(text)
    assert isinstance(refusal, Refusal)
    assert (refusal.line_no, refusal.line) == (line_no, line)
    assert reason in refusal.reason
    assert line in str(refusal) and reason in str(refusal)
