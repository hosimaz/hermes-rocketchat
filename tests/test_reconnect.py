"""Reconnect / resilience tests.

Covers:
  * backoff ladder values + ±50% jitter bounds
  * permanent 401/403 stops reconnect (no further attempts)
  * attempt counter reset on a clean reconnect
  * resubscribe re-issues every subscription
  * relogin-on-401 swaps the token then retries (REST layer, shared token cell)
  * ping -> pong both directions

These never open a real socket: the DDP client's session-serve is monkeypatched
to inject scripted outcomes, and the REST relogin path uses the conftest fake
session.
"""
from __future__ import annotations


import pytest

from plugins.rocketchat.realtime import (
    _PERMANENT_AUTH_MARKERS,
    _RECONNECT_BASE_DELAY,
    _RECONNECT_MAX_ATTEMPTS,
    _RECONNECT_MAX_DELAY,
    _PermanentAuthError,
)


# --------------------------------------------------------------------------- #
# Backoff ladder values + jitter bounds
# --------------------------------------------------------------------------- #
def test_backoff_ladder_midpoints(make_ddp):
    ddp = make_ddp()
    # Without jitter the base is 1,2,4,8,16,32 capped at 60. The jittered value
    # must stay within ±50% of that base each attempt.
    for attempt in range(1, 10):
        base = min(_RECONNECT_MAX_DELAY, _RECONNECT_BASE_DELAY * (2 ** (attempt - 1)))
        # Sample many times to bound jitter.
        for _ in range(50):
            d = ddp._backoff_delay(attempt)
            assert d >= 0.0
            assert base * 0.5 - 1e-9 <= d <= base * 1.5 + 1e-9


def test_backoff_caps_at_max(make_ddp):
    ddp = make_ddp()
    # Attempt 20 would be astronomically large unjittered, but base caps at 60,
    # so the jittered ceiling is 60 * 1.5 = 90.
    for _ in range(50):
        d = ddp._backoff_delay(20)
        assert d <= _RECONNECT_MAX_DELAY * 1.5 + 1e-9


def test_backoff_base_attempt_one(make_ddp):
    ddp = make_ddp()
    for _ in range(50):
        d = ddp._backoff_delay(1)
        assert 0.5 - 1e-9 <= d <= 1.5 + 1e-9  # base 1s ±50%


# --------------------------------------------------------------------------- #
# Permanent error detection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("marker", list(_PERMANENT_AUTH_MARKERS))
def test_permanent_markers_detected(make_ddp, marker):
    ddp = make_ddp()
    assert ddp._is_permanent_error(f"server said {marker.upper()} go away") is True


def test_transient_error_not_permanent(make_ddp):
    ddp = make_ddp()
    assert ddp._is_permanent_error("connection reset by peer") is False


# --------------------------------------------------------------------------- #
# Permanent 401/403 stops the reconnect loop (no backoff ladder burned)
# --------------------------------------------------------------------------- #
def test_permanent_auth_error_stops_and_signals_fatal(run_async, make_ddp):
    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append((code, msg)))

    async def _raise_permanent():
        raise _PermanentAuthError("totp-required")

    ddp._connect_and_serve = _raise_permanent  # type: ignore[assignment]
    run_async(ddp._run_loop())
    # Loop returned (stopped) and reported a fatal auth failure.
    assert len(fatal) == 1
    assert fatal[0][0] == "rocketchat_auth"


def test_permanent_marker_in_generic_exc_stops(run_async, make_ddp):
    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append((code, msg)))

    async def _raise_401():
        raise ConnectionError("HTTP 403 unauthorized")

    ddp._connect_and_serve = _raise_401  # type: ignore[assignment]
    run_async(ddp._run_loop())
    assert len(fatal) == 1
    assert fatal[0][0] == "rocketchat_auth"


