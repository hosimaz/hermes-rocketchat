"""DDP receive pipeline: room metadata, subscription health, ordered off-loop dispatch."""
from __future__ import annotations

import asyncio

import pytest


def _msg(_id="M1", rid="ROOM1", uid="USER7", text="hello", **extra):
    base = {"_id": _id, "rid": rid, "msg": text, "u": {"_id": uid, "username": "alice"}}
    base.update(extra)
    return base


def _changed(msg, meta=None):
    args = [msg] + ([meta] if meta is not None else [])
    return {"msg": "changed", "collection": "stream-room-messages", "fields": {"eventName": "__my_messages__", "args": args}}


def test_room_meta_is_handed_to_the_adapter(run_async, make_ddp, make_ws):
    got = []

    async def on_message(msg, meta=None):
        got.append((msg["_id"], meta))

    ddp = make_ddp(on_message=on_message)
    meta = {"roomParticipant": True, "roomType": "p", "roomName": "ops"}
    run_async(ddp._handle_frame(make_ws([]), _changed(_msg(), meta)))
    run_async(ddp.drain())
    assert got == [("M1", meta)]


def test_room_meta_is_never_dispatched_as_a_message(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    # A frame whose args[0] is room metadata (has _id but no rid/u) is ignored.
    run_async(ddp._handle_frame(make_ws([]), _changed({"_id": "ROOM1", "roomType": "c"})))
    run_async(ddp.drain())
    assert ddp._test_received == []


def test_resolve_prefers_stream_metadata_over_rest(run_async, make_ddp):
    ddp = make_ddp(rooms={"R": {"t": "c"}})
    assert run_async(ddp.resolve_chat_type("R", {"roomType": "d"})) == "dm"
    assert ddp._test_rest.room_info_calls == []
    assert "R" in ddp._dm_rooms


def test_unknown_room_type_is_none_and_not_cached(run_async, make_ddp):
    ddp = make_ddp(rooms={})  # rooms.info fails / returns nothing
    assert run_async(ddp.resolve_chat_type("GHOST")) is None
    assert run_async(ddp.resolve_chat_type("GHOST")) is None
    assert ddp._test_rest.room_info_calls == ["GHOST", "GHOST"]  # a failure is retried, not cached


def test_ready_frame_marks_the_stream_live(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    assert ddp.stream_ready is False
    run_async(ddp._handle_frame(make_ws([]), {"msg": "ready", "subs": ["mymsgs"]}))
    assert ddp.stream_ready is True


def test_nosub_on_the_message_stream_forces_a_reconnect(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    with pytest.raises(ConnectionError):
        run_async(ddp._handle_frame(make_ws([]), {"msg": "nosub", "id": "mymsgs", "error": {"error": 500}}))


def test_nosub_on_rooms_changed_is_only_logged(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    run_async(ddp._handle_frame(make_ws([]), {"msg": "nosub", "id": "roomsch"}))


def test_same_room_messages_keep_their_order(run_async, make_ddp):
    """A slow first message must not be overtaken by the next one in the same room."""
    order = []

    async def on_message(msg, meta=None):
        if msg["_id"] == "A":
            for _ in range(5):
                await asyncio.sleep(0)
        order.append(msg["_id"])

    ddp = make_ddp(on_message=on_message)

    async def feed():
        await ddp._classify_and_dispatch(_msg("A"))
        await ddp._classify_and_dispatch(_msg("B"))
        await ddp.drain()

    run_async(feed())
    assert order == ["A", "B"]


def test_rooms_are_processed_concurrently(run_async, make_ddp):
    """A slow room must not hold up another room (the read loop stays free too)."""
    gate = asyncio.Event()
    done = []

    async def on_message(msg, meta=None):
        if msg["rid"] == "SLOW":
            await gate.wait()
        done.append(msg["rid"])
        if msg["rid"] == "FAST":
            gate.set()

    ddp = make_ddp(on_message=on_message)

    async def feed():
        await ddp._classify_and_dispatch(_msg("A", rid="SLOW"))
        await ddp._classify_and_dispatch(_msg("B", rid="FAST"))
        await asyncio.wait_for(ddp.drain(), timeout=2)

    run_async(feed())
    assert done == ["FAST", "SLOW"]


def test_dispatch_returns_before_processing(run_async, make_ddp):
    """_classify_and_dispatch only spawns; the read loop never awaits the handler."""
    started = []

    async def on_message(msg, meta=None):
        started.append(msg["_id"])

    ddp = make_ddp(on_message=on_message)

    async def feed():
        await ddp._classify_and_dispatch(_msg("A"))
        assert started == []          # not yet: it runs in its own task
        await ddp.drain()
        assert started == ["A"]

    run_async(feed())


def test_close_cancels_in_flight_inbound_work(run_async, make_ddp):
    cancelled = []

    async def on_message(msg, meta=None):
        try:
            await asyncio.Event().wait()  # (asyncio.sleep is instant in this suite)
        except asyncio.CancelledError:
            cancelled.append(msg["_id"])
            raise

    ddp = make_ddp(on_message=on_message)

    async def feed():
        await ddp._classify_and_dispatch(_msg("A"))
        await asyncio.sleep(0)
        await ddp.close()

    run_async(feed())
    assert cancelled == ["A"]


def test_handler_error_does_not_break_later_messages(run_async, make_ddp):
    seen = []

    async def on_message(msg, meta=None):
        if msg["_id"] == "BAD":
            raise RuntimeError("boom")
        seen.append(msg["_id"])

    ddp = make_ddp(on_message=on_message)

    async def feed():
        await ddp._classify_and_dispatch(_msg("BAD"))
        await ddp._classify_and_dispatch(_msg("GOOD"))
        await ddp.drain()

    run_async(feed())
    assert seen == ["GOOD"]


def test_typing_uses_user_activity_with_thread(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    ws = make_ws([])
    ddp._ws = ws
    run_async(ddp.notify_activity("ROOM1", "Agent-1 Bot", ["user-typing"], "ROOT1"))
    run_async(ddp.notify_activity("ROOM1", "Agent-1 Bot", [], None))
    assert ws.sent[0]["method"] == "stream-notify-room"
    assert ws.sent[0]["params"] == ["ROOM1/user-activity", "Agent-1 Bot", ["user-typing"], {"tmid": "ROOT1"}]
    assert ws.sent[1]["params"] == ["ROOM1/user-activity", "Agent-1 Bot", [], {}]


def test_frames_are_size_bounded(monkeypatch, run_async, make_ddp):
    """The WebSocket is opened with a finite max frame size and a heartbeat."""
    import aiohttp

    seen = {}

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, url, **kw):
            seen.update(kw)
            raise aiohttp.ClientError("stop here")

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _Session())
    ddp = make_ddp()
    with pytest.raises(aiohttp.ClientError):
        run_async(ddp._connect_and_serve())
    assert 0 < seen["max_msg_size"] <= 16 * 1024 * 1024
    assert seen["heartbeat"]


def test_redirected_websocket_is_refused_before_login(make_ddp):
    from plugins.rocketchat.realtime import _PermanentAuthError

    class _Resp:
        url = "https://evil.example.org/websocket"

    class _WS:
        _response = _Resp()

    ddp = make_ddp()
    with pytest.raises(_PermanentAuthError):
        ddp._check_endpoint(_WS())

    _Resp.url = "https://chat.example.com/websocket"
    ddp._check_endpoint(_WS())  # the configured endpoint (wss <-> https) is fine



# --------------------------------------------------------------------------- #
# correctness review: the connection must never give up silently
# --------------------------------------------------------------------------- #
def test_long_sessions_ending_in_errors_reset_the_backoff(run_async, make_ddp):
    """A recv timeout after days of service is a new incident, not step 13 of
    one outage — the ladder restarts, so the loop never exhausts on its own."""
    import asyncio as _asyncio

    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append(code))
    runs = {"n": 0}

    async def serve_a_while_then_fail():
        runs["n"] += 1
        if runs["n"] > 20:
            ddp._closing = True
            return 0.0
        ddp._serving_since = _asyncio.get_running_loop().time() - 3600  # served an hour
        raise ConnectionError("DDP recv timeout (no frame within window)")

    ddp._connect_and_serve = serve_a_while_then_fail
    run_async(ddp._run_loop())
    assert fatal == [] and runs["n"] == 21


def test_immediate_failures_still_exhaust_and_report(run_async, make_ddp):

    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append(code))

    async def fail_fast():
        ddp._serving_since = None
        raise ConnectionError("connection refused")

    ddp._connect_and_serve = fail_fast
    run_async(ddp._run_loop())
    assert fatal == ["rocketchat_reconnect"]


def test_giving_up_hands_over_to_the_gateway(run_async, rc_config):
    """_set_fatal_error only records state; the runner reconnects only when told."""
    import asyncio as _asyncio

    from plugins.rocketchat.adapter import RocketChatAdapter

    a = RocketChatAdapter(rc_config)
    told = []

    async def notify():
        told.append(True)

    a._notify_fatal_error = notify

    async def scenario():
        a._on_ddp_fatal("rocketchat_reconnect", "RC DDP reconnect attempts exhausted")
        for _ in range(3):
            await _asyncio.sleep(0)

    run_async(scenario())
    assert told == [True]


def test_same_host_tls_upgrade_is_allowed(make_ddp):
    class _Resp:
        url = "https://chat.example.com/websocket"

    class _WS:
        _response = _Resp()

    ddp = make_ddp()
    ddp._ws_url = "ws://chat.example.com/websocket"   # ROCKETCHAT_URL said http://
    ddp._check_endpoint(_WS())                        # upgraded to TLS: fine
