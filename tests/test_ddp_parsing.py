"""event -> MessageEvent classification tests.

Two layers are exercised:
  * The DDP client's ``_classify_and_dispatch`` — the self / system-``t`` /
    ``editedAt`` echo / dedup pre-filter that runs BEFORE the adapter sees a
    message.
  * The adapter's ``_handle_inbound`` — DM-vs-channel resolution, channel gating
    (allowlist + @mention requirement with text-strip), thread ``tmid`` routing,
    and the SessionSource/MessageEvent it emits via ``handle_message``.

No network: the DDP client uses the conftest ``FakeREST`` for cold-room lookups,
and the adapter's ``_ddp`` is a tiny stub exposing only ``resolve_chat_type``.
"""
from __future__ import annotations

import re

from gateway.platforms.base import MessageType
from plugins.rocketchat.adapter import RocketChatAdapter


# --------------------------------------------------------------------------- #
# DDP-layer pre-filter: self / system / edit / dedup
# --------------------------------------------------------------------------- #
def _msg(_id="M1", uid="USER7", text="hello", **extra):
    base = {"_id": _id, "rid": "ROOM1", "msg": text, "u": {"_id": uid, "username": "alice"}}
    base.update(extra)
    return base


def _dispatch(run_async, ddp, msg, meta=None):
    """Feed one frame through the DDP filters and wait for its off-loop processing."""
    run_async(ddp._classify_and_dispatch(msg, meta))
    run_async(ddp.drain())


def test_new_message_dispatched(run_async, make_ddp):
    ddp = make_ddp(bot_user_id="BOTUSERID01")
    _dispatch(run_async, ddp, _msg())
    assert len(ddp._test_received) == 1
    assert ddp._test_received[0]["_id"] == "M1"


def test_self_message_dropped(run_async, make_ddp):
    ddp = make_ddp(bot_user_id="BOTUSERID01")
    # Own post returns over __my_messages__ — must be filtered (critical loop guard).
    _dispatch(run_async, ddp, _msg(uid="BOTUSERID01"))
    assert ddp._test_received == []


def test_system_message_dropped(run_async, make_ddp):
    ddp = make_ddp()
    # `t` present => join/leave/room-changed system event.
    _dispatch(run_async, ddp, _msg(t="uj"))
    assert ddp._test_received == []


def test_edit_echo_dropped(run_async, make_ddp):
    ddp = make_ddp()
    _dispatch(run_async, ddp, _msg(editedAt={"$date": 1234567890}))
    assert ddp._test_received == []


def test_dedup_same_id_twice(run_async, make_ddp):
    ddp = make_ddp()
    _dispatch(run_async, ddp, _msg(_id="DUP"))
    _dispatch(run_async, ddp, _msg(_id="DUP"))
    # Second occurrence of the same _id is dropped.
    assert len(ddp._test_received) == 1


def test_missing_id_dropped(run_async, make_ddp):
    ddp = make_ddp()
    m = _msg()
    m.pop("_id")
    _dispatch(run_async, ddp, m)
    assert ddp._test_received == []


def test_replay_suppressed_by_id_dedup(run_async, make_ddp):
    # A catch-up replay of an already-seen _id is dropped regardless of ts.
    ddp = make_ddp()
    _dispatch(run_async, ddp, _msg(_id="A", ts={"$date": 1000}))
    _dispatch(run_async, ddp, _msg(_id="B", ts={"$date": 2000}))
    # Replay of A (e.g. after a reconnect) is suppressed by the dedup set.
    _dispatch(run_async, ddp, _msg(_id="A", ts={"$date": 1000}))
    received_ids = [m.get("_id") for m in ddp._test_received]
    assert received_ids == ["A", "B"]


# --------------------------------------------------------------------------- #
# Adapter-layer: DM vs channel + gating + thread, via _handle_inbound
# --------------------------------------------------------------------------- #
class _StubDDP:
    """Minimal _ddp stand-in for the adapter's _handle_inbound."""

    def __init__(self, chat_type="channel"):
        self._chat_type = chat_type

    async def resolve_chat_type(self, rid, meta=None):
        return self._chat_type


