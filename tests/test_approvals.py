"""Exec approvals (2.3.0): the plugin posts the prompt, so while it waits an
unmentioned "!approve" / "!deny" in its thread reaches the bot, and a ✅ / ❌
reaction on the prompt stands for the typed command from that user."""
from __future__ import annotations

import asyncio
import sys
import types

import pytest

from gateway.platforms.base import BasePlatformAdapter, MessageType, SendResult
from plugins.rocketchat.adapter import RocketChatAdapter

SESSION = "agent:main:rocketchat:channel:ROOM1:T1"


def _msg(_id="M1", rid="ROOM1", uid="USER7", text="hello", username="alice", **extra):
    base = {"_id": _id, "rid": rid, "msg": text, "u": {"_id": uid, "username": username}}
    base.update(extra)
    return base


class _StubDDP:
    async def resolve_chat_type(self, rid, meta=None):
        return "channel"

    def cached_room_type(self, rid):
        return "channel"


class _REST:
    def __init__(self):
        self.sent = []
        self.reactions = []
        self.gets = []
        self.users = {}

    async def post_raw(self, path, payload=None, **_kw):
        if path == "chat.react":
            self.reactions.append((payload["messageId"], payload["emoji"], payload["shouldReact"]))
            return 200, {"success": True}
        message = dict(payload["message"])
        self.sent.append(message)
        return 200, {"success": True, "message": message}

    async def get(self, path, params=None):
        self.gets.append((path, dict(params or {})))
        uid = self.users.get((params or {}).get("username"))
        return {"user": {"_id": uid}} if uid else {}

    async def room_info(self, rid):
        return {"name": "general"}

    async def get_message(self, msg_id):
        return {"_id": msg_id, "msg": "root", "u": {"_id": "USER9"}}

    async def get_thread_messages(self, tmid, count=20, *, newest_first=True):
        return []

    async def download(self, url, *, max_bytes, **_kw):
        return b""


@pytest.fixture
def blocking(monkeypatch):
    """The session keys Hermes holds a blocking approval for."""
    commands = types.ModuleType("hermes_cli.commands")
    commands.is_gateway_known_command = lambda name: name in {"new", "approve", "deny", "stop"}
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", commands)
    waiting = set()
    monkeypatch.setattr(
        sys.modules["tools.approval"], "has_blocking_approval", lambda key: key in waiting, raising=False
    )
    return waiting


def _adapter(rc_config):
    a = RocketChatAdapter(rc_config)
    a._ddp = _StubDDP()
    a._rest = _REST()
    a._bot_user_id = "BOTUSERID01"
    a._bot_username = "agent-1"
    a._strict_mention = True  # the default: every turn needs a mention
    a.handled_events = []

    async def _capture(event):
        a.handled_events.append(event)

    a.handle_message = _capture
    return a


def _post_prompt(run_async, a, *, thread="T1", session=SESSION, **kw):
    async def go():
        result = await a.send_exec_approval(
            chat_id="ROOM1",
            command="rm -rf build",
            session_key=session,
            description="recursive delete",
            metadata={"thread_id": thread} if thread else None,
            **kw,
        )
        await asyncio.sleep(0)  # let the seeded reactions go out
        return result

    return run_async(go())


def _reacted(prompt_id, reactions, rid="ROOM1", tmid="T1"):
    """The prompt document as Rocket.Chat re-sends it after a reaction."""
    doc = _msg(_id=prompt_id, rid=rid, text="⚠️ …", uid="BOTUSERID01", username="agent-1", tmid=tmid)
    doc["reactions"] = {code: {"usernames": list(users)} for code, users in reactions.items()}
    return doc


