"""Rocket.Chat DDP/Meteor realtime client (receive side).

Connects over WebSocket (``wss://<host>/websocket``), performs the DDP handshake
and resume-login, subscribes to ``__my_messages__`` (plus ``rooms-changed`` for
live DM tracking), and hands each new message to the adapter's
``on_message(msg, room_meta)`` callback. All writes go through REST
(``rest.py``); this layer only reads, plus fire-and-forget DDP methods such as
the typing indicator.

Inbound pipeline, in order:
  1. frame shape: only ``args[0]`` of a ``stream-room-messages`` change is a
     message; ``args[1]`` is the server's room metadata for the bot
     (``{roomParticipant, roomType, roomName}``) and is passed along;
  2. own messages and system messages (``t``) are dropped;
  3. re-broadcasts of mutated documents are dropped (``filters.py`` — a thread
     reply, reaction, pin, star or edit re-sends the whole message);
  4. replays are dropped by a 6 h / 20 000-id dedup;
  5. the message is processed in its own task — off the read loop, so pings are
     answered while attachments download or thread history loads — serialised
     per room (a user's consecutive messages keep their order) and bounded in
     total concurrency.

Reliability:
  * Exponential reconnect backoff with ±50 % jitter, base 1 s, cap 60 s, max 12
    attempts; a session must serve 30 s to reset the ladder (a flapping server
    is not hammered); 401/403/unknown-token is permanent (stop reconnecting); on
    exhaustion the adapter's ``set_fatal`` hook is called.
  * The login ``result`` is awaited before subscribing; a subscription error
    (``nosub``) forces a reconnect instead of leaving a "connected" client that
    receives nothing.
  * Transport keepalive (aiohttp heartbeat) plus an application-level receive
    timeout catch a half-open socket; frames are size-bounded.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Set

from .filters import TTLDedup, is_mutation_republish

logger = logging.getLogger(__name__)

_RECONNECT_BASE_DELAY = 1.0
_RECONNECT_MAX_DELAY = 60.0
_RECONNECT_MAX_ATTEMPTS = 12
# A session must serve at least this long to count as a healthy connection that
# resets the backoff ladder. Shorter clean returns are treated as flaps.
_RECONNECT_SESSION_OK_SECS = 30.0
# Per-frame recv timeout. The server pings roughly every 30 s on an idle socket,
# so no frame within this window means the peer is wedged.
_RECV_TIMEOUT = 60.0
_LOGIN_RESULT_TIMEOUT = 20.0
_WS_HEARTBEAT = 20.0
# Largest DDP frame accepted. Message documents are a few KiB; this bounds a
# misbehaving server without cutting off legitimate traffic.
_MAX_FRAME_BYTES = 4 * 1024 * 1024
_ROOM_TYPE_CACHE_MAX = 512
# Inbound messages processed concurrently (different rooms); one room at a time.
_INBOUND_CONCURRENCY = 8
_ROOM_LOCKS_MAX = 512

# RC room.t -> Hermes chat_type
_ROOM_TYPE_MAP = {"d": "dm", "c": "channel", "p": "group"}

_SUB_MESSAGES = "mymsgs"
_SUB_ROOMS = "roomsch"

# Permanent-failure markers in a close/login error -> stop reconnecting.
_PERMANENT_AUTH_MARKERS = (
    "401",
    "403",
    "unauthorized",
    "m_unknown_token",
    "unknown-token",
    "invalid-token",
    "totp-required",
)

OnMessage = Callable[[Dict[str, Any], Optional[Dict[str, Any]]], Awaitable[None]]


class RocketChatDDP:
    """Receive-side DDP client. One instance owns its reconnect loop."""

    def __init__(
        self,
        base_url: str,
        token_cell: list,
        user_id: str,
        verify_tls: bool,
        on_message: OnMessage,
        rest: Any,
        dm_rooms: Set[str],
        *,
        ssl_ctx: Any = None,
        bot_username: str = "",
        password: str = "",
        set_fatal: Optional[Callable[[str, str], None]] = None,
        proxy: Optional[str] = None,
        watched: Optional[Mapping[str, Any]] = None,
        on_watched: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # ws:// for http, wss:// for https.
        self._ws_url = re.sub(r"^http", "ws", self._base_url) + "/websocket"
        self._token_cell = token_cell  # shared single-element cell (index 0)
        self._user_id = user_id
        self._verify_tls = verify_tls
        self._on_message = on_message
        self._rest = rest                 # RocketChatREST — for cold-room rooms.info
        self._dm_rooms = dm_rooms         # shared mutable set
        self._ssl_ctx = ssl_ctx           # shared TLS ctx from REST
        self._bot_username = bot_username
        self._password = password
        self._set_fatal = set_fatal
        self._proxy = proxy
        # Message ids whose updates (reactions) go to ``on_watched`` instead of
        # being filtered out: the adapter's pending approval prompts.
        self._watched = watched if watched is not None else {}
        self._on_watched = on_watched

        # DM/channel classification + env-driven gating live in the adapter
        # (single source of truth). This client only does the frame-level
        # self/system/republish/dedup filtering before handing messages over.

        self._ws: Any = None
        self._closing = False
        self._run_task: Optional[asyncio.Task] = None
        self._method_id = 0
        self._stream_ready = False
        # Loop time the current session started serving; None until it does.
        # Never 0.0 as a sentinel: the loop clock is monotonic, and a host that
        # booted minutes ago has small (even sub-hour) readings.
        self._serving_since: Optional[float] = None

        self._dedup = TTLDedup()
        self._room_type_cache: Dict[str, str] = {}

        # Off-loop inbound processing (see module docstring, step 5).
        self._inbound_slots = asyncio.Semaphore(_INBOUND_CONCURRENCY)
        self._room_locks: Dict[str, asyncio.Lock] = {}
        self._inbound_tasks: Set[asyncio.Task] = set()

    @property
    def _token(self) -> str:
        return self._token_cell[0] if self._token_cell else ""

    @property
    def stream_ready(self) -> bool:
        """True once the server confirmed the message-stream subscription."""
        return self._stream_ready

    def set_bot_username(self, username: str) -> None:
        self._bot_username = username

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def start(self) -> asyncio.Task:
        """Spawn the reconnect loop as a tracked task; return it."""
        self._closing = False
        self._run_task = asyncio.create_task(self._run_loop())
        return self._run_task

    async def close(self) -> None:
        """Stop reconnecting, close the ws, cancel the run task and in-flight inbound work."""
        self._closing = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # pragma: no cover - defensive
                pass
        task = self._run_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - defensive
                pass
        pending = [t for t in self._inbound_tasks if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._ws = None

    async def drain(self) -> None:
        """Wait until every inbound message handed off so far has been processed."""
        while True:
            pending = [t for t in self._inbound_tasks if not t.done()]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------ #
    # reconnect loop
    # ------------------------------------------------------------------ #
    async def _run_loop(self) -> None:
        attempts = 0
        while not self._closing:
            try:
                served = await self._connect_and_serve()
                # Only a genuinely long-lived session resets the backoff ladder.
                # A server that accepts -> subscribes -> closes immediately (flap,
                # idle-timeout, graceful close right after subscribe) returns
                # NORMALLY; without this gate that produced a tight zero-delay
                # reconnect spin and the 'attempts exhausted' fatal could never
                # fire. Treat a short-lived clean return like the
                # exception path: count it and back off.
                if served >= _RECONNECT_SESSION_OK_SECS:
                    attempts = 0
                    continue
                attempts += 1
                if attempts > _RECONNECT_MAX_ATTEMPTS:
                    logger.error(
                        "rocketchat DDP: reconnect attempts exhausted (%d)", attempts - 1
                    )
                    if self._set_fatal is not None:
                        self._set_fatal(
                            "rocketchat_reconnect", "RC DDP reconnect attempts exhausted"
                        )
                    return
                delay = self._backoff_delay(attempts)
                logger.warning(
                    "rocketchat DDP: short-lived session (%.1fs); reconnecting in "
                    "%.1fs (attempt %d/%d)",
                    served,
                    delay,
                    attempts,
                    _RECONNECT_MAX_ATTEMPTS,
                )
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except _PermanentAuthError as exc:
                logger.error("rocketchat DDP: permanent auth failure, stopping: %s", exc)
                if self._set_fatal is not None:
                    self._set_fatal("rocketchat_auth", f"RC DDP permanent auth failure: {exc}")
                return
            except Exception as exc:
                if self._is_permanent_error(str(exc)):
                    logger.error("rocketchat DDP: permanent failure, stopping: %s", exc)
                    if self._set_fatal is not None:
                        self._set_fatal("rocketchat_auth", f"RC DDP permanent failure: {exc}")
                    return
                # A session that served a healthy while before failing (recv
                # timeout, subscription ended, send error) is a fresh incident,
                # not another step of the same outage: restart the ladder.
                if self._served_seconds() >= _RECONNECT_SESSION_OK_SECS:
                    attempts = 0
                attempts += 1
                if attempts > _RECONNECT_MAX_ATTEMPTS:
                    logger.error("rocketchat DDP: reconnect attempts exhausted (%d)", attempts - 1)
                    if self._set_fatal is not None:
                        self._set_fatal(
                            "rocketchat_reconnect", "RC DDP reconnect attempts exhausted"
                        )
                    return
                delay = self._backoff_delay(attempts)
                logger.warning(
                    "rocketchat DDP: connection error (attempt %d/%d), reconnecting in %.1fs: %s",
                    attempts,
                    _RECONNECT_MAX_ATTEMPTS,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)

    def _served_seconds(self) -> float:
        """How long the last session served (0 if it never got to serve)."""
        if self._serving_since is None:
            return 0.0
        try:
            return max(0.0, asyncio.get_running_loop().time() - self._serving_since)
        except RuntimeError:  # pragma: no cover - no loop
            return 0.0

    @staticmethod
    def _backoff_delay(attempt: int) -> float:
        """Exponential backoff base 1s cap 60s, with +-50% jitter."""
        base = min(_RECONNECT_MAX_DELAY, _RECONNECT_BASE_DELAY * (2 ** (attempt - 1)))
        return max(0.0, base * (1.0 + random.uniform(-0.5, 0.5)))

    @staticmethod
    def _is_permanent_error(text: str) -> bool:
        low = text.lower()
        return any(marker in low for marker in _PERMANENT_AUTH_MARKERS)

    # ------------------------------------------------------------------ #
    # connect + serve one session
    # ------------------------------------------------------------------ #
    async def _connect_and_serve(self) -> float:
        """Connect, subscribe, and serve until the session ends.

        Returns the number of seconds the recv loop served, so the caller can
        distinguish a healthy long-lived session from an immediate flap.
        """
        import aiohttp

        connect_kwargs: Dict[str, Any] = {
            "heartbeat": _WS_HEARTBEAT,
            "max_msg_size": _MAX_FRAME_BYTES,
        }
        if self._ssl_ctx is not None:
            connect_kwargs["ssl"] = self._ssl_ctx
        if self._proxy and self._proxy.startswith(("http://", "https://")):
            connect_kwargs["proxy"] = self._proxy

        served_start: Optional[float] = None
        self._stream_ready = False
        self._serving_since = None
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(self._ws_url, **connect_kwargs) as ws:
                    self._ws = ws
                    self._check_endpoint(ws)
                    await self._handshake(ws)
                    await self._login_resume(ws)
                    await self._subscribe_all(ws)
                    logger.info("rocketchat DDP: connected + logged in; subscribing")
                    served_start = asyncio.get_running_loop().time()
                    self._serving_since = served_start
                    await self._recv_loop(ws)
        finally:
            self._ws = None
            self._stream_ready = False
        if served_start is None:
            return 0.0
        return max(0.0, asyncio.get_running_loop().time() - served_start)

    def _check_endpoint(self, ws) -> None:
        """Refuse a socket that ended up elsewhere (aiohttp follows handshake
        redirects): the resume token is sent over it next."""
        from urllib.parse import urlsplit

        final = getattr(getattr(ws, "_response", None), "url", None)
        if final is None:
            return
        want, got = urlsplit(self._ws_url), urlsplit(str(final))

        def key(parts):
            scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
            port = parts.port or (443 if scheme == "https" else 80)
            return scheme, (parts.hostname or "").lower(), port

        w, g = key(want), key(got)
        if w == g:
            return
        # Same host upgraded to TLS (ROCKETCHAT_URL says http, the server says https) is safe.
        if w[1] == g[1] and w[0] == "http" and g[0] == "https" and g[2] == 443:
            logger.warning("rocketchat DDP: server upgraded the WebSocket to TLS; set ROCKETCHAT_URL to https://")
            return
        raise _PermanentAuthError(
            f"WebSocket was redirected to {got.hostname}; refusing to send the token there"
        )

    async def _send_json(self, ws, obj: Dict[str, Any]) -> None:
        await ws.send_str(json.dumps(obj))

    async def _handshake(self, ws) -> None:
        await self._send_json(ws, {"msg": "connect", "version": "1", "support": ["1"]})
        # Await {"msg":"connected"}; if {"msg":"failed"} raise to reconnect.
        while True:
            raw = await ws.receive()
            data = self._decode(raw)
            if data is None:
                # control frame (close/error) during handshake
                raise ConnectionError("ws closed during handshake")
            if data.get("msg") == "connected":
                return
            if data.get("msg") == "failed":
                raise ConnectionError(f"DDP version negotiation failed: {data.get('version')}")
            if data.get("msg") == "ping":
                await self._send_json(ws, {"msg": "pong"})

    async def _login_resume(self, ws) -> None:
        """Send resume-login and AWAIT its result before subscribing.

        A rejected token surfaces here as a permanent error instead of a socket
        that looks connected while every subscription silently fails.
        """
        await self._send_json(
            ws,
            {
                "msg": "method",
                "method": "login",
                "id": "login",
                "params": [{"resume": self._token}],
            },
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LOGIN_RESULT_TIMEOUT
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise ConnectionError("DDP login result timeout")
            try:
                raw = await asyncio.wait_for(ws.receive(), timeout=remaining)
            except asyncio.TimeoutError:
                raise ConnectionError("DDP login result timeout") from None
            data = self._decode(raw)
            if data is None:
                raise ConnectionError("ws closed during login")
            if data.get("msg") == "ping":
                await self._send_json(ws, {"msg": "pong"})
                continue
            if data.get("msg") == "result" and data.get("id") == "login":
                err = data.get("error")
                if err:
                    # Auth errors are permanent; password relogin handled by REST.
                    raise _PermanentAuthError(json.dumps(err))
                # With a PAT, tokenExpires is far-future or absent, so no
                # pre-emptive relogin is scheduled.
                return
            # Ignore unrelated frames (added/changed) until our login result.

    async def _subscribe_all(self, ws) -> None:
        """(Re-)issue every subscription. Subs do not survive a reconnect."""
        # All messages in rooms the bot can read (joined rooms plus readable
        # public channels — the adapter filters on args[1].roomParticipant).
        await self._send_json(
            ws,
            {
                "msg": "sub",
                "id": _SUB_MESSAGES,
                "name": "stream-room-messages",
                "params": ["__my_messages__", False],
            },
        )
        # Keep _dm_rooms fresh (event-driven; replaces im.list polling).
        await self._send_json(
            ws,
            {
                "msg": "sub",
                "id": _SUB_ROOMS,
                "name": "stream-notify-user",
                "params": [f"{self._user_id}/rooms-changed", False],
            },
        )

    # ------------------------------------------------------------------ #
    # receive loop + ping/pong
    # ------------------------------------------------------------------ #
    async def _recv_loop(self, ws) -> None:
        import aiohttp

        # Bounded per-frame read: aiohttp's TCP-level heartbeat is the
        # first line of defence, but a wedged/half-open server can answer pings
        # at the transport layer while delivering no DDP frames. An application
        # bound on every read guarantees we drop into reconnect instead of
        # blocking forever ('connected but deaf').
        while not self._closing:
            try:
                raw = await asyncio.wait_for(ws.receive(), timeout=_RECV_TIMEOUT)
            except asyncio.TimeoutError:
                raise ConnectionError("DDP recv timeout (no frame within window)") from None
            if self._closing:
                break
            if raw.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                try:
                    data = json.loads(
                        raw.data if isinstance(raw.data, str) else raw.data.decode("utf-8")
                    )
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(data, dict):
                    await self._handle_frame(ws, data)
            elif raw.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                break

    async def _handle_frame(self, ws, data: Dict[str, Any]) -> None:
        msg = data.get("msg")
        if msg == "ping":
            # Answer both {"msg":"ping"} and {"msg":"ping","id":n}.
            pong: Dict[str, Any] = {"msg": "pong"}
            if "id" in data:
                pong["id"] = data["id"]
            await self._send_json(ws, pong)
            return

        if msg == "ready":
            if _SUB_MESSAGES in (data.get("subs") or []):
                self._stream_ready = True
                logger.info("rocketchat DDP: subscribed to the message stream")
            return

        if msg == "nosub":
            # The server refused or ended a subscription. Without it the client
            # would look connected while receiving nothing — reconnect instead.
            sub_id = data.get("id")
            error = json.dumps(data.get("error")) if data.get("error") else "no error detail"
            if sub_id == _SUB_MESSAGES:
                raise ConnectionError(f"message-stream subscription ended by server: {error}")
            logger.warning("rocketchat DDP: subscription %s ended by server: %s", sub_id, error)
            return

        if msg == "changed":
            collection = data.get("collection")
            fields = data.get("fields") or {}
            if collection == "stream-room-messages":
                args = fields.get("args") or []
                # args[0] is the message; args[1] (when present) is the
                # server's room metadata for this subscriber. Require message-shaped
                # fields (rid + u) so the metadata can never be dispatched itself.
                entry = args[0] if args else None
                meta = args[1] if len(args) > 1 and isinstance(args[1], dict) else None
                if (
                    isinstance(entry, dict)
                    and entry.get("_id")
                    and entry.get("rid")
                    and isinstance(entry.get("u"), dict)
                ):
                    try:
                        await self._classify_and_dispatch(entry, meta)
                    except Exception:
                        # one bad event never crashes the loop.
                        logger.warning(
                            "rocketchat DDP: error dispatching message", exc_info=True
                        )
            elif collection == "stream-notify-user":
                event_name = fields.get("eventName", "")
                if event_name.endswith("/rooms-changed"):
                    self._handle_rooms_changed(fields.get("args") or [])

    def _handle_rooms_changed(self, args: list) -> None:
        """``["inserted|updated|removed", {room...}]`` -> maintain _dm_rooms."""
        try:
            if len(args) < 2:
                return
            action = args[0]
            room = args[1] if isinstance(args[1], dict) else {}
            rid = room.get("_id")
            if not rid:
                return
            if action == "removed":
                self._dm_rooms.discard(rid)
                self._room_type_cache.pop(rid, None)
            elif room.get("t") == "d":
                self._dm_rooms.add(rid)
            else:
                self._dm_rooms.discard(rid)
        except Exception:  # pragma: no cover - defensive
            logger.debug("rocketchat DDP: rooms-changed parse error", exc_info=True)

    # ------------------------------------------------------------------ #
    # room-type resolution
    # ------------------------------------------------------------------ #
    async def resolve_chat_type(
        self, rid: str, meta: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """``dm`` / ``channel`` / ``group`` for ``rid``, or None if it cannot be determined.

        Prefers the stream's own room metadata, then the live DM set, then a
        cached ``rooms.info`` lookup. A failed lookup is NOT cached and NOT
        guessed: treating an unknown room as a channel would mention-gate a DM
        and silently drop it, so the caller drops the message loudly instead.
        """
        meta_type = _ROOM_TYPE_MAP.get((meta or {}).get("roomType") or "")
        if meta_type:
            self._remagent1_room_type(rid, meta_type)
            return meta_type
        if rid in self._dm_rooms:
            return "dm"
        cached = self._room_type_cache.get(rid)
        if cached is not None:
            return cached
        room = await self._rest.room_info(rid)
        chat_type = _ROOM_TYPE_MAP.get(room.get("t") or "") if isinstance(room, dict) else None
        if chat_type:
            self._remagent1_room_type(rid, chat_type)
        return chat_type

    def _remagent1_room_type(self, rid: str, chat_type: str) -> None:
        if chat_type == "dm":
            self._dm_rooms.add(rid)
        if rid not in self._room_type_cache and len(self._room_type_cache) >= _ROOM_TYPE_CACHE_MAX:
            self._room_type_cache.clear()
        self._room_type_cache[rid] = chat_type

    def cached_room_type(self, rid: str) -> Optional[str]:
        """The known type of ``rid`` without any network call."""
        if rid in self._dm_rooms:
            return "dm"
        return self._room_type_cache.get(rid)

    # ------------------------------------------------------------------ #
    # classification + dispatch
    # ------------------------------------------------------------------ #
    async def _classify_and_dispatch(
        self, msg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> None:
        """Apply the frame-level filters, then process the message off the read loop.

        Order: watched -> self -> system -> republished document -> dedup -> spawn.
        """
        # 0. An update of a watched message (a reaction on an approval prompt the
        # bot posted) — the filters below would drop it as the bot's own post.
        if self._on_watched is not None and msg.get("_id") in self._watched:
            self._spawn_task(self._on_watched(msg))
            return

        u = msg.get("u") or {}

        # 1. Self/loop guard — own posts return over __my_messages__.
        if u.get("_id") == self._user_id:
            return

        # 2. System message (join/leave/room-changed/pinned/...).
        if msg.get("t"):
            return

        # 3. A mutation of an existing message (edit, thread reply bumping the
        # root, reaction, pin, star) re-sends the whole document.
        if is_mutation_republish(msg):
            logger.debug("rocketchat DDP: ignored republished message document")
            return

        # 4. Replay dedup by _id.
        _id = msg.get("_id")
        if not _id or self._dedup.seen(str(_id)):
            return

        self._spawn_inbound(msg, meta)

    def _spawn_inbound(self, msg: Dict[str, Any], meta: Optional[Dict[str, Any]]) -> None:
        self._spawn_task(self._run_inbound(msg, meta))

    def _spawn_task(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._inbound_tasks.add(task)
        task.add_done_callback(self._inbound_tasks.discard)

    def _room_lock(self, rid: str) -> asyncio.Lock:
        lock = self._room_locks.get(rid)
        if lock is None:
            if len(self._room_locks) >= _ROOM_LOCKS_MAX:
                # Drop idle locks; a held lock stays so its room keeps ordering.
                for key in [k for k, v in self._room_locks.items() if not v.locked()]:
                    del self._room_locks[key]
            lock = asyncio.Lock()
            self._room_locks[rid] = lock
        return lock

    async def _run_inbound(self, msg: Dict[str, Any], meta: Optional[Dict[str, Any]]) -> None:
        rid = str(msg.get("rid") or "")
        try:
            async with self._room_lock(rid):
                async with self._inbound_slots:
                    await self._on_message(msg, meta)
        except asyncio.CancelledError:
            raise
        except Exception:
            # one bad event never takes the client down.
            logger.warning("rocketchat DDP: error handling inbound message", exc_info=True)

    # ------------------------------------------------------------------ #
    # outbound DDP methods (fire-and-forget)
    # ------------------------------------------------------------------ #
    async def call_method(self, method: str, params: list) -> None:
        """Fire-and-forget DDP ``method`` call (no result await)."""
        ws = self._ws
        # Snapshot the ws (reconnect loop may null/reassign it concurrently) and
        # skip a send on a closed/closing socket to avoid noisy debug logs.
        if ws is None or getattr(ws, "closed", False):
            return
        self._method_id += 1
        try:
            await self._send_json(
                ws,
                {
                    "msg": "method",
                    "method": method,
                    "id": f"m{self._method_id}",
                    "params": params,
                },
            )
        except Exception as exc:
            logger.debug("rocketchat DDP: call_method(%s) failed: %s", method, exc)

    async def notify_activity(
        self, rid: str, name: str, activities: list, tmid: Optional[str] = None
    ) -> None:
        """Typing indicator: ``stream-notify-room`` ``<rid>/user-activity``.

        Rocket.Chat 6+ replaced the legacy ``<rid>/typing`` event; the server
        silently drops an activity whose ``name`` is not the identity it
        expects (username, or display name under ``UI_Use_Real_Name``). An
        empty ``activities`` list clears the indicator.
        """
        if not rid or not name:
            return
        extras: Dict[str, Any] = {"tmid": tmid} if tmid else {}
        await self.call_method(
            "stream-notify-room", [f"{rid}/user-activity", name, list(activities), extras]
        )

    # ------------------------------------------------------------------ #
    # decode helper
    # ------------------------------------------------------------------ #
    @staticmethod
    def _decode(raw) -> Optional[Dict[str, Any]]:
        """Decode an aiohttp ws frame to a dict, or None for control frames."""
        import aiohttp

        if raw.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
            try:
                payload = raw.data if isinstance(raw.data, str) else raw.data.decode("utf-8")
                obj = json.loads(payload)
                return obj if isinstance(obj, dict) else None
            except (ValueError, UnicodeDecodeError):
                return {}
        return None


class _PermanentAuthError(Exception):
    """Raised on a DDP login auth error so the run loop stops reconnecting."""