def _adapter(rc_config, *, chat_type="channel", require_mention=True,
             allowed_channels=None, free_channels=None, bot_username="agent-1",
             reply_mode=None):
    a = RocketChatAdapter(rc_config)
    if reply_mode is not None:
        a._reply_mode = reply_mode
    a._ddp = _StubDDP(chat_type)
    # Stub REST so _lazy_room_name and media collection never touch the network.
    a._rest = _NoMediaREST()
    a._bot_user_id = "BOTUSERID01"
    a._bot_username = bot_username
    a._require_mention = require_mention
    a._strict_mention = False  # these tests exercise the thread bypass
    a._allowed_channels = set(allowed_channels or [])
    a._free_response_channels = set(free_channels or [])
    # Capture dispatched events regardless of whether the (stub or real) base's
    # handle_message records them — override the instance method.
    a.handled_events = []

    async def _capture(event):
        a.handled_events.append(event)

    a.handle_message = _capture  # type: ignore[assignment]
    return a


class _NoMediaREST:
    async def room_info(self, rid):
        return {"name": "general"}

    async def download(self, url, *, max_bytes, **_kw):
        return None

    # Thread-context surface. Explicit no-ops so tests that don't care
    # exercise the real code path instead of relying on AttributeError being
    # swallowed by the adapter's defensive except.
    async def get_message(self, msg_id):
        return {}

    async def get_thread_messages(self, tmid, count=20, *, newest_first=True):
        return []


class _ThreadREST(_NoMediaREST):
    """REST stub with a real thread, counting calls so caching is assertable."""

    def __init__(self, root=None, replies=None, fail=False):
        self.root = root if root is not None else {
            "_id": "ROOT", "msg": "How should we ship the migration?",
            "u": {"_id": "USERE", "username": "erin"},
        }
        self.replies = replies if replies is not None else [
            {"_id": "R1", "msg": "I'd stage it", "u": {"_id": "USERE", "username": "erin"}},
            {"_id": "R2", "msg": "Agreed, two phases", "u": {"_id": "USERF", "username": "frank"}},
            {"_id": "R3", "msg": "what about rollback?", "u": {"_id": "USERE", "username": "erin"}},
        ]
        self.fail = fail
        self.root_calls = 0
        self.thread_calls = 0
        self.last_count = None
        self.last_newest_first = None

    async def get_message(self, msg_id):
        self.root_calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return self.root if msg_id == self.root["_id"] else {}

    async def get_thread_messages(self, tmid, count=20, *, newest_first=True):
        self.thread_calls += 1
        self.last_count = count
        self.last_newest_first = newest_first
        if self.fail:
            raise RuntimeError("boom")
        # Server returns newest-first when asked; the adapter reverses it.
        return list(reversed(self.replies)) if newest_first else list(self.replies)


def test_dm_bypasses_gating(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm", require_mention=True)
    # No mention, but DM => still dispatched (DMs bypass channel gating).
    run_async(a._handle_inbound(_msg(text="hi agent-1")))
    assert len(a.handled_events) == 1
    ev = a.handled_events[0]
    assert ev.source.chat_type == "dm"


def test_channel_without_mention_dropped(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_msg(text="just chatting, no mention")))
    assert a.handled_events == []


def test_channel_mention_via_mentions_array(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    m = _msg(text="@agent-1 can you help", mentions=[{"_id": "BOTUSERID01", "username": "agent-1"}])
    run_async(a._handle_inbound(m))
    assert len(a.handled_events) == 1
    # The @mention is stripped from dispatched text.
    assert "@agent-1" not in a.handled_events[0].text
    assert "can you help" in a.handled_events[0].text


def test_channel_mention_via_username_in_mentions(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    m = _msg(text="hey @agent-1", mentions=[{"username": "agent-1"}])
    run_async(a._handle_inbound(m))
    assert len(a.handled_events) == 1


def test_channel_mention_via_regex(run_async, rc_config):
    # No mentions[] array, but the @username appears in text -> regex match.
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_msg(text="please @agent-1 review", mentions=[])))
    assert len(a.handled_events) == 1
    assert "@agent-1" not in a.handled_events[0].text