# --------------------------------------------------------------------------- #
# Attempt counter resets on a clean reconnect
# --------------------------------------------------------------------------- #
def test_attempts_reset_on_healthy_session(run_async, make_ddp):
    """A failure then a HEALTHY (long-lived) serve resets the ladder; the loop
    then exhausts fresh from attempt 1, proving the counter was reset.

    Under the R1 fix, only a session that served past the health threshold
    (``_connect_and_serve`` returns >= _RECONNECT_SESSION_OK_SECS) resets the
    backoff ladder — a short-lived clean return is treated as a flap and counts
    toward exhaustion."""
    from plugins.rocketchat.realtime import _RECONNECT_SESSION_OK_SECS

    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append((code, msg)))

    calls = {"n": 0}

    async def _serve():
        calls["n"] += 1
        n = calls["n"]
        if n == 1:
            raise ConnectionError("transient blip")  # attempt -> 1
        if n == 2:
            # CLEAN, healthy session (served well past threshold) -> resets to 0.
            return _RECONNECT_SESSION_OK_SECS + 1.0
        # From here on, fail forever until the ladder exhausts.
        if n > 2 + _RECONNECT_MAX_ATTEMPTS:
            ddp._closing = True  # safety stop in case logic regresses
        raise ConnectionError("transient blip")

    ddp._connect_and_serve = _serve  # type: ignore[assignment]
    run_async(ddp._run_loop())

    # Total serve calls = 1 (fail) + 1 (healthy) + (MAX_ATTEMPTS failures that
    # finally trip exhaustion). If the counter had NOT reset, exhaustion would
    # have tripped far sooner. Exhaustion fatal must be the reconnect code.
    assert fatal and fatal[-1][0] == "rocketchat_reconnect"
    # 1 transient + 1 healthy + (MAX_ATTEMPTS+1) failures to exceed the cap.
    assert calls["n"] == 2 + (_RECONNECT_MAX_ATTEMPTS + 1)


def test_short_lived_clean_return_counts_as_flap(run_async, make_ddp):
    """A clean return below the health threshold must NOT reset the ladder; it
    backs off and counts toward exhaustion (R1 flap-spin guard)."""
    from plugins.rocketchat.realtime import _RECONNECT_SESSION_OK_SECS

    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append((code, msg)))

    calls = {"n": 0}

    async def _serve():
        calls["n"] += 1
        # Always returns a short-lived clean session (flap). Must still exhaust.
        if calls["n"] > _RECONNECT_MAX_ATTEMPTS + 2:
            ddp._closing = True  # safety stop in case logic regresses
        return _RECONNECT_SESSION_OK_SECS - 1.0

    ddp._connect_and_serve = _serve  # type: ignore[assignment]

    # Zero out backoff sleeps so the test is fast and deterministic.
    ddp._backoff_delay = staticmethod(lambda attempt: 0.0)  # type: ignore[assignment]

    run_async(ddp._run_loop())
    assert fatal and fatal[-1][0] == "rocketchat_reconnect"


def test_exhaustion_signals_fatal_reconnect(run_async, make_ddp):
    fatal = []
    ddp = make_ddp(set_fatal=lambda code, msg: fatal.append((code, msg)))

    async def _always_fail():
        raise ConnectionError("blip")

    ddp._connect_and_serve = _always_fail  # type: ignore[assignment]
    run_async(ddp._run_loop())
    assert fatal[-1][0] == "rocketchat_reconnect"


# --------------------------------------------------------------------------- #
# Resubscribe re-issues every subscription
# --------------------------------------------------------------------------- #
def test_subscribe_all_issues_both_subs(run_async, make_ddp, make_ws):
    ddp = make_ddp(bot_user_id="UID42")
    ws = make_ws([])
    run_async(ddp._subscribe_all(ws))
    subs = [f for f in ws.sent if f.get("msg") == "sub"]
    names = {(f["id"], f["name"]) for f in subs}
    assert ("mymsgs", "stream-room-messages") in names
    assert ("roomsch", "stream-notify-user") in names
    # __my_messages__ is the primary room-messages subscription.
    mymsgs = [f for f in subs if f["id"] == "mymsgs"][0]
    assert mymsgs["params"][0] == "__my_messages__"
    # rooms-changed keyed on the bot user id.
    roomsch = [f for f in subs if f["id"] == "roomsch"][0]
    assert roomsch["params"][0] == "UID42/rooms-changed"


