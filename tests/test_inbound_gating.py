"""Adapter inbound gating added in v2: membership, room type, delegation, bot
policy, typed commands, and the gateway-authorization preflight."""
from __future__ import annotations

import sys
import types

import pytest

from gateway.platforms.base import MessageType
from plugins.rocketchat.adapter import RocketChatAdapter
from plugins.rocketchat.delegation import RESULT, TASK, build_envelope

DID = "a" * 32


def _msg(_id="M1", rid="ROOM1", uid="USER7", text="hello", **extra):
    base = {"_id": _id, "rid": rid, "msg": text, "u": {"_id": uid, "username": "alice"}}
    base.update(extra)
    return base


class _StubDDP:
    def __init__(self, chat_type="channel"):
        self.chat_type = chat_type
        self.calls = []

    async def resolve_chat_type(self, rid, meta=None):
        self.calls.append((rid, meta))
        return self.chat_type

    def cached_room_type(self, rid):
        return self.chat_type


class _REST:
    def __init__(self):
        self.room_info_calls = []
        self.downloads = []
        self.thread_calls = 0
        self.posts = []

    async def room_info(self, rid):
        self.room_info_calls.append(rid)
        return {"name": "general"}

    async def download(self, url, *, max_bytes, **_kw):
        self.downloads.append(url)
        return b"\x89PNG\r\n\x1a\nfake"

    async def get_message(self, msg_id):
        self.thread_calls += 1
        return {"_id": msg_id, "msg": "root", "u": {"_id": "USER9"}}

    async def get_thread_messages(self, tmid, count=20, *, newest_first=True):
        self.thread_calls += 1
        return []

    async def post_raw(self, path, payload=None, **_kw):
        self.posts.append((path, payload))
        return 200, {"success": True, "message": {"_id": "SENT"}}


def _adapter(rc_config, chat_type="channel"):
    a = RocketChatAdapter(rc_config)
    a._ddp = _StubDDP(chat_type)
    a._rest = _REST()
    a._bot_user_id = "BOTUSERID01"
    a._bot_username = "agent-1"
    a._strict_mention = False  # these tests exercise the thread bypass
    a.handled_events = []

    async def _capture(event):
        a.handled_events.append(event)

    a.handle_message = _capture
    return a


# --------------------------------------------------------------------------- #
# membership + room type
# --------------------------------------------------------------------------- #
def test_unjoined_public_room_is_ignored(run_async, rc_config):
    a = _adapter(rc_config)
    meta = {"roomParticipant": False, "roomType": "c", "roomName": "random"}
    run_async(a._handle_inbound(_msg(text="@agent-1 hi"), meta))
    assert a.handled_events == []


def test_membership_requirement_can_be_disabled(run_async, rc_config):
    a = _adapter(rc_config)
    a._require_membership = False
    meta = {"roomParticipant": False, "roomType": "c", "roomName": "random"}
    run_async(a._handle_inbound(_msg(text="@agent-1 hi"), meta))
    assert len(a.handled_events) == 1


def test_unknown_room_type_drops_instead_of_guessing(run_async, rc_config):
    a = _adapter(rc_config)
    a._ddp.chat_type = None
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.handled_events == []


def test_room_name_comes_from_stream_metadata(run_async, rc_config):
    a = _adapter(rc_config)
    meta = {"roomParticipant": True, "roomType": "c", "roomName": "ops"}
    run_async(a._handle_inbound(_msg(text="@agent-1 hi"), meta))
    assert a.handled_events[0].source.chat_name == "ops"
    assert a._rest.room_info_calls == []  # no REST round trip
    assert a._ddp.calls == [("ROOM1", meta)]


# --------------------------------------------------------------------------- #
# delegation
# --------------------------------------------------------------------------- #
def test_delegated_task_runs_without_gateway_control(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "/restart now"))))
    ev = a.handled_events[0]
    assert ev.text == "/restart now"
    assert ev.allow_gateway_control is False
    assert ev.message_type == MessageType.TEXT
    assert a._delegation_threads["ROOM1:M1"] == DID  # keyed by the task's own thread