def test_mention_all_ignored_unless_opted_in(run_async, rc_config):
    """Was `test_mention_all_triggers`: @all used to count as addressing the bot.
    A broadcast addresses the room, so it is now ignored by default and opt-in
    via respond_to_all_here / ROCKETCHAT_RESPOND_TO_ALL_HERE."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_msg(text="hi all", mentions=[{"_id": "all"}])))
    assert a.handled_events == []

    a2 = _adapter(rc_config, chat_type="channel", require_mention=True)
    a2._respond_to_all_here = True
    run_async(a2._handle_inbound(_msg(text="hi all", mentions=[{"_id": "all"}])))
    assert len(a2.handled_events) == 1


def test_free_response_channel_bypasses_mention(run_async, rc_config):
    a = _adapter(
        rc_config, chat_type="channel", require_mention=True, free_channels=["ROOM1"]
    )
    run_async(a._handle_inbound(_msg(text="no mention here")))
    assert len(a.handled_events) == 1


def test_allowlist_blocks_other_channel(run_async, rc_config):
    a = _adapter(
        rc_config,
        chat_type="channel",
        require_mention=False,
        allowed_channels=["OTHERROOM"],
    )
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.handled_events == []  # ROOM1 not in allowlist


def test_allowlist_permits_listed_channel(run_async, rc_config):
    a = _adapter(
        rc_config,
        chat_type="channel",
        require_mention=False,
        allowed_channels=["ROOM1"],
    )
    run_async(a._handle_inbound(_msg(text="hi")))
    assert len(a.handled_events) == 1


def test_thread_tmid_populates_thread_id(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="reply", tmid="ROOTMSG")))
    ev = a.handled_events[0]
    assert ev.source.thread_id == "ROOTMSG"


def test_top_level_seeds_thread_root_when_reply_mode_thread(run_async, rc_config):
    """Under reply_mode=thread the reply creates a thread rooted at this message,
    so the session must be keyed on it now — otherwise the user's first in-thread
    follow-up opens a different, empty session (thread-continuity split)."""
    a = _adapter(rc_config, chat_type="channel", require_mention=False)
    run_async(a._handle_inbound(_msg(_id="TOPLEVEL1", text="top level")))
    assert a.handled_events[0].source.thread_id == "TOPLEVEL1"


def test_top_level_seeds_thread_root_in_dm_too(run_async, rc_config):
    """_thread_root_for_send threads DMs as well, so DMs need the same seeding."""
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(_id="DMTOP1", text="hi")))
    assert a.handled_events[0].source.thread_id == "DMTOP1"


def test_top_level_no_thread_when_reply_mode_flat(run_async, rc_config):
    """reply_mode=flat posts to the room, so the room-level session is correct."""
    a = _adapter(rc_config, chat_type="dm", reply_mode="flat")
    run_async(a._handle_inbound(_msg(text="top level")))
    assert a.handled_events[0].source.thread_id is None


def test_seeded_root_matches_outbound_tmid(run_async, rc_config):
    """The invariant this fix exists to preserve: the session's thread_id and the
    tmid the adapter will actually send under must be the same value."""
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(_id="ROOT42", text="hi")))
    ev = a.handled_events[0]
    outbound_tmid = a._thread_root_for_send(ev.message_id, None)
    assert ev.source.thread_id == outbound_tmid == "ROOT42"


def test_explicit_tmid_wins_over_seed(run_async, rc_config):
    """A real thread reply keys on its own root, never on the incoming message id."""
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(_id="REPLY9", text="reply", tmid="ROOTMSG")))
    assert a.handled_events[0].source.thread_id == "ROOTMSG"


# --------------------------------------------------------------------------- #
# Thread-scoped mention bypass (Phase 2)
# --------------------------------------------------------------------------- #
class _StubSessionStore:
    """Stands in for the gateway session store's read surface."""

    def __init__(self, keys=()):
        self._entries = {k: object() for k in keys}
        self.config = None
        self.loaded = False

    def _ensure_loaded(self):
        self.loaded = True


