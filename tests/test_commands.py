"""Approval-command parsing (GLOSSARY: Approval command)."""

import pytest

from linkding_mcp.commands import (
    Approve, ApproveAll, NoTag, Refusal, Reject, Revise, parse,
)


def commands(text):
    parsed = parse(text)
    assert isinstance(parsed, list), parsed
    return [line.command for line in parsed]


@pytest.mark.parametrize("text,expected", [
    ("approve 41", [Approve((41,))]),
    ("approve 41 42", [Approve((41, 42))]),
    ("approve #41 42", [Approve((41, 42))]),
    ("  APPROVE   #41  ", [Approve((41,))]),
    ("Approve\t41", [Approve((41,))]),
    ("approve 41 41 #41", [Approve((41,))]),
    ("\n\napprove 41\n\nApprove 42 43\n", [Approve((41,)), Approve((42, 43))]),
    ("approve 41\r\napprove 42", [Approve((41,)), Approve((42,))]),
    ("approve all", [ApproveAll()]),
    ("  Approve   ALL ", [ApproveAll()]),
    ("reject 43", [Reject((43,))]),
    ("REJECT #43 44 43", [Reject((43, 44))]),
    ("reject 43 not a guide", [Reject((43,), "not a guide")]),
    ("reject 43 #44   Not a guide,  really ", [Reject((43, 44), "Not a guide,  really")]),
    ("reject 43 because 44 is better", [Reject((43,), "because 44 is better")]),
    ("reject 43 - not a guide", [Reject((43,), "not a guide")]),
    ("no tag gizmos", [NoTag("gizmos")]),
    ("No  Tag  #Gizmos", [NoTag("gizmos")]),
    ("42 tags: homelab, linux", [Revise(42, "tags", ("homelab", "linux"))]),
    ("#42 Tags:#Homelab,linux,, homelab", [Revise(42, "tags", ("homelab", "linux"))]),
    ("42 tag: homelab", [Revise(42, "tags", ("homelab",))]),
    ("42 title: Ice: a menu bar manager", [Revise(42, "title", "Ice: a menu bar manager")]),
    ("#42 TITLE :  Ice  ", [Revise(42, "title", "Ice")]),
    ("42 description: A guide, in 3 parts.", [Revise(42, "description", "A guide, in 3 parts.")]),
    ("42 title:", [Revise(42, "title", "")]),
    ("42 description:  ", [Revise(42, "description", "")]),
    ("reject 43 not a guide\nno tag gizmos\n\n#42 tags: a, b\n42 title: T\napprove all",
     [Reject((43,), "not a guide"), NoTag("gizmos"), Revise(42, "tags", ("a", "b")),
      Revise(42, "title", "T"), ApproveAll()]),
])
def test_command_messages(text, expected):
    assert commands(text) == expected


def test_each_command_knows_its_line():
    first, second = parse("\napprove 41\n\n  reject 42 no  ")
    assert (first.no, first.text) == (2, "approve 41")
    assert (second.no, second.text) == (4, "reject 42 no")


@pytest.mark.parametrize("text", [
    "", "  \n ", "thanks!", "what is 41 about?", "please approve 41", "approved 41",
    "approve: 41", "41", "#41 approve", "reject: 43", "rejected 43",
    "no", "no thanks", "no tagging please", "notag gizmos", "No, tag it homelab",
    "42 is my favourite number", "42", "#42", "42 titles: x", "42 tags homelab",
    "tags: homelab", "42tags: homelab", "title: 42",
])
def test_chat_is_not_a_command_message(text):
    assert parse(text) is None


@pytest.mark.parametrize("text,line_no,line,reason", [
    ("approve", 1, "approve", "at least one proposal number"),
    ("approve of this?", 1, "approve of this?", '"of" is not a'),
    ("approve 41, 42", 1, "approve 41, 42", '"41," is not a proposal number'),
    ("approve 41 -2", 1, "approve 41 -2", '"-2" is not a proposal number'),
    ("approve #", 1, "approve #", "not a proposal number"),
    ("approve all 41", 1, "approve all 41", "approve all takes nothing else"),
    ("approve 41 all", 1, "approve 41 all", "approve all takes nothing else"),
    ("approve 41\n\nthanks!", 3, "thanks!", "not a command"),
    ("approve 41\nno thanks", 2, "no thanks", "not a command"),
    ("approve 41\n42", 2, "42", "not a command"),
    ("approve 41\n  approve 4x  \napprove", 2, "approve 4x", '"4x"'),
    ("reject", 1, "reject", "at least one proposal number"),
    ("reject not a guide", 1, "reject not a guide", "at least one proposal number"),
    ("reject all", 1, "reject all", "at least one proposal number"),
    ("reject 43, 44", 1, "reject 43, 44", "at least one proposal number"),
    ("no tag", 1, "no tag", "needs a tag"),
    ("no tag #", 1, "no tag #", "needs a tag"),
    ("no tag gizmos widgets", 1, "no tag gizmos widgets", "one tag per line"),
    ("no tag gizmos, widgets", 1, "no tag gizmos, widgets", "one tag per line"),
    ("42 tags:", 1, "42 tags:", "at least one tag"),
    ("42 tags: , #", 1, "42 tags: , #", "at least one tag"),
    ("42 tags: homelab linux", 1, "42 tags: homelab linux", "separate tags with commas"),
    ("approve 41\n42 tags homelab", 2, "42 tags homelab", "not a command"),
])
def test_a_bad_line_refuses_the_message(text, line_no, line, reason):
    refusal = parse(text)
    assert isinstance(refusal, Refusal)
    assert (refusal.line_no, refusal.line) == (line_no, line)
    assert reason in refusal.reason
    assert line in str(refusal) and reason in str(refusal)