def test_final_reply_to_a_delegated_task_is_a_terminal_result(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "do it"))))
    run_async(a.send("ROOM1", "all done", metadata={"thread_id": "M1", "notify": True}))
    sent = a._rest.posts[-1][1]["message"]["msg"]
    assert sent.startswith(f"[hermes-delegation:v1:result:{DID}]\n")
    assert sent.endswith("all done")


def test_progress_and_interim_messages_are_not_results(run_async, rc_config):
    """Only the reply the gateway marks notify is the answer (review finding 2b)."""
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "do it"))))
    run_async(a.send("ROOM1", "running terminal…", metadata={"thread_id": "M1"}))
    assert a._rest.posts[-1][1]["message"]["msg"] == "running terminal…"


def test_concurrent_tasks_keep_their_results_apart(run_async, rc_config):
    """Task B arriving while A runs must not relabel A's answer (review finding 2a)."""
    a = _adapter(rc_config, chat_type="dm")
    did_b = "b" * 32
    run_async(a._handle_inbound(_msg(_id="TA", text=build_envelope(TASK, DID, "task A"))))
    run_async(a._handle_inbound(_msg(_id="TB", text=build_envelope(TASK, did_b, "task B"))))
    run_async(a.send("ROOM1", "answer A", metadata={"thread_id": "TA", "notify": True}))
    run_async(a.send("ROOM1", "answer B", metadata={"thread_id": "TB", "notify": True}))
    first, second = (p[1]["message"]["msg"] for p in a._rest.posts[-2:])
    assert first.startswith(f"[hermes-delegation:v1:result:{DID}]") and first.endswith("answer A")
    assert second.startswith(f"[hermes-delegation:v1:result:{did_b}]") and second.endswith("answer B")


def test_delegation_results_never_start_a_turn(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text=build_envelope(RESULT, DID, "done"))))
    assert a.handled_events == []


def test_envelopes_are_plain_text_in_channels(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    text = "@agent-1 " + build_envelope(RESULT, DID, "x")
    run_async(a._handle_inbound(_msg(text=text)))
    assert len(a.handled_events) == 1
    assert a.handled_events[0].allow_gateway_control is True


def test_delegated_task_from_a_bot_peer_is_accepted(run_async, rc_config, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_BOT_PEERS", "agent-2")
    a = RocketChatAdapter(rc_config)
    b = _adapter(rc_config, chat_type="dm")
    b._bot_peers = a._bot_peers
    msg = _msg(text=build_envelope(TASK, DID, "check the deploy"))
    msg["u"]["username"] = "agent-2"
    run_async(b._handle_inbound(msg))
    assert b.handled_events[0].text == "check the deploy"
    assert b.handled_events[0].source.is_bot is True


# --------------------------------------------------------------------------- #
# bot policy
# --------------------------------------------------------------------------- #
def test_peer_bot_plain_dm_is_ignored(run_async, rc_config, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_BOT_PEERS", "agent-2")
    a = _adapter(rc_config, chat_type="dm")
    a._bot_peers = frozenset({"agent-2"})
    msg = _msg(text="thanks!")
    msg["u"]["username"] = "agent-2"
    run_async(a._handle_inbound(msg))
    assert a.handled_events == []


def test_bot_broadcast_never_counts_as_a_mention(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a._respond_to_all_here = True
    run_async(a._handle_inbound(_msg(text="@all deploy done", bot=True, mentions=[{"_id": "all"}])))
    assert a.handled_events == []


def test_bot_gets_no_thread_bypass(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a._bot_thread_roots["ROOT1"] = None  # a thread the bot is part of
    run_async(a._handle_inbound(_msg(text="ack", tmid="ROOT1", bot=True)))
    assert a.handled_events == []
    run_async(a._handle_inbound(_msg(_id="M2", text="ack", tmid="ROOT1")))  # a person does
    assert len(a.handled_events) == 1


# --------------------------------------------------------------------------- #
# typed commands
# --------------------------------------------------------------------------- #
@pytest.fixture
def known_commands(monkeypatch):
    fake = types.ModuleType("hermes_cli.commands")
    fake.is_gateway_known_command = lambda name: name in {"new", "approve", "stop"}
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", fake)


def test_bang_command_reaches_the_gateway_as_slash(run_async, rc_config, known_commands):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="!approve")))
    ev = a.handled_events[0]
    assert ev.text == "/approve"
    assert ev.message_type == MessageType.COMMAND


def test_mention_then_bang_command_in_a_channel(run_async, rc_config, known_commands):
    a = _adapter(rc_config, chat_type="channel")
    run_async(a._handle_inbound(_msg(text="@agent-1 !new")))
    assert a.handled_events[0].text == "/new"


def test_dm_addressee_prefix_does_not_hide_a_command(run_async, rc_config, known_commands):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="@agent-1 /stop")))
    assert a.handled_events[0].text == "/stop"
    assert a.handled_events[0].message_type == MessageType.COMMAND