def test_unmentioned_thread_reply_bypasses_when_bot_opened_thread(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._remember_own_thread("ROOT1")          # as a successful send would
    run_async(a._handle_inbound(_msg(text="what about X?", tmid="ROOT1")))
    assert len(a.handled_events) == 1


def test_unmentioned_thread_reply_bypasses_when_thread_was_mentioned(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    # Turn 1: an @mention inside the thread registers it.
    run_async(a._handle_inbound(_msg(_id="M1", text="@agent-1 hi", tmid="ROOT2")))
    # Turn 2: no mention, same thread => still answered.
    run_async(a._handle_inbound(_msg(_id="M2", text="and also this", tmid="ROOT2")))
    assert len(a.handled_events) == 2


def test_unmentioned_thread_reply_bypasses_on_active_session(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    # Key shape must match build_session_key for a threaded channel message.
    a._session_store = _StubSessionStore(
        keys=["agent:main:rocketchat:channel:ROOM1:ROOT3"]
    )
    run_async(a._handle_inbound(_msg(text="follow-up", tmid="ROOT3")))
    assert len(a.handled_events) == 1
    assert a._session_store.loaded is True


def test_unmentioned_thread_reply_dropped_when_bot_unknown_to_thread(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._session_store = _StubSessionStore(keys=["agent:main:rocketchat:channel:ROOM1:OTHER"])
    run_async(a._handle_inbound(_msg(text="chatter", tmid="STRANGER")))
    assert a.handled_events == []


def test_unmentioned_top_level_still_dropped(run_async, rc_config):
    """The bypass must require a REAL tmid — a top-level message is not part of
    any thread yet, even though a root will be seeded for it. Fail-open here would
    make the bot answer every message in every channel."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._remember_own_thread("ROOT4")
    run_async(a._handle_inbound(_msg(_id="ROOT4", text="unrelated chatter")))
    assert a.handled_events == []


def test_strict_mention_defaults_to_true(rc_config, monkeypatch):
    monkeypatch.delenv("ROCKETCHAT_STRICT_MENTION", raising=False)
    assert RocketChatAdapter(rc_config)._strict_mention is True
    monkeypatch.setenv("ROCKETCHAT_STRICT_MENTION", "false")
    assert RocketChatAdapter(rc_config)._strict_mention is False


def test_strict_mention_disables_every_bypass(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._strict_mention = True
    a._remember_own_thread("ROOT5")
    a._mentioned_threads["ROOT5"] = None
    a._session_store = _StubSessionStore(keys=["agent:main:rocketchat:channel:ROOM1:ROOT5"])
    run_async(a._handle_inbound(_msg(text="follow-up", tmid="ROOT5")))
    assert a.handled_events == []


def test_strict_mention_does_not_register_threads(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._strict_mention = True
    run_async(a._handle_inbound(_msg(text="@agent-1 hi", tmid="ROOT6")))
    assert len(a.handled_events) == 1        # the mention itself is answered
    assert "ROOT6" not in a._mentioned_threads


def test_top_level_mention_registers_the_thread_it_will_create(run_async, rc_config):
    """A top-level @mention has no tmid, but the reply creates a thread rooted at
    it — so the EFFECTIVE root is what must be registered."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_msg(_id="TOP7", text="@agent-1 start")))
    assert "TOP7" in a._mentioned_threads


def test_thread_bypass_is_synchronous(rc_config):
    """Guard the sync-on-purpose hazard: as a coroutine this would evaluate truthy at the
    call site and fail OPEN, answering every unmentioned channel message."""
    import inspect

    a = _adapter(rc_config)
    assert not inspect.iscoroutinefunction(a._thread_bypasses_mention)
    assert not inspect.iscoroutinefunction(a._has_active_session_for_thread)


def test_thread_memory_evicts_oldest_first(rc_config):
    from plugins.rocketchat.adapter import _THREAD_MEMORY_MAX, _remember_bounded

    a = _adapter(rc_config)
    for i in range(_THREAD_MEMORY_MAX + 10):
        a._remember_own_thread(f"T{i}")
    assert len(a._bot_thread_roots) == _THREAD_MEMORY_MAX
    assert "T0" not in a._bot_thread_roots           # oldest evicted
    assert f"T{_THREAD_MEMORY_MAX + 9}" in a._bot_thread_roots
    # Re-touching an existing key refreshes it rather than duplicating.
    from collections import OrderedDict

    store = OrderedDict()
    _remember_bounded(store, "A", 2)
    _remember_bounded(store, "B", 2)
    _remember_bounded(store, "A", 2)
    _remember_bounded(store, "C", 2)
    assert list(store) == ["A", "C"]                 # B was oldest, not A


def test_session_lookup_failure_fails_closed(run_async, rc_config):
    class _Exploding:
        config = None

        def _ensure_loaded(self):
            raise RuntimeError("store unreadable")

        @property
        def _entries(self):
            raise RuntimeError("store unreadable")

    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._session_store = _Exploding()
    run_async(a._handle_inbound(_msg(text="follow-up", tmid="ROOT8")))
    assert a.handled_events == []


def test_free_response_channel_unaffected_by_strict_mention(run_async, rc_config):
    a = _adapter(
        rc_config, chat_type="channel", require_mention=True, free_channels=["ROOM1"]
    )
    a._strict_mention = True
    run_async(a._handle_inbound(_msg(text="no mention needed here")))
    assert len(a.handled_events) == 1


# --------------------------------------------------------------------------- #
# Thread context backfill (Phase 3)
# --------------------------------------------------------------------------- #
def _thread_adapter(rc_config, rest=None, **kw):
    # Mention-gated, like a real channel: a thread message the agent was not
    # @mentioned in did not reach it, so it is what the context brings.
    a = _adapter(rc_config, chat_type="channel", require_mention=True, **kw)
    a._rest = rest or _ThreadREST()
    return a


MENTION = [{"_id": "BOTUSERID01", "username": "agent-1"}]


def _ask(_id="NEW", text="@agent-1 ping"):
    return _msg(_id=_id, text=text, tmid="ROOT", mentions=MENTION)


def test_first_turn_in_thread_gets_history_block(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask()))
    ctx = a.handled_events[0].channel_context
    assert ctx is not None
    assert "[Earlier messages in this thread]" in ctx
    assert "How should we ship the migration?" in ctx      # the root
    assert "I'd stage it" in ctx and "what about rollback?" in ctx


def test_history_block_is_chronological(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask()))
    ctx = a.handled_events[0].channel_context
    # Fetched newest-first, reversed back to oldest-first.
    assert a._rest.last_newest_first is True
    assert ctx.index("I'd stage it") < ctx.index("Agreed, two phases") < ctx.index("what about rollback?")


def test_history_block_excludes_the_triggering_message(run_async, rc_config):
    """The trigger is already stored in the thread server-side; including it
    would show the agent the same text as context AND as the prompt."""
    rest = _ThreadREST(replies=[
        {"_id": "R1", "msg": "earlier reply", "u": {"_id": "USERE", "username": "erin"}},
        {"_id": "TRIGGER", "msg": "@agent-1 the new question", "u": {"_id": "USERE", "username": "erin"},
         "mentions": MENTION},
    ])
    a = _thread_adapter(rc_config, rest)
    run_async(a._handle_inbound(_ask("TRIGGER", "@agent-1 the new question")))
    ctx = a.handled_events[0].channel_context
    assert "earlier reply" in ctx
    assert "the new question" not in ctx


def test_bot_messages_labelled_in_history(run_async, rc_config):
    """Its own posts in a thread it was never asked in (e.g. via a tool) are
    shown when it first joins, labelled as its own."""
    rest = _ThreadREST(replies=[
        {"_id": "R1", "msg": "Status: deployed", "u": {"_id": "BOTUSERID01", "username": "agent-1"}},
    ])
    a = _thread_adapter(rc_config, rest)
    a._strict_mention = True
    run_async(a._handle_inbound(_ask()))
    assert "[agent-1 [bot]] Status: deployed" in a.handled_events[0].channel_context


def test_a_saved_thread_mark_skips_what_the_session_has(run_async, rc_config):
    """The root and the agent's own replies are in its session; only what was
    posted after the mark is new."""
    class _Store(_StubSessionStore):
        def get_session_metadata(self, key, name, default=None):
            return 1_727_740_000.0 if name == "rocketchat_thread_seen" else default

    rest = _ThreadREST(replies=[
        {"_id": "R1", "msg": "old point", "ts": "2024-09-30T23:46:00.000Z", "u": {"_id": "USERF", "username": "frank"}},
        {"_id": "R2", "msg": "old answer", "ts": "2024-09-30T23:47:00.000Z", "u": {"_id": "BOTUSERID01", "username": "agent-1"}},
        {"_id": "R3", "msg": "a new point", "ts": "2024-09-30T23:47:30.000Z", "u": {"_id": "USERF", "username": "frank"}},
    ])
    a = _thread_adapter(rc_config, rest)
    a._session_store = _Store(keys=["agent:main:rocketchat:channel:ROOM1:ROOT"])
    a._session_store._entries = {k: type("E", (), {"session_id": "S1"})() for k in a._session_store._entries}
    run_async(a._handle_inbound(_ask()))
    assert a.handled_events[0].channel_context.splitlines() == [
        "[New in this thread since your last turn]", "[frank] a new point",
    ]


def test_reply_pointer_requires_both_fields(run_async, rc_config):
    """gateway/run.py gates the "[Replying to: …]" prefix on the PAIR."""
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask()))
    ev = a.handled_events[0]
    assert ev.reply_to_text and ev.reply_to_message_id == "ROOT"