# --------------------------------------------------------------------------- #
# the prompt
# --------------------------------------------------------------------------- #
def test_prompt_is_posted_in_the_thread_with_both_ways_to_answer(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    result = _post_prompt(run_async, a)
    assert result.success
    sent = a._rest.sent[0]
    assert sent["tmid"] == "T1"
    assert "rm -rf build" in sent["msg"] and "recursive delete" in sent["msg"]
    assert "`!approve`" in sent["msg"] and "`!deny`" in sent["msg"]
    assert "no @mention needed" in sent["msg"]
    assert "react ✅" in sent["msg"]
    assert "`!approve session`" in sent["msg"] and "`!approve always`" in sent["msg"]
    assert a._rest.reactions == [
        (result.message_id, ":white_check_mark:", True),
        (result.message_id, ":x:", True),
    ]


def test_prompt_offers_only_the_choices_hermes_allows(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    _post_prompt(run_async, a, allow_permanent=False)
    assert "`!approve session`" in a._rest.sent[0]["msg"]
    assert "`!approve always`" not in a._rest.sent[0]["msg"]
    _post_prompt(run_async, a, smart_denied=True)
    assert "Smart DENY" in a._rest.sent[1]["msg"]
    assert "`!approve session`" not in a._rest.sent[1]["msg"]


def test_newer_hermes_renders_its_shared_prompt_through_the_hook(run_async, rc_config, blocking, monkeypatch):
    """Hermes >= 0.21 builds the text and choice set and calls _send_exec_approval_prompt."""
    calls = []

    async def base_send_exec_approval(self, chat_id, command, session_key, description="dangerous command",
                                      metadata=None, allow_permanent=True, allow_session=True,
                                      smart_denied=False):
        calls.append(command)
        prompt = types.SimpleNamespace(
            chat_id=chat_id, session_key=session_key, metadata=metadata,
            text="⚠️ Shared text\n```\nrm -rf build\n```", choices=["once", "session", "deny"],
        )
        return await self._send_exec_approval_prompt(prompt)

    async def base_hook(self, prompt):
        return SendResult(success=False, error="Not supported")

    monkeypatch.setattr(BasePlatformAdapter, "send_exec_approval", base_send_exec_approval, raising=False)
    monkeypatch.setattr(BasePlatformAdapter, "_send_exec_approval_prompt", base_hook, raising=False)
    a = _adapter(rc_config)
    result = _post_prompt(run_async, a)
    assert calls == ["rm -rf build"]
    assert result.success
    msg = a._rest.sent[0]["msg"]
    assert msg.startswith("⚠️ Shared text")
    assert "`!approve session`" in msg and "`!approve always`" not in msg
    assert result.message_id in a._approval_prompts


def test_a_new_prompt_replaces_the_sessions_older_one(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    first = _post_prompt(run_async, a).message_id
    second = _post_prompt(run_async, a).message_id
    assert list(a._approval_prompts) == [second]
    assert first != second


# --------------------------------------------------------------------------- #
# typed replies without a mention
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", ["!approve", "!deny", "!approve session", "!deny not now", "!APPROVE"])
def test_unmentioned_answer_reaches_the_bot_while_an_approval_waits(run_async, rc_config, blocking, text):
    a = _adapter(rc_config)
    _post_prompt(run_async, a)
    blocking.add(SESSION)
    run_async(a._handle_inbound(_msg(_id="R1", text=text, tmid="T1")))
    assert len(a.handled_events) == 1
    assert a.handled_events[0].message_type == MessageType.COMMAND
    assert a.handled_events[0].text.lower().startswith(("/approve", "/deny"))


def test_unmentioned_answer_is_ignored_when_nothing_waits(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    _post_prompt(run_async, a)  # posted, but already answered/timed out: nothing blocking
    run_async(a._handle_inbound(_msg(_id="R1", text="!approve", tmid="T1")))
    assert a.handled_events == []
    assert a._approval_prompts == {}  # forgotten once Hermes says it is over


def test_unmentioned_answer_in_another_thread_is_ignored(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    _post_prompt(run_async, a)
    blocking.add(SESSION)
    run_async(a._handle_inbound(_msg(_id="R1", text="!approve", tmid="OTHER")))
    run_async(a._handle_inbound(_msg(_id="R2", text="!approve")))  # top level of the room
    run_async(a._handle_inbound(_msg(_id="R3", rid="ROOM2", text="!approve", tmid="T1")))
    assert a.handled_events == []


@pytest.mark.parametrize("text", ["!new", "!stop", "approve", "ok go ahead", "!approved", "please !approve"])
def test_only_approve_and_deny_skip_the_mention(run_async, rc_config, blocking, text):
    a = _adapter(rc_config)
    _post_prompt(run_async, a)
    blocking.add(SESSION)
    run_async(a._handle_inbound(_msg(_id="R1", text=text, tmid="T1")))
    assert a.handled_events == []


def test_a_peer_bot_still_needs_a_mention(run_async, rc_config, blocking, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_BOT_PEERS", "agent-2")
    a = _adapter(rc_config)
    a._bot_peers = RocketChatAdapter(rc_config)._bot_peers
    _post_prompt(run_async, a)
    blocking.add(SESSION)
    run_async(a._handle_inbound(_msg(_id="R1", text="!approve", tmid="T1", username="agent-2")))
    assert a.handled_events == []


def test_flat_reply_mode_answers_at_the_room_level(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    a._reply_mode = "flat"
    _post_prompt(run_async, a)
    assert "tmid" not in a._rest.sent[0]
    blocking.add(SESSION)
    run_async(a._handle_inbound(_msg(_id="R1", text="!deny")))
    assert len(a.handled_events) == 1


# --------------------------------------------------------------------------- #
# reactions
# --------------------------------------------------------------------------- #
def test_check_reaction_is_the_typed_approve_from_that_user(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    a._rest.users["alice"] = "USER7"
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    run_async(a._on_approval_prompt_update(
        _reacted(prompt_id, {":white_check_mark:": ["agent-1", "alice"], ":x:": ["agent-1"]})
    ))
    event = a.handled_events[-1]
    assert event.text == "/approve"
    assert event.message_type == MessageType.COMMAND
    assert event.source.user_id == "USER7"
    assert event.source.thread_id == "T1"
    assert event.message_id == prompt_id  # the confirmation lands in the prompt's thread
    assert prompt_id not in a._reactable  # no hourglass on the bot's own prompt
    assert a._rest.gets == [("users.info", {"username": "alice"})]


def test_cross_reaction_denies(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    a._rest.users["alice"] = "USER7"
    run_async(a._on_approval_prompt_update(_reacted(prompt_id, {":x:": ["agent-1", "alice"]})))
    assert [e.text for e in a.handled_events] == ["/deny"]


def test_the_bots_own_seed_reactions_answer_nothing(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    run_async(a._on_approval_prompt_update(
        _reacted(prompt_id, {":white_check_mark:": ["agent-1"], ":x:": ["agent-1"]})
    ))
    assert a.handled_events == []


def test_a_reaction_is_acted_on_once(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    a._rest.users["alice"] = "USER7"
    doc = _reacted(prompt_id, {":white_check_mark:": ["agent-1", "alice"]})
    run_async(a._on_approval_prompt_update(doc))
    run_async(a._on_approval_prompt_update(doc))  # re-sent (another reaction, an edit…)
    assert len(a.handled_events) == 1


def test_reaction_after_the_approval_ended_does_nothing(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    a._rest.users["alice"] = "USER7"
    run_async(a._on_approval_prompt_update(_reacted(prompt_id, {":white_check_mark:": ["alice"]})))
    assert a.handled_events == []
    assert prompt_id not in a._approval_prompts


def test_other_emoji_and_other_messages_are_ignored(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    a._rest.users["alice"] = "USER7"
    run_async(a._on_approval_prompt_update(_reacted(prompt_id, {":thumbsup:": ["alice"]})))
    run_async(a._on_approval_prompt_update(_reacted("NOT_A_PROMPT", {":white_check_mark:": ["alice"]})))
    assert a.handled_events == []


def test_a_reactor_who_cannot_be_looked_up_answers_nothing(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    run_async(a._on_approval_prompt_update(_reacted(prompt_id, {":white_check_mark:": ["ghost"]})))
    assert a.handled_events == []


def test_reaction_from_a_blocked_user_is_dropped_by_the_allowlist(run_async, rc_config, blocking):
    a = _adapter(rc_config)
    prompt_id = _post_prompt(run_async, a).message_id
    blocking.add(SESSION)
    a._rest.users["mallory"] = "USER666"
    a._allowlist = types.SimpleNamespace(is_allowed=lambda uid: uid != "USER666",
                                         audit_blocked=lambda *a_, **k: None)
    run_async(a._on_approval_prompt_update(_reacted(prompt_id, {":white_check_mark:": ["mallory"]})))
    assert a.handled_events == []


# --------------------------------------------------------------------------- #
# realtime: reactions on a watched prompt reach the adapter
# --------------------------------------------------------------------------- #
def test_ddp_hands_watched_prompt_updates_to_the_adapter(run_async, make_ddp):
    seen, received = [], []

    async def on_watched(msg):
        seen.append(msg["_id"])

    async def on_message(msg, meta=None):
        received.append(msg["_id"])

    ddp = make_ddp(on_message=on_message)
    ddp._watched = {"P1": object()}
    ddp._on_watched = on_watched

    async def feed():
        # the bot's own prompt, re-sent with a reaction: normally dropped twice over
        await ddp._classify_and_dispatch(_reacted("P1", {":white_check_mark:": ["alice"]}) | {
            "u": {"_id": "BOTUSERID01", "username": "agent-1"}})
        await ddp._classify_and_dispatch(_reacted("OTHER", {":white_check_mark:": ["alice"]}))
        await ddp.drain()

    run_async(feed())
    assert seen == ["P1"]
    assert received == []