def test_ordinary_exclamation_stays_text(run_async, rc_config, known_commands):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="!important: read this")))
    assert a.handled_events[0].text == "!important: read this"
    assert a.handled_events[0].message_type == MessageType.TEXT


def test_typed_command_prefix_is_bang():
    assert RocketChatAdapter.typed_command_prefix == "!"


# --------------------------------------------------------------------------- #
# gateway-authorization preflight
# --------------------------------------------------------------------------- #
class _Runner:
    def __init__(self, allowed):
        self.allowed = allowed
        self.asked = []

    def _is_user_authorized(self, source):
        self.asked.append(source.user_id)
        return self.allowed


def test_unauthorized_sender_gets_text_only_dispatch(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a.gateway_runner = _Runner(False)
    msg = _msg(text="@agent-1 look", tmid="ROOT1", file={"_id": "F1", "name": "x.png", "type": "image/png"})
    run_async(a._handle_inbound(msg))
    ev = a.handled_events[0]
    assert ev.media_urls in ([], None)
    assert a._rest.downloads == []      # no credentialed download
    assert a._rest.thread_calls == 0    # no thread history fetch
    assert "ROOT1" not in a._mentioned_threads
    assert a.gateway_runner.asked == ["USER7"]


def test_authorized_sender_gets_the_full_pipeline(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a.gateway_runner = _Runner(True)
    msg = _msg(text="@agent-1 look", tmid="ROOT1", file={"_id": "F1", "name": "x.png", "type": "image/png"})
    run_async(a._handle_inbound(msg))
    ev = a.handled_events[0]
    assert ev.media_urls and ev.media_types == ["image/png"]
    assert a._rest.downloads and a._rest.thread_calls >= 1
    assert "ROOT1" in a._mentioned_threads


def test_source_aware_checker_is_preferred(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")

    class _Runner2(_Runner):
        def _is_user_authorized_for_source(self, source):
            self.asked.append(("for_source", source.user_id))
            return True

    a.gateway_runner = _Runner2(False)
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.gateway_runner.asked == [("for_source", "USER7")]


def test_bot_messages_all_gives_bots_the_same_gating_as_people(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a._bot_messages = "all"
    a._bot_thread_roots["ROOT1"] = None
    run_async(a._handle_inbound(_msg(text="ack", tmid="ROOT1", bot=True)))
    assert len(a.handled_events) == 1


def test_a_person_in_a_flat_dm_ends_the_delegation_exchange(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    a._reply_mode = "flat"
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "do it"))))
    assert "ROOM1:" in a._delegation_threads
    run_async(a._handle_inbound(_msg(_id="M2", text="hey, a normal question")))
    assert "ROOM1:" not in a._delegation_threads
    run_async(a.send("ROOM1", "plain answer", metadata={"notify": True}))
    assert a._rest.posts[-1][1]["message"]["msg"] == "plain answer"


def test_a_person_in_a_threaded_dm_gets_plain_replies(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "do it"))))
    run_async(a._handle_inbound(_msg(_id="M2", text="hey, a normal question")))
    run_async(a.send("ROOM1", "plain answer", metadata={"thread_id": "M2", "notify": True}))
    assert a._rest.posts[-1][1]["message"]["msg"] == "plain answer"
    assert a._delegation_threads["ROOM1:M1"] == DID  # the task's own thread is unaffected