def test_reply_pointer_flags_own_root(run_async, rc_config):
    rest = _ThreadREST(root={
        "_id": "ROOT", "msg": "Here is the deploy summary",
        "u": {"_id": "BOTUSERID01", "username": "agent-1"},
    }, replies=[])
    a = _thread_adapter(rc_config, rest)
    run_async(a._handle_inbound(_ask()))
    assert a.handled_events[0].reply_to_is_own_message is True


def test_top_level_message_fetches_nothing(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_msg(_id="TOP", text="@agent-1 hello", mentions=MENTION)))
    ev = a.handled_events[0]
    assert ev.channel_context is None and ev.reply_to_text is None
    assert a._rest.root_calls == 0 and a._rest.thread_calls == 0


def test_thread_root_is_cached_within_ttl(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask("N1")))
    run_async(a._handle_inbound(_ask("N2")))
    assert a._rest.root_calls == 1      # the root is cached
    assert a._rest.thread_calls == 2    # replies are read fresh every turn


def test_thread_context_cache_expires(run_async, rc_config):
    from plugins.rocketchat.adapter import _THREAD_CONTEXT_TTL

    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask("N1")))
    before = a._rest.root_calls
    # Age the entry past its TTL.
    key = "ROOM1:ROOT"
    ts, rt, own, root = a._thread_ctx_cache[key]
    a._thread_ctx_cache[key] = (ts - _THREAD_CONTEXT_TTL - 1, rt, own, root)
    run_async(a._handle_inbound(_ask("N2")))
    assert a._rest.root_calls == before + 1