# --------------------------------------------------------------------------- #
# ping -> pong (both forms)
# --------------------------------------------------------------------------- #
def test_ping_pong_plain(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    ws = make_ws([])
    run_async(ddp._handle_frame(ws, {"msg": "ping"}))
    assert ws.sent == [{"msg": "pong"}]


def test_ping_pong_with_id(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    ws = make_ws([])
    run_async(ddp._handle_frame(ws, {"msg": "ping", "id": 7}))
    assert ws.sent == [{"msg": "pong", "id": 7}]


def test_handshake_answers_ping_then_connected(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    ws = make_ws([{"msg": "ping"}, {"msg": "connected", "session": "S1"}])
    run_async(ddp._handshake(ws))
    # Sent a connect then a pong (for the interleaved ping).
    assert ws.sent[0]["msg"] == "connect"
    assert {"msg": "pong"} in ws.sent


def test_handshake_failed_version_raises(run_async, make_ddp, make_ws):
    ddp = make_ddp()
    ws = make_ws([{"msg": "failed", "version": "2"}])
    with pytest.raises(ConnectionError):
        run_async(ddp._handshake(ws))


# --------------------------------------------------------------------------- #
# Relogin-on-401 swaps token then retries (REST layer / shared token cell, R5)
# --------------------------------------------------------------------------- #
def test_rest_relogin_on_401_swaps_token_and_retries(run_async, make_rest):
    from conftest import FakeResponse

    state = {"n": 0}

    def send_route(method, url, **kw):
        state["n"] += 1
        if state["n"] == 1:
            return FakeResponse(401, {"error": "Unauthorized"})  # first try fails
        return FakeResponse(200, {"message": {"_id": "OK"}})  # retry after relogin

    def login_route(method, url, **kw):
        return FakeResponse(200, {"data": {"authToken": "NEW_TOKEN", "userId": "UID9"}})

    routes = {"login": login_route, "chat.sendMessage": send_route}

    rest_factory, calls = make_rest
    token_cell = ["OLD_TOKEN"]
    rest = rest_factory(routes, token_cell=token_cell, username="agent-1", password="pw")

    status, body = run_async(rest.post_raw("chat.sendMessage", {"message": {"_id": "x"}}))
    assert status == 200
    assert body["message"]["_id"] == "OK"
    # Token swapped in the SHARED cell so DDP + REST both see it.
    assert token_cell[0] == "NEW_TOKEN"
    # login was actually called between the two sendMessage attempts.
    assert any("login" in c["url"] for c in calls)


def test_rest_relogin_skipped_without_password(run_async, make_rest):
    from conftest import FakeResponse

    routes = {"chat.sendMessage": FakeResponse(401, {"error": "Unauthorized"})}
    rest_factory, calls = make_rest
    token_cell = ["OLD"]
    # No username/password => PAT mode => no relogin; the 401 is returned as-is.
    rest = rest_factory(routes, token_cell=token_cell)
    status, _ = run_async(rest.post_raw("chat.sendMessage", {"message": {}}))
    assert status == 401
    assert token_cell[0] == "OLD"  # never swapped
    assert not any("login" in c["url"] for c in calls)


def test_rest_relogin_failure_returns_401(run_async, make_rest):
    from conftest import FakeResponse

    def login_route(method, url, **kw):
        return FakeResponse(401, {"error": "bad creds"})  # relogin itself fails

    routes = {
        "login": login_route,
        "chat.sendMessage": FakeResponse(401, {"error": "Unauthorized"}),
    }
    rest_factory, calls = make_rest
    rest = rest_factory(routes, token_cell=["OLD"], username="agent-1", password="wrong")
    status, _ = run_async(rest.post_raw("chat.sendMessage", {"message": {}}))
    assert status == 401  # relogin failed -> original 401 surfaced, no loop


# --------------------------------------------------------------------------- #
# 429 backoff helper computes a bounded delay
# --------------------------------------------------------------------------- #
def test_rate_limit_sleep_uses_reset_header(run_async, make_rest, monkeypatch):
    import plugins.rocketchat.rest as rest_mod

    captured = {}

    async def _capture_sleep(delay, *a, **k):
        captured["delay"] = delay

    monkeypatch.setattr(rest_mod.asyncio, "sleep", _capture_sleep)

    rest_factory, _ = make_rest
    rest = rest_factory({})

    import time

    future_ms = (time.time() + 5) * 1000.0

    class _Resp:
        headers = {"X-RateLimit-Reset": str(future_ms)}

    run_async(rest._sleep_for_rate_limit(_Resp(), attempt=1))
    # ~5s with ±25% jitter, clamped to the 30s ceiling.
    assert 0.0 <= captured["delay"] <= 30.0
    assert captured["delay"] > 1.0  # honored the header, not the tiny exp default