# --------------------------------------------------------------------------- #
# delegation results come home (and only from the right DM)
# --------------------------------------------------------------------------- #
@pytest.fixture
def ledger(monkeypatch):
    from plugins.rocketchat import delegation

    fresh = delegation.DelegationLedger()
    monkeypatch.setattr(delegation, "LEDGER", fresh)
    import plugins.rocketchat.adapter as adapter_mod

    monkeypatch.setattr(adapter_mod, "LEDGER", fresh)
    return fresh


def test_result_is_posted_back_where_the_task_was_asked(run_async, rc_config, ledger):
    ledger.record(DID, dm_room="DMPEER", peer="agent-2", origin_room="OPS", origin_thread="T1")
    a = _adapter(rc_config, chat_type="dm")
    msg = _msg(rid="DMPEER", text=build_envelope(RESULT, DID, "deploy is green"))
    msg["u"]["username"] = "agent-2"
    run_async(a._handle_inbound(msg))
    assert a.handled_events == []                      # never a turn
    path, payload = a._rest.posts[-1]
    assert path == "chat.sendMessage"
    assert payload["message"]["rid"] == "OPS" and payload["message"]["tmid"] == "T1"
    assert "@agent-2" in payload["message"]["msg"] and "deploy is green" in payload["message"]["msg"]


def test_result_from_another_room_is_not_relayed(run_async, rc_config, ledger):
    ledger.record(DID, dm_room="DMPEER", peer="agent-2", origin_room="OPS")
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(rid="SOMEOTHERDM", text=build_envelope(RESULT, DID, "fake"))))
    assert a._rest.posts == [] and a.handled_events == []


def test_result_relay_does_not_need_the_peer_on_the_allowlist(run_async, rc_config, ledger):
    ledger.record(DID, dm_room="DMPEER", peer="agent-2", origin_room="OPS")
    a = _adapter(rc_config, chat_type="dm")

    class _DenyAll:
        def is_allowed(self, uid, username=None):
            return False

        def audit_blocked(self, *a, **k):
            raise AssertionError("a verified result is not an access request")

    a._allowlist = _DenyAll()
    run_async(a._handle_inbound(_msg(rid="DMPEER", text=build_envelope(RESULT, DID, "ok"))))
    assert a._rest.posts and a._rest.posts[-1][1]["message"]["rid"] == "OPS"