def test_thread_context_cache_is_bounded(run_async, rc_config):
    from plugins.rocketchat.adapter import _THREAD_CONTEXT_CACHE_MAX

    a = _thread_adapter(rc_config)
    for i in range(_THREAD_CONTEXT_CACHE_MAX + 5):
        a._store_thread_ctx("ROOM1", f"T{i}", "root", False, {})
    assert len(a._thread_ctx_cache) == _THREAD_CONTEXT_CACHE_MAX
    assert "ROOM1:T0" not in a._thread_ctx_cache


def test_history_block_char_capped(run_async, rc_config):
    """Over the cap the OLDEST messages give way — the latest matter most."""
    from plugins.rocketchat.adapter import _THREAD_CONTEXT_MAX_CHARS

    rest = _ThreadREST(replies=[
        {"_id": f"R{i}", "msg": f"<{i}> " + "x" * 300, "u": {"_id": "USERE", "username": "erin"}}
        for i in range(60)
    ])
    a = _thread_adapter(rc_config, rest)
    run_async(a._handle_inbound(_ask()))
    ctx = a.handled_events[0].channel_context
    assert len(ctx) <= _THREAD_CONTEXT_MAX_CHARS + 60
    assert "<59>" in ctx and "<0>" not in ctx
    assert re.search(r"\[… \d+ earlier messages left out\]", ctx.splitlines()[1])


def test_thread_context_limit_zero_keeps_pointer_only(run_async, rc_config):
    a = _thread_adapter(rc_config)
    a._thread_context_limit = 0
    run_async(a._handle_inbound(_ask()))
    ev = a.handled_events[0]
    assert ev.channel_context is None
    assert a._rest.thread_calls == 0
    assert ev.reply_to_text == "How should we ship the migration?"


def test_thread_context_limit_passed_through(run_async, rc_config):
    a = _thread_adapter(rc_config)
    a._thread_context_limit = 7
    run_async(a._handle_inbound(_ask()))
    assert a._rest.last_count == 7


def test_thread_context_failure_never_drops_the_message(run_async, rc_config):
    """A context-fetch failure must degrade to "no context", not lose the turn."""
    a = _thread_adapter(rc_config, _ThreadREST(fail=True))
    run_async(a._handle_inbound(_ask()))
    assert len(a.handled_events) == 1
    ev = a.handled_events[0]
    assert ev.text == "ping"
    assert ev.channel_context is None and ev.reply_to_text is None


# --------------------------------------------------------------------------- #
# Channel skill binding + thread topic (Phase 4)
# --------------------------------------------------------------------------- #
def test_channel_skill_binding_sets_auto_skill(run_async, rc_config, make_config):
    cfg = make_config(extra={
        "url": "https://chat.example.com", "token": "pat_x", "user_id": "BOTUSERID01",
        "username": "agent-1",
        "channel_skill_bindings": [{"id": "ROOM1", "skills": ["software-development"]}],
    })
    a = _adapter(cfg, chat_type="channel", require_mention=False)
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.handled_events[0].auto_skill == ["software-development"]


