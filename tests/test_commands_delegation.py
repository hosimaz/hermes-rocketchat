"""The ``!command`` alias (commands.py) and the delegation protocol (delegation.py)."""
from __future__ import annotations

import sys
import types

import pytest

from plugins.rocketchat import commands
from plugins.rocketchat.delegation import (
    RESULT,
    TASK,
    build_envelope,
    is_bot_sender,
    new_delegation_id,
    parse_envelope,
)


@pytest.fixture
def known_commands(monkeypatch):
    fake = types.ModuleType("hermes_cli.commands")
    fake.is_gateway_known_command = lambda name: name in {"new", "approve", "deny", "stop", "model"}
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", fake)
    skills = types.ModuleType("agent.skill_commands")
    skills.get_skill_commands = lambda: {"/deploy-check": object()}
    monkeypatch.setitem(sys.modules, "agent.skill_commands", skills)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("!approve", "/approve"),
        ("!approve always", "/approve always"),
        ("!NEW", "/new"),
        ("!deploy_check now", "/deploy-check now"),   # skill command, _ -> -
        ("!important note", "!important note"),        # not a command: stays text
        ("!!!", "!!!"),
        ("hello !new", "hello !new"),                  # only at position 0
        ("/new", "/new"),
        ("", ""),
    ],
)
def test_bang_alias(known_commands, text, expected):
    assert commands.normalize_bang_command(text) == expected


def test_bang_alias_is_inert_when_command_registry_is_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", None)
    monkeypatch.setitem(sys.modules, "agent.skill_commands", None)
    assert commands.normalize_bang_command("!new") == "!new"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("@agent-1 /new", "/new"),
        ("@Agent-1, !approve", "!approve"),
        ("@agent-1 hello", "@agent-1 hello"),   # not a command: leave the text alone
        ("/new", "/new"),
    ],
)
def test_strip_leading_mention_only_exposes_commands(text, expected):
    assert commands.strip_leading_mention(text, "agent-1") == expected


def test_envelope_round_trip():
    did = new_delegation_id()
    wire = build_envelope(TASK, did, "summarise #ops")
    assert parse_envelope(wire) == (TASK, did, "summarise #ops")
    assert parse_envelope(build_envelope(RESULT, did, "done")) == (RESULT, did, "done")


def test_envelope_is_wire_compatible_with_halfbit_plugin():
    did = "0" * 32
    assert build_envelope(TASK, did, "x") == f"[hermes-delegation:v1:task:{did}]\nx"


@pytest.mark.parametrize(
    "text",
    ["plain text", "[hermes-delegation:v1:task:nothex]\nx", " [hermes-delegation:v1:task:" + "0" * 32 + "]", None],
)
def test_ordinary_text_is_not_protocol(text):
    kind, did, _ = parse_envelope(text)
    assert kind is None and did is None


def test_build_envelope_validates():
    with pytest.raises(ValueError):
        build_envelope("other", "0" * 32, "x")
    with pytest.raises(ValueError):
        build_envelope(TASK, "short", "x")


@pytest.mark.parametrize(
    "msg,peers,expected",
    [
        ({"bot": True, "u": {"_id": "B"}}, (), True),
        ({"bot": {"i": "integration"}, "u": {"_id": "B"}}, (), True),
        ({"alias": "CI", "u": {"_id": "B"}}, (), True),
        ({"u": {"_id": "B", "roles": ["user", "bot"]}}, (), True),
        ({"u": {"_id": "B", "username": "agent-2"}}, ("@Agent-2",), True),
        ({"u": {"_id": "PEERID", "username": "x"}}, ("PEERID",), True),
        ({"u": {"_id": "H", "username": "alice"}}, ("agent-2",), False),
        ("nope", (), False),
    ],
)
def test_bot_sender_detection(msg, peers, expected):
    assert is_bot_sender(msg, peers) is expected