def test_failing_authorization_check_fails_closed(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")

    class _Broken:
        def _is_user_authorized(self, source):
            raise RuntimeError("store unavailable")

    a.gateway_runner = _Broken()
    run_async(a._handle_inbound(_msg(text="look", file={"_id": "F1", "name": "x.png", "type": "image/png"})))
    assert a.handled_events[0].media_urls in ([], None)
    assert a._rest.downloads == []



# --------------------------------------------------------------------------- #
# correctness review: addressed-only audit, command exposure, reactions
# --------------------------------------------------------------------------- #
class _Allowlist:
    def __init__(self):
        self.blocked = []

    def is_allowed(self, uid, username=None):
        return False

    def audit_blocked(self, u, rid, text, is_dm):
        self.blocked.append((rid, is_dm))


def test_blocked_chatter_in_unjoined_rooms_is_not_audited(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a._allowlist = _Allowlist()
    pings = []
    a._spawn_blocked_notification = lambda u, t: pings.append(t)
    run_async(a._handle_inbound(_msg(text="lunch anyone?"), {"roomParticipant": False, "roomType": "c"}))
    run_async(a._handle_inbound(_msg(text="lunch?"), {"roomParticipant": True, "roomType": "c"}))
    assert a._allowlist.blocked == [] and pings == []
    assert a.handled_events == []


def test_blocked_dm_or_mention_is_audited(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel")
    a._allowlist = _Allowlist()
    pings = []
    a._spawn_blocked_notification = lambda u, t: pings.append(t)
    run_async(a._handle_inbound(_msg(rid="DM9", text="hi"), {"roomParticipant": True, "roomType": "d"}))
    run_async(a._handle_inbound(_msg(text="@agent-1 help"), {"roomParticipant": True, "roomType": "c"}))
    assert a._allowlist.blocked == [("DM9", True), ("ROOM1", False)]
    assert len(pings) == 2 and a.handled_events == []


def test_mention_comma_command_is_a_command(run_async, rc_config, known_commands):
    a = _adapter(rc_config, chat_type="channel")
    run_async(a._handle_inbound(_msg(text="@agent-1, !new")))
    assert a.handled_events[0].text == "/new"
    assert a.handled_events[0].message_type == MessageType.COMMAND


class _Event:
    def __init__(self, message_id):
        self.message_id = message_id


class _Outcome:
    name = "SUCCESS"


def test_no_reactions_for_senders_the_gateway_rejects(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    a.gateway_runner = _Runner(False)
    run_async(a._handle_inbound(_msg(_id="STRANGER", text="hi")))
    run_async(a.on_processing_start(_Event("STRANGER")))
    run_async(a.on_processing_complete(_Event("STRANGER"), _Outcome()))
    run_async(a._reactions_idle())
    assert [p for p in a._rest.posts if p[0] == "chat.react"] == []


def test_reactions_never_block_the_turn(run_async, rc_config):
    """The hook returns before chat.react completes; calls are quick (no 429 sleep)."""
    import asyncio

    a = _adapter(rc_config, chat_type="dm")
    gate = asyncio.Event()
    calls = []

    async def slow_post(path, payload=None, **kw):
        calls.append((payload["emoji"], payload["shouldReact"], kw.get("quick")))
        await gate.wait()
        return 200, {}

    a._rest.post_raw = slow_post
    run_async(a._handle_inbound(_msg(_id="OK1", text="hi")))

    async def turn():
        await asyncio.wait_for(a.on_processing_start(_Event("OK1")), timeout=1)  # not blocked
        await asyncio.wait_for(a.on_processing_complete(_Event("OK1"), _Outcome()), timeout=1)
        gate.set()
        await a._reactions_idle()

    run_async(turn())
    assert calls == [(":hourglass_flowing_sand:", True, True), (":hourglass_flowing_sand:", False, True)]


# --------------------------------------------------------------------------- #
# private conversations (ROCKETCHAT_DM_POLICY)
# --------------------------------------------------------------------------- #
def _dm_adapter(rc_config, allowed=("bob",)):
    a = _adapter(rc_config, chat_type="dm")
    a._dm_policy = "allowlist"
    a._dm_allowed_users = frozenset(allowed)
    return a


def _declines(a):
    return [p for p in a._rest.posts if p[0] == "chat.sendMessage"]


def _with_roles(a, roles_by_uid, status=200):
    """users.info answers: ``roles_by_uid[uid]`` (None = roles not readable)."""
    a.role_lookups = []

    async def get_raw(path, params=None):
        assert path == "users.info"
        uid = params["userId"]
        a.role_lookups.append(uid)
        roles = roles_by_uid.get(uid)
        user = {"_id": uid} if roles is None else {"_id": uid, "roles": roles}
        return status, {"success": status == 200, "user": user}

    a._rest.get_raw = get_raw
    return a


def _default_dm_adapter(make_config, **extra):
    """An adapter whose DM policy is left at the shipped default."""
    a = _adapter(make_config(extra={
        "url": "https://chat.example.com", "token": "pat_TESTTOKEN_aaaaaaaaaaaaaaaaaaaaaa",
        "user_id": "BOTUSERID01", **extra,
    }), chat_type="dm")
    return a


def test_dms_are_admin_only_by_default(run_async, make_config):
    a = _with_roles(_default_dm_adapter(make_config), {"USER7": ["user"], "ADMIN1": ["user", "admin"]})
    assert a._dm_policy == "admins"
    run_async(a._handle_inbound(_msg(text="hi")))                      # USER7: not an admin
    assert a.handled_events == [] and len(_declines(a)) == 1
    run_async(a._handle_inbound(_msg(_id="M2", uid="ADMIN1", text="hi")))
    assert len(a.handled_events) == 1


def test_admins_policy_also_admits_the_dm_list(run_async, make_config):
    a = _with_roles(_default_dm_adapter(make_config, dm_allowed_users=["alice"]), {"USER7": ["user"]})
    run_async(a._handle_inbound(_msg(text="hi")))                      # alice, by username
    assert len(a.handled_events) == 1
    assert a.role_lookups == []                                         # the list answers first


def test_unreadable_roles_fail_closed(run_async, make_config):
    a = _with_roles(_default_dm_adapter(make_config), {"ADMIN1": None})  # bot cannot see roles
    run_async(a._handle_inbound(_msg(uid="ADMIN1", text="hi")))
    assert a.handled_events == []
    b = _with_roles(_default_dm_adapter(make_config), {"ADMIN1": ["admin"]}, status=403)
    run_async(b._handle_inbound(_msg(uid="ADMIN1", text="hi")))
    assert b.handled_events == []


def test_admin_lookup_is_cached(run_async, make_config):
    a = _with_roles(_default_dm_adapter(make_config), {"USER7": ["user"], "ADMIN1": ["admin"]})
    for i in range(3):
        run_async(a._handle_inbound(_msg(_id=f"S{i}", text="hi")))
        run_async(a._handle_inbound(_msg(_id=f"A{i}", uid="ADMIN1", text="hi")))
    assert sorted(a.role_lookups) == ["ADMIN1", "USER7"]
    assert len(a.handled_events) == 3


def test_open_policy_lets_everyone_dm(run_async, make_config):
    a = _default_dm_adapter(make_config, dm_policy="open")
    run_async(a._handle_inbound(_msg(text="hi")))
    assert len(a.handled_events) == 1


def test_dm_policy_reads_config(make_config):
    a = RocketChatAdapter(make_config(extra={
        "url": "https://chat.example.com", "token": "pat_TESTTOKEN_aaaaaaaaaaaaaaaaaaaaaa",
        "user_id": "BOTUSERID01", "dm_policy": "Allowlist", "dm_allowed_users": ["@Bob", "USER7"],
    }))
    assert a._dm_policy == "allowlist"
    assert a._dm_allowed_users == frozenset({"bob", "user7"})


def test_allowlisted_user_reaches_the_agent_in_a_dm(run_async, rc_config):
    a = _dm_adapter(rc_config, allowed=("alice",))  # matched by username
    run_async(a._handle_inbound(_msg(text="hi")))
    assert len(a.handled_events) == 1
    assert _declines(a) == []


def test_allowlist_matches_user_id(run_async, rc_config):
    a = _dm_adapter(rc_config, allowed=("user7",))
    run_async(a._handle_inbound(_msg(text="hi")))
    assert len(a.handled_events) == 1


def test_other_user_gets_one_decline_per_cooldown(run_async, rc_config):
    a = _dm_adapter(rc_config)
    run_async(a._handle_inbound(_msg(_id="M1", text="hi")))
    run_async(a._handle_inbound(_msg(_id="M2", text="are you there?")))
    assert a.handled_events == []
    sent = _declines(a)
    assert len(sent) == 1
    body = sent[0][1]["message"]
    assert body["rid"] == "ROOM1"
    assert "@agent-1" in body["msg"] and "channel" in body["msg"]


def test_decline_repeats_after_cooldown(run_async, rc_config):
    a = _dm_adapter(rc_config)
    run_async(a._handle_inbound(_msg(_id="M1")))
    a._dm_declined["USER7"] -= 3601
    run_async(a._handle_inbound(_msg(_id="M2")))
    assert len(_declines(a)) == 2


def test_decline_message_can_be_overridden(run_async, rc_config):
    a = _dm_adapter(rc_config)
    a._dm_decline_message = "Ask in #help please."
    run_async(a._handle_inbound(_msg()))
    assert _declines(a)[0][1]["message"]["msg"] == "Ask in #help please."


def test_empty_dm_allowlist_closes_dms_to_everyone(run_async, rc_config):
    a = _dm_adapter(rc_config, allowed=())
    run_async(a._handle_inbound(_msg()))
    assert a.handled_events == []
    assert len(_declines(a)) == 1


def test_unlisted_bot_is_dropped_without_a_reply(run_async, rc_config):
    a = _dm_adapter(rc_config)
    run_async(a._handle_inbound(_msg(text="ping", bot={"i": "x"})))
    assert a.handled_events == []
    assert _declines(a) == []


def test_peer_agent_can_still_delegate_over_dm(run_async, rc_config):
    a = _dm_adapter(rc_config)
    a._bot_peers = frozenset({"alice"})
    run_async(a._handle_inbound(_msg(text=build_envelope(TASK, DID, "summarise"))))
    assert len(a.handled_events) == 1
    assert _declines(a) == []


def test_dm_policy_does_not_touch_channels(run_async, rc_config):
    a = _dm_adapter(rc_config)
    a._ddp.chat_type = "channel"
    run_async(a._handle_inbound(_msg(text="@agent-1 hi")))
    assert len(a.handled_events) == 1
    assert _declines(a) == []


# --------------------------------------------------------------------------- #
# DM policy across Hermes profiles (one multiplexed gateway, one bot each)
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _fresh_adapter_registry():
    """Adapters from earlier tests must not count as this test's sibling profiles."""
    from plugins.rocketchat import adapter as rc_adapter

    rc_adapter._LIVE_ADAPTERS.clear()
    yield
    rc_adapter._LIVE_ADAPTERS.clear()


def _profile_adapter(monkeypatch, home, env_body, make_config, *, uid, username):
    from plugins.rocketchat import profile_env

    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text(env_body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    profile_env.invalidate_cache()
    a = RocketChatAdapter(make_config(extra={
        "url": "https://chat.example.com", "token": f"pat_{username}_aaaaaaaaaaaaaaaaaaaaaa",
        "user_id": uid, "username": username,
    }))
    a._ddp = _StubDDP("dm")
    a._rest = _REST()
    a.handled_events = []

    async def _capture(event):
        a.handled_events.append(event)

    a.handle_message = _capture
    return a


def test_each_profile_reads_its_own_dm_policy(monkeypatch, tmp_path, make_config):
    agent1 = _profile_adapter(
        monkeypatch, tmp_path / "hermes", "ROCKETCHAT_DM_POLICY=allowlist\nROCKETCHAT_DM_ALLOWED_USERS=erin\n",
        make_config, uid="UID_AGENT1", username="agent-1",
    )
    agent5 = _profile_adapter(
        monkeypatch, tmp_path / "hermes" / "profiles" / "agent-5",
        "ROCKETCHAT_DM_POLICY=allowlist\nROCKETCHAT_DM_ALLOWED_USERS=erin,grace\n",
        make_config, uid="UID_AGENT5", username="agent-5",
    )
    agent4 = _profile_adapter(
        monkeypatch, tmp_path / "hermes" / "profiles" / "agent-4", "", make_config, uid="UID_AGENT4", username="agent-4",
    )
    assert (agent1._dm_policy, agent1._dm_allowed_users) == ("allowlist", frozenset({"erin"}))
    assert (agent5._dm_policy, agent5._dm_allowed_users) == ("allowlist", frozenset({"erin", "grace"}))
    assert agent4._dm_policy == "admins"  # nothing set: the default


def test_decline_names_the_profiles_own_bot(run_async, monkeypatch, tmp_path, make_config):
    agent5 = _profile_adapter(
        monkeypatch, tmp_path / "agent-5", "ROCKETCHAT_DM_POLICY=allowlist\n", make_config,
        uid="UID_AGENT5", username="agent-5",
    )
    run_async(agent5._handle_inbound(_msg(uid="UID_GRACE")))
    assert "@agent-5" in _declines(agent5)[0][1]["message"]["msg"]


def test_sibling_profile_bot_may_dm_without_being_listed(run_async, monkeypatch, tmp_path, make_config):
    agent1 = _profile_adapter(
        monkeypatch, tmp_path / "hermes", "", make_config, uid="UID_AGENT1", username="agent-1",
    )
    agent4 = _profile_adapter(
        monkeypatch, tmp_path / "agent-4", "ROCKETCHAT_DM_POLICY=allowlist\n", make_config,
        uid="UID_AGENT4", username="agent-4",
    )
    # Agent-1's bot delegates to Agent-4 over DM: through, not declined.
    run_async(agent4._handle_inbound(_msg(uid="UID_AGENT1", text=build_envelope(TASK, DID, "check the certs"))))
    assert len(agent4.handled_events) == 1
    assert _declines(agent4) == []
    # A person still gets the decline.
    run_async(agent4._handle_inbound(_msg(_id="M2", uid="UID_ALICE")))
    assert len(_declines(agent4)) == 1
    assert agent1  # keep the sibling alive for the WeakSet


def test_sibling_on_another_server_is_a_stranger(run_async, monkeypatch, tmp_path, make_config):
    other = _profile_adapter(
        monkeypatch, tmp_path / "other", "", make_config, uid="UID_AGENT1", username="agent-1",
    )
    other._base_url = "https://chat.other.example"
    agent4 = _profile_adapter(
        monkeypatch, tmp_path / "agent-4", "ROCKETCHAT_DM_POLICY=allowlist\n", make_config,
        uid="UID_AGENT4", username="agent-4",
    )
    run_async(agent4._handle_inbound(_msg(uid="UID_AGENT1")))
    assert agent4.handled_events == []
    assert other


# --------------------------------------------------------------------------- #
# delegation log: results copied into the delegation's log thread
# --------------------------------------------------------------------------- #
def _delegated(rc_config, *, log=True, origin="ROOM9"):
    from plugins.rocketchat.delegation import LEDGER

    a = _adapter(rc_config, chat_type="dm")
    LEDGER.record(DID, dm_room="DM_PEER", peer="agent-4", origin_room=origin, origin_thread="ASK1",
                  log_room="HOME" if log else "", log_thread="LOGROOT" if log else "")
    return a


def test_result_is_copied_into_the_log_thread(run_async, rc_config):
    a = _delegated(rc_config)
    a._reply_mode = "flat"  # the log is threaded whatever the reply mode
    run_async(a._handle_inbound(_msg(rid="DM_PEER", text=build_envelope(RESULT, DID, "certs ok, ask @grace"))))
    sent = [p[1]["message"] for p in a._rest.posts if p[0] == "chat.sendMessage"]
    log = next(m for m in sent if m["rid"] == "HOME")
    assert log["tmid"] == "LOGROOT"
    assert "@\u2060agent-4 → @\u2060agent-1" in log["msg"] and "ask @\u2060grace" in log["msg"]
    assert any(m["rid"] == "ROOM9" for m in sent)  # still relayed home
    assert a.handled_events == []  # never a turn


def test_result_is_logged_even_without_an_origin(run_async, rc_config):
    a = _delegated(rc_config, origin="")
    run_async(a._handle_inbound(_msg(rid="DM_PEER", text=build_envelope(RESULT, DID, "done"))))
    rids = [p[1]["message"]["rid"] for p in a._rest.posts if p[0] == "chat.sendMessage"]
    assert rids == ["HOME"]


def test_no_log_thread_means_no_copy(run_async, rc_config):
    a = _delegated(rc_config, log=False)
    run_async(a._handle_inbound(_msg(rid="DM_PEER", text=build_envelope(RESULT, DID, "done"))))
    rids = [p[1]["message"]["rid"] for p in a._rest.posts if p[0] == "chat.sendMessage"]
    assert rids == ["ROOM9"]