def test_channel_skill_binding_accepts_bare_string(run_async, rc_config, make_config):
    cfg = make_config(extra={
        "url": "https://chat.example.com", "token": "pat_x", "user_id": "BOTUSERID01",
        "username": "agent-1",
        "channel_skill_bindings": [{"id": "ROOM1", "skill": "arxiv"}],
    })
    a = _adapter(cfg, chat_type="channel", require_mention=False)
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.handled_events[0].auto_skill == ["arxiv"]


def test_no_skill_binding_leaves_auto_skill_none(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=False)
    run_async(a._handle_inbound(_msg(text="hi")))
    assert a.handled_events[0].auto_skill is None


def test_thread_topic_from_root_on_thread_reply(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_ask()))
    assert a.handled_events[0].source.chat_topic == "How should we ship the migration?"


def test_thread_topic_on_seeded_top_level_uses_raw_message(run_async, rc_config):
    a = _thread_adapter(rc_config)
    run_async(a._handle_inbound(_msg(_id="TOP", text="@agent-1 how do we ship this?")))
    # RAW text, mention included — must match what the server would return later.
    assert a.handled_events[0].source.chat_topic == "@agent-1 how do we ship this?"


def test_thread_topic_is_stable_across_turns(run_async, rc_config):
    """THE prompt-cache trap: chat_topic goes into the cached system prompt, so
    turn 1 (top-level, locally derived) and turn 2 (in-thread, server-fetched)
    must produce the SAME string or every message re-caches the prompt."""
    raw = "@agent-1 how do we ship this?"
    rest = _ThreadREST(
        root={"_id": "TOP", "msg": raw, "u": {"_id": "USERE", "username": "erin"}},
        replies=[],
    )
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._rest = rest
    # Turn 1: top-level mention — topic derived locally from the raw message.
    run_async(a._handle_inbound(_msg(_id="TOP", text=raw)))
    # Turn 2: follow-up inside the thread — topic read back from the server.
    run_async(a._handle_inbound(_msg(_id="NEXT", text="and rollback?", tmid="TOP")))
    topics = [e.source.chat_topic for e in a.handled_events]
    assert len(topics) == 2
    # Both-None would satisfy equality vacuously — require a real value first.
    assert topics[0] == raw, topics
    assert topics[0] == topics[1], f"prompt cache would bust: {topics!r}"


def test_thread_topic_collapses_whitespace_and_truncates(rc_config):
    from plugins.rocketchat.adapter import _THREAD_TOPIC_MAX_CHARS

    a = _adapter(rc_config)
    assert a._thread_topic("  multi\nline\t  text ") == "multi line text"
    long = a._thread_topic("y" * (_THREAD_TOPIC_MAX_CHARS + 50))
    assert len(long) == _THREAD_TOPIC_MAX_CHARS + 1 and long.endswith("…")
    assert a._thread_topic("   ") is None
    assert a._thread_topic("") is None


def test_no_thread_topic_without_a_thread(run_async, rc_config):
    a = _thread_adapter(rc_config, reply_mode="flat")
    run_async(a._handle_inbound(_msg(text="@agent-1 top level", mentions=MENTION)))
    ev = a.handled_events[0]
    assert ev.source.thread_id is None and ev.source.chat_topic is None


def test_command_message_type(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="/status")))
    assert a.handled_events[0].message_type == MessageType.COMMAND


def test_missing_rid_dropped(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    m = _msg()
    m["rid"] = ""
    run_async(a._handle_inbound(m))
    assert a.handled_events == []


def test_event_carries_message_id_and_raw(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    raw = _msg(_id="MSGABC", text="hi")
    run_async(a._handle_inbound(raw))
    ev = a.handled_events[0]
    assert ev.message_id == "MSGABC"
    assert ev.raw_message is raw
    assert ev.source.message_id == "MSGABC"
    assert ev.source.user_id == "USER7"
    assert ev.source.user_name == "alice"


# --------------------------------------------------------------------------- #
# Inbound media download -> media_urls populated
# --------------------------------------------------------------------------- #
class _MediaREST:
    """REST double that returns bytes for a trusted same-host RC file URL."""

    def __init__(self, data=b"\xff\xd8\xff\x00imagebytes"):
        self._data = data
        self.download_urls = []

    async def room_info(self, rid):
        return {"name": "general"}

    async def download(self, url, *, max_bytes, **_kw):
        self.download_urls.append(url)
        return self._data


def test_inbound_media_populates_urls(run_async, rc_config, monkeypatch):
    a = _adapter(rc_config, chat_type="dm")
    media_rest = _MediaREST()
    a._rest = media_rest
    m = _msg(
        text="see attached",
        files=[{"_id": "FILE1", "name": "photo.jpg", "type": "image/jpeg"}],
    )
    run_async(a._handle_inbound(m))
    ev = a.handled_events[0]
    assert ev.media_urls, "expected a cached media path"
    assert ev.media_types == ["image/jpeg"]
    # message type inferred as PHOTO from the image MIME.
    assert ev.message_type == MessageType.PHOTO
    # The trusted same-host file URL was downloaded with auth.
    assert any("file-upload/FILE1" in u for u in media_rest.download_urls)


def test_inbound_media_disabled_when_cap_zero(run_async, rc_config, monkeypatch):
    import gateway.platforms.base as base

    monkeypatch.setattr(base, "get_inbound_media_max_bytes", lambda: 0)
    a = _adapter(rc_config, chat_type="dm")
    a._rest = _MediaREST()
    m = _msg(text="see attached", files=[{"_id": "F", "name": "p.jpg", "type": "image/jpeg"}])
    run_async(a._handle_inbound(m))
    assert a.handled_events[0].media_urls == []  # downloads disabled


def test_is_bot_flag_from_bot_field(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="@agent-1 beep", bot={"i": "x"})))
    assert a.handled_events[0].source.is_bot is True


def test_unmentioned_bot_message_ignored_by_default(run_async, rc_config):
    """Two agents that answer each other's plain messages loop forever."""
    a = _adapter(rc_config, chat_type="dm")
    run_async(a._handle_inbound(_msg(text="beep", bot={"i": "x"})))
    assert a.handled_events == []


def test_bot_messages_all_policy_treats_bots_like_people(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    a._bot_messages = "all"
    run_async(a._handle_inbound(_msg(text="beep", bot={"i": "x"})))
    assert a.handled_events[0].source.is_bot is True


def test_bot_messages_ignore_policy_drops_even_mentions(run_async, rc_config):
    a = _adapter(rc_config, chat_type="dm")
    a._bot_messages = "ignore"
    run_async(a._handle_inbound(_msg(text="@agent-1 beep", bot={"i": "x"})))
    assert a.handled_events == []


# --------------------------------------------------------------------------- #
# @all / @here broadcasts must not drag the agent in (configurable)
# --------------------------------------------------------------------------- #
def _bcast(text="@all standup in 5", who="all"):
    return _msg(text=text, mentions=[{"_id": who}])


def test_all_broadcast_does_not_engage_by_default(run_async, rc_config):
    """A broadcast addresses the ROOM, not the agent."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_bcast()))
    assert a.handled_events == []


def test_here_broadcast_does_not_engage_by_default(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_bcast(text="@here deploying", who="here")))
    assert a.handled_events == []


def test_all_broadcast_engages_when_opted_in(run_async, rc_config):
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    a._respond_to_all_here = True
    run_async(a._handle_inbound(_bcast()))
    assert len(a.handled_events) == 1


def test_explicit_mention_still_engages_regardless(run_async, rc_config):
    """Turning off broadcasts must not affect a real, direct mention."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    assert a._respond_to_all_here is False
    run_async(a._handle_inbound(
        _msg(text="@agent-1 ping", mentions=[{"_id": "BOTUSERID01", "username": "agent-1"}])
    ))
    assert len(a.handled_events) == 1


def test_broadcast_does_not_register_a_thread(run_async, rc_config):
    """An ignored broadcast must not seed the mention-bypass memory, or the next
    unmentioned message in that thread would sneak through."""
    a = _adapter(rc_config, chat_type="channel", require_mention=True)
    run_async(a._handle_inbound(_msg(_id="B1", text="@all notice", mentions=[{"_id": "all"}])))
    assert a.handled_events == []
    assert len(a._mentioned_threads) == 0


def test_broadcast_still_reaches_dms(run_async, rc_config):
    """DMs are inherently addressed to the bot — gating must not apply."""
    a = _adapter(rc_config, chat_type="dm", require_mention=True)
    run_async(a._handle_inbound(_bcast()))
    assert len(a.handled_events) == 1
