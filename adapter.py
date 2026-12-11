"""Rocket.Chat platform adapter for Hermes Agent.

``RocketChatAdapter`` is a ``BasePlatformAdapter`` that receives over DDP
(``realtime.py``) and sends/queries over REST (``rest.py``). It registers via
``ctx.register_platform(...)`` only (``plugin.py``) — zero core edits.

Design invariants:
  * ``register(ctx)`` MUST run before any adapter is constructed so
    ``Platform("rocketchat")`` resolves. ``__init__`` raises a clear
    ``RuntimeError`` otherwise rather than passing ``None`` to ``super()``.
  * TLS verification defaults ON; the verify flag flows into the single shared
    ``ssl_ctx`` used by both REST and WSS.
  * A platform lock keyed on ``(base_url, user_id)`` prevents two gateway
    processes from both subscribing to ``__my_messages__`` and double-replying.
  * Whether a message is for the agent is decided mechanically here, before the
    model: filter order is allowlist → room type → membership → delegation /
    bot policy → channel gating → gateway authorization → side effects
    (downloads, thread history) → dispatch. An ignored message costs no tokens
    and no REST calls.
  * Sends are idempotent (client-supplied ``_id``), split in the UTF-16 units
    the server counts, and failures are classified into
    ``error_kind``/``retryable`` against the shared ``SEND_ERROR_KINDS``.
"""
from __future__ import annotations

import dataclasses as _dataclasses
import logging
import mimetypes
import re
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    resolve_channel_prompt,
)

try:  # Older builds may not export the skill resolver; degrade to "no bindings".
    from gateway.platforms.base import resolve_channel_skills  # type: ignore
except Exception:  # pragma: no cover - defensive
    def resolve_channel_skills(config_extra, channel_id, parent_id=None):  # type: ignore
        return None

from . import env_scrub
from .commands import normalize_bang_command, strip_leading_mention
from .delegation import LEDGER, RESULT, TASK, Delegation, build_envelope, is_bot_sender, parse_envelope
from .format import MAX_MESSAGE_LENGTH, format_message as _format_message
from .format import random_message_id as _random_message_id
from .filters import parse_rc_timestamp
from .format import defuse_mentions, utf16_len
from .media import collect_inbound_media
from .realtime import _ROOM_TYPE_MAP, RocketChatDDP
from .rest import RocketChatREST
from .settings import (
    BOT_MESSAGE_POLICIES,
    DM_POLICIES,
    TOOL_SETTINGS,
    auth_token,
    base_url,
    bot_user_id,
    export_to_env,
    get_bool,
    get_choice,
    get_csv,
    get_int,
    get_str,
    verify_tls,
)

logger = logging.getLogger(__name__)

__all__ = ["RocketChatAdapter", "MAX_MESSAGE_LENGTH", "_random_message_id"]

# ``SendResult.error_kind`` exists on current builds but not on older ones; strip
# the kwarg where it is missing so failure paths never raise TypeError.
# ``retryable`` is present on all supported builds.
_SR_SUPPORTS_ERROR_KIND = "error_kind" in {f.name for f in _dataclasses.fields(SendResult)}
_MESSAGE_EVENT_FIELDS = frozenset(f.name for f in _dataclasses.fields(MessageEvent))


def _send_result(**kwargs: Any) -> SendResult:
    """Construct a ``SendResult``, dropping ``error_kind`` on builds without it."""
    if not _SR_SUPPORTS_ERROR_KIND:
        kwargs.pop("error_kind", None)
    return SendResult(**kwargs)


# Cap on the per-thread memory sets used by the mention bypass. A busy server
# would otherwise grow them without bound for the life of the process.
_THREAD_MEMORY_MAX = 512

# A person refused a DM (ROCKETCHAT_DM_POLICY=allowlist) is told so at most once
# per hour — their follow-ups in that hour are dropped quietly.
_DM_DECLINE_COOLDOWN = 3600.0
_ADMIN_CACHE_TTL = 300.0       # ROCKETCHAT_DM_POLICY=admins: a definite answer
_ADMIN_CACHE_FAIL_TTL = 60.0   # ... and a failed lookup

# Every Rocket.Chat adapter alive in this process. One multiplexed gateway serves
# several Hermes profiles — one bot user each — so a DM from a sibling profile's
# bot is a teammate (delegation, hand-offs), never a stranger to turn away.
_LIVE_ADAPTERS: "weakref.WeakSet[RocketChatAdapter]" = weakref.WeakSet()

# Thread-context backfill. An RC thread can hold hundreds of messages, so
# both the message count and the total characters are capped — an unbounded
# prepend would blow the first turn's context window.
_THREAD_CONTEXT_TTL = 300.0           # seconds; re-fetch at most once per window
_THREAD_CONTEXT_CACHE_MAX = 256       # distinct threads remembered
_THREAD_CONTEXT_MAX_CHARS = 12000     # hard cap on the assembled block
_THREAD_CONTEXT_PER_MSG_CHARS = 1500  # per-message truncation inside the block
_THREAD_CONTEXT_MEDIA_MAX = 4         # files from missed thread messages attached per turn
_UNVERIFIED = " [unverified sender]"     # label suffix: the gateway would not authorise this sender
# Hermes' /new and its alias /reset: the session starts empty after them.
_SESSION_RESETS = frozenset({"/new", "/reset"})
# Session metadata: server time of the last thread message handed to the agent as a
# turn. Lives in Hermes' own session entry, so it survives restarts and /new clears it.
_THREAD_MARK_KEY = "rocketchat_thread_seen"
# How a peer agent's delegation result is posted into the thread that asked for it.
_RELAY_PREFIX = "🤝 Result from @"

# Exec-approval prompts (see send_exec_approval). While one waits, "!approve" /
# "!deny" in its thread need no @mention, and a reaction on the prompt answers it.
_APPROVAL_REPLY_RE = re.compile(r"^[!/](?:approve|deny)(?=$|\s)", re.IGNORECASE)
_APPROVAL_REACTIONS = {
    ":white_check_mark:": "!approve",
    ":heavy_check_mark:": "!approve",
    ":ballot_box_with_check:": "!approve",
    ":x:": "!deny",
    ":negative_squared_cross_mark:": "!deny",
}
_APPROVAL_SEED_REACTIONS = (":white_check_mark:", ":x:")  # the bot offers these to click
_APPROVAL_PROMPTS_MAX = 64
# Marks the command a reaction stands for (see _on_approval_prompt_update).
_FROM_REACTION = "_rocketchat_from_reaction"

# Thread topic: a short label derived from the thread root. Goes into the
# CACHED system prompt, so it must stay short and byte-stable per thread.
_THREAD_TOPIC_MAX_CHARS = 120

# DM rooms currently answering a delegated task (their replies are wrapped as
# terminal results). Bounded; oldest forgotten first.
_DELEGATION_ROOMS_MAX = 256
# "[hermes-delegation:v1:result:<32 hex>]\n" plus slack.
_ENVELOPE_RESERVE = 64

# Progress reaction on the triggering message: an hourglass while the agent
# works, removed when it is done (the reply is the signal); a cross on failure.
_REACTION_WORKING = ":hourglass_flowing_sand:"
_REACTION_FAILED = ":x:"


def _remember_bounded(store: "OrderedDict[str, Any]", key: str, cap: int, value: Any = None) -> None:
    """Insert ``key`` into an insertion-ordered map, evicting the OLDEST first.

    Deliberately stricter than Slack's equivalent (which discards an arbitrary
    half of a plain ``set`` on overflow): evicting oldest-first means the threads
    most likely to still be live are the ones retained, and eviction is
    deterministic — so a test can assert it.
    """
    if key in store:
        store.move_to_end(key)
        if value is not None:
            store[key] = value
        return
    store[key] = value
    while len(store) > cap:
        store.popitem(last=False)


class _ApprovalPrompt:
    """An exec-approval prompt the bot posted that may still be waiting."""

    __slots__ = ("rid", "thread_root", "session_key", "seen")

    def __init__(self, rid: str, thread_root: Optional[str], session_key: str) -> None:
        self.rid = rid
        self.thread_root = thread_root
        self.session_key = session_key
        self.seen: set = set()  # (shortcode, username) reactions already acted on


class RocketChatAdapter(BasePlatformAdapter):
    """Rocket.Chat gateway adapter (DDP receive + REST send)."""

    # Base reads these via plain attribute / getattr.
    splits_long_messages = True      # send() chunks via truncate_message(MAX_MESSAGE_LENGTH)
    supports_code_blocks = True      # RC renders ``` fences
    supports_async_delivery = True   # DDP push after a turn ends
    # What users can always TYPE to reach Hermes commands: Rocket.Chat's web and
    # desktop clients reject unknown "/commands" in the composer, so the gateway
    # tells users to type "!approve", "!new" … (see commands.py). "/cmd" still
    # works wherever the client delivers it.
    typed_command_prefix = "!"

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    def __init__(self, config: PlatformConfig) -> None:
        # registration must precede construction. Platform("rocketchat")
        # returns None until register(ctx) ran. Raise a legible error rather
        # than passing None to super() (which would AttributeError later).
        platform = Platform("rocketchat")
        if platform is None:
            raise RuntimeError(
                "rocketchat platform not registered; call register(ctx) before "
                "constructing RocketChatAdapter"
            )
        super().__init__(config, platform)

        extra = getattr(config, "extra", {}) or {}
        # The agent tools only see the environment; let config.yaml reach them.
        export_to_env(extra, TOOL_SETTINGS)

        # Connection (settings.py: config.yaml extra wins, then env).
        self._base_url = base_url(extra)
        self._token = auth_token(extra, config.token)
        self._user_id = bot_user_id(extra)
        self._username = get_str(extra, "username", "ROCKETCHAT_USERNAME")
        self._password = get_str(None, None, "ROCKETCHAT_PASSWORD")  # relogin only; env only
        # TLS verify default ON (S1); only an explicit opt-out disables it.
        self._verify_tls = verify_tls(extra)

        # Identity (refreshed from GET /me in connect()).
        self._bot_user_id = self._user_id
        self._bot_username = self._username
        _LIVE_ADAPTERS.add(self)
        self._typing_name = ""

        # Shared single-element token cell (REST + DDP both read/write index 0)
        # so a relogin token swap propagates across both layers.
        self._token_cell: List[str] = [self._token]

        # State.
        self._rest: Optional[RocketChatREST] = None
        self._ddp: Optional[RocketChatDDP] = None
        self._dm_rooms: set = set()       # shared with DDP (same object)
        self._closing = False
        self._lock_acquired = False

        # Reply mode — RC threads are first-class via tmid. Anything other
        # than "thread" posts flat.
        self._reply_mode = get_str(extra, "reply_mode", "ROCKETCHAT_REPLY_MODE", "thread").lower()

        # Gating (read once; the README documents each lever).
        self._require_mention = get_bool(extra, "require_mention", "ROCKETCHAT_REQUIRE_MENTION", True)
        self._allowed_channels = set(get_csv(extra, "allowed_channels", "ROCKETCHAT_ALLOWED_CHANNELS"))
        self._free_response_channels = set(
            get_csv(extra, "free_response_channels", "ROCKETCHAT_FREE_RESPONSE_CHANNELS")
        )
        # __my_messages__ also streams public rooms the bot can read but never
        # joined; answering there would surprise people. The invite is the
        # deliberate step.
        self._require_membership = get_bool(
            extra, "require_membership", "ROCKETCHAT_REQUIRE_MEMBERSHIP", True
        )
        # Ordinary messages from other bots: "mentions" (default) answers only an
        # explicit @mention — enough to stop two agents acking each other, while
        # an integration can still call the bot. Delegation tasks always run.
        self._bot_messages = get_choice(
            extra, "bot_messages", "ROCKETCHAT_BOT_MESSAGES", "mentions", BOT_MESSAGE_POLICIES
        )
        self._bot_peers = get_csv(extra, "bot_peers", "ROCKETCHAT_BOT_PEERS")
        # Private conversations (see _dm_allowed). Off by default except for
        # server admins ("admins"); "allowlist" keeps DMs to a few named people,
        # "open" lets everyone in. Others get one short pointer to the channels.
        self._dm_policy = get_choice(extra, "dm_policy", "ROCKETCHAT_DM_POLICY", "admins", DM_POLICIES)
        self._dm_allowed_users = frozenset(
            u.lstrip("@").casefold()
            for u in get_csv(extra, "dm_allowed_users", "ROCKETCHAT_DM_ALLOWED_USERS")
        )
        self._dm_decline_message = get_str(extra, "dm_decline_message", "ROCKETCHAT_DM_DECLINE_MESSAGE")
        self._dm_declined: "OrderedDict[str, float]" = OrderedDict()  # uid -> monotonic ts
        # uid -> (monotonic ts, is a server admin) for ROCKETCHAT_DM_POLICY=admins
        self._admin_cache: "OrderedDict[str, Tuple[float, bool]]" = OrderedDict()
        self._warned_admin_roles = False
        self._reactions = get_bool(extra, "reactions", "ROCKETCHAT_REACTIONS", True)
        self._allow_private_file_redirects = get_bool(
            extra, "allow_private_file_redirects", "ROCKETCHAT_ALLOW_PRIVATE_FILE_REDIRECTS", False
        )

        # Thread-scoped mention bypass (see _thread_bypasses_mention). Being
        # inside a bounded side-conversation the bot is part of IS the
        # addressing, so follow-ups there don't need a fresh @mention.
        # Insertion-ordered sets, oldest evicted past _THREAD_MEMORY_MAX.
        self._bot_thread_roots: "OrderedDict[str, None]" = OrderedDict()
        self._mentioned_threads: "OrderedDict[str, None]" = OrderedDict()
        # Thread-root cache (the root is re-read at most once per TTL): tmid-scoped,
        # bounded. value = (fetched_at, root_text, root_is_own, root_message)
        self._thread_ctx_cache: "OrderedDict[str, Tuple[float, str, bool, Any]]" = OrderedDict()
        # Turns handed to the gateway whose thread mark is not saved yet (it is saved
        # when the turn completes — a first turn has no session before then).
        # message id -> (rid, thread root, chat_type, server time)
        self._turn_marks: "OrderedDict[str, Tuple[str, str, str, float]]" = OrderedDict()
        self._thread_context_limit = get_int(
            extra, "thread_context_limit", "ROCKETCHAT_THREAD_CONTEXT_LIMIT", 50,
            minimum=0, maximum=200,
        )
        # STRICT mode disables the bypass entirely: every turn needs a mention.
        # The reason is not paranoia — two mention-free bots sharing a thread
        # ack each other forever. Keep this escape hatch.
        self._strict_mention = get_bool(extra, "strict_mention", "ROCKETCHAT_STRICT_MENTION", True)
        # Whether an @all / @here BROADCAST counts as addressing the bot.
        # Default FALSE: a broadcast addresses the room, not the agent, and
        # treating it as a mention drags the agent into every announcement.
        self._respond_to_all_here = get_bool(
            extra, "respond_to_all_here", "ROCKETCHAT_RESPOND_TO_ALL_HERE", False
        )

        # "<dm rid>:<task thread root>" answering a delegated task -> delegation id.
        self._delegation_threads: "OrderedDict[str, str]" = OrderedDict()
        # Message ids that passed the gateway preflight (eligible for reactions).
        self._reactable: "OrderedDict[str, None]" = OrderedDict()
        self._reaction_chains: Dict[str, Any] = {}
        # Exec-approval prompts by message id (see send_exec_approval). Shared with
        # the DDP client, which hands over reaction updates on these messages.
        self._approval_prompts: "OrderedDict[str, _ApprovalPrompt]" = OrderedDict()
        self._fatal_notify_tasks: set = set()

        # Proxy for REST/WSS, reused at runtime.
        try:
            from gateway.platforms.base import resolve_proxy_url

            self._proxy = resolve_proxy_url(platform_env_var="ROCKETCHAT_PROXY")
        except Exception:  # pragma: no cover - defensive
            self._proxy = None

        self._init_access_control()

    def _init_access_control(self) -> None:
        """The optional managed allowlist and the owner's access-request pings."""
        # User allowlist hard gate (optional). When ROCKETCHAT_ALLOWLIST_FILE is
        # set, the plugin enforces a managed, hot-reloaded file-based allowlist
        # itself, dropping non-allowlisted senders BEFORE the agent runs. When
        # unset, this stays None and the gateway's own allowlist
        # (allowed_users_env / ROCKETCHAT_ALLOW_ALL_USERS) governs.
        self._allowlist = None
        allow_path = get_str(None, None, "ROCKETCHAT_ALLOWLIST_FILE")
        if allow_path:
            try:
                from .allowlist import RocketChatAllowlist

                self._allowlist = RocketChatAllowlist(
                    allow_path, get_str(None, None, "ROCKETCHAT_AUDIT_LOG") or None
                )
                logger.info("rocketchat: user allowlist hard-gate ACTIVE (file=%s)", allow_path)
            except Exception:  # pragma: no cover - defensive
                # The operator explicitly opted into the file-based hard gate.
                # Do NOT silently fall back to the env-based allowlist (a quiet
                # downgrade of the stated security posture) — install a deny-all
                # sentinel so the gate stays ON and fails closed loudly.
                logger.error(
                    "rocketchat: failed to initialise allowlist gate; FAILING CLOSED "
                    "(deny-all) because ROCKETCHAT_ALLOWLIST_FILE is set (file=%s)",
                    allow_path,
                    exc_info=True,
                )
                from .allowlist import DenyAllAllowlist

                self._allowlist = DenyAllAllowlist()

        # Proactive owner notification on a blocked access request (#2). When a
        # NOT-allowlisted sender messages the bot, ping the OWNER'S CONTROL CHANNEL
        # PROGRAMMATICALLY (no LLM in the loop). The channel is PLATFORM-AGNOSTIC:
        # ROCKETCHAT_ACCESS_NOTIFY_TARGET="<platform>:<chat_id>" — e.g.
        # "telegram:123", "slack:U123". Delivery routes through the gateway's
        # GENERIC adapter registry for THAT platform. Unset => notifications off
        # (audit log only). The ping carries the sender's UUID (the match key) so
        # approval is never name-ambiguous. Deduped per-uuid (default 6h).
        self._notify_enabled = get_bool(None, None, "ROCKETCHAT_ACCESS_NOTIFY", True)
        self._notify_platform, self._notify_chat_id = self._parse_notify_target(
            get_str(None, None, "ROCKETCHAT_ACCESS_NOTIFY_TARGET")
        )
        self._notify_cooldown = float(
            get_int(None, None, "ROCKETCHAT_ACCESS_NOTIFY_COOLDOWN", 21600, minimum=0, maximum=7 * 86400)
        )
        self._notified: dict = {}      # uid -> monotonic ts (notify dedup)
        self._notify_tasks: set = set()
        if self._allowlist is not None and self._notify_enabled and not (
            self._notify_platform and self._notify_chat_id
        ):
            logger.info(
                "rocketchat: access-request notifications are ON but no target is "
                "configured — set ROCKETCHAT_ACCESS_NOTIFY_TARGET=<platform>:<chat_id> "
                "(e.g. telegram:123). Until then, blocked requests are recorded in "
                "the audit log only."
            )

    @staticmethod
    def _parse_notify_target(raw: str) -> Tuple[Optional[str], Optional[str]]:
        """Parse "<platform>:<chat_id>" -> (platform_lower, chat_id).

        Platform-AGNOSTIC: the operator names whichever channel they control
        (telegram, slack, discord, signal, ...). Returns (None, None) when unset
        or malformed.
        """
        raw = (raw or "").strip()
        if ":" not in raw:
            return (None, None)
        platform, _, chat = raw.partition(":")
        platform, chat = platform.strip().lower(), chat.strip()
        return (platform, chat) if (platform and chat) else (None, None)

    # ------------------------------------------------------------------ #
    # proactive owner notification on a blocked access request (#2 / #4)
    # ------------------------------------------------------------------ #
    def _spawn_blocked_notification(self, u: Dict[str, Any], preview: str) -> None:
        """Fire-and-forget owner ping — never blocks or raises on the recv path."""
        if not (self._notify_enabled and self._notify_platform and self._notify_chat_id):
            return
        try:
            import asyncio

            task = asyncio.create_task(self._notify_owner_blocked(u, preview))
            self._notify_tasks.add(task)
            task.add_done_callback(self._notify_tasks.discard)
        except Exception:  # pragma: no cover - defensive
            logger.debug("rocketchat notify: could not schedule", exc_info=True)

    async def _notify_owner_blocked(self, u: Dict[str, Any], preview: str) -> None:
        try:
            uid = str((u or {}).get("_id") or "")
            if not uid:
                return
            now = time.monotonic()
            last = self._notified.get(uid)
            # Not a 0.0 default: monotonic time is small right after boot.
            if last is not None and now - last < self._notify_cooldown:
                return
            if len(self._notified) > 1000:
                self._notified.clear()
            self._notified[uid] = now
            uname = (u or {}).get("username") or "(unknown)"
            from .paths import cli_prefix

            cmd = f'{cli_prefix()} allowlist add {uname} --id {uid} --reason "approved by owner"'
            text = (
                "\U0001f514 Rocket.Chat access request\n"
                f"@{uname} (id: {uid}) is not on the allowlist but messaged the bot.\n"
                f'"{(preview or "")[:140]}"\n\n'
                f"Approve:  {cmd}\n"
                f"Or tell me: allow id {uid}"
            )
            await self._send_owner_notification(text)
        except Exception:  # pragma: no cover - notify must never break handling
            logger.debug("rocketchat notify: failed", exc_info=True)

    async def _send_owner_notification(self, text: str) -> bool:
        """Deliver an owner notification to the configured control channel —
        whatever platform it is. Routes through the gateway's GENERIC adapter
        registry; there is NO platform-specific code here. Returns True on
        delivery; never raises.
        """
        platform_name, chat_id = self._notify_platform, self._notify_chat_id
        if not (platform_name and chat_id):
            return False
        # Tier 1: the live in-process adapter for the target platform.
        try:
            runner = getattr(self, "gateway_runner", None)
            if runner is None:
                from gateway.run import _gateway_runner_ref

                runner = _gateway_runner_ref()
            if runner is not None:
                adapter = None
                try:
                    adapter = runner.adapters.get(Platform(platform_name))
                except Exception:
                    adapter = None
                if adapter is not None:
                    res = await adapter.send(chat_id=str(chat_id), content=text)
                    if getattr(res, "success", False):
                        return True
        except Exception:
            logger.debug(
                "rocketchat notify: live adapter path failed (%s)", platform_name, exc_info=True
            )
        # Tier 2: the target platform's registered standalone_sender_fn (generic).
        try:
            from gateway.platform_registry import platform_registry

            entry = platform_registry.get(platform_name)
            if entry is not None and entry.standalone_sender_fn is not None:
                res = await entry.standalone_sender_fn(None, str(chat_id), text)
                if isinstance(res, dict) and res.get("success"):
                    return True
        except Exception:
            logger.debug(
                "rocketchat notify: standalone sender failed (%s)", platform_name, exc_info=True
            )
        return False

    # ------------------------------------------------------------------ #
    # connect / disconnect
    # ------------------------------------------------------------------ #
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        # 1. Config guard — log WHICH field is missing (parity with MM).
        missing = []
        if not self._base_url:
            missing.append("URL")
        if not self._token:
            missing.append("token")
        if not self._user_id:
            missing.append("user_id")
        if missing:
            logger.error("rocketchat: not configured (missing: %s)", ", ".join(missing))
            return False

        # 2. Acquire the platform lock keyed on (base_url, user_id).
        # Signature: _acquire_platform_lock(scope, identity, resource_desc).
        if not self._acquire_platform_lock(
            "rocketchat",
            f"{self._base_url}|{self._user_id}",
            "Rocket.Chat bot account",
        ):
            return False
        self._lock_acquired = True

        # Keep the bot token out of the agent's shell (idempotent; see env_scrub).
        env_scrub.install()

        # 3. Build + open the REST client.
        self._rest = RocketChatREST(
            self._base_url,
            self._token,
            self._user_id,
            self._verify_tls,
            token_cell=self._token_cell,
            password=self._password,
            username=self._username,
            proxy=self._proxy,
        )
        await self._rest.open()

        try:
            # 4. Identity from GET /me.
            me = await self._rest.get("me")
            bot_id = me.get("_id", "") if isinstance(me, dict) else ""
            if bot_id:
                self._bot_user_id = bot_id
                self._bot_username = me.get("username", self._username) or self._username
            # a non-empty bot id is REQUIRED before subscribing, else the
            # self-loop filter cannot fire and the bot replies to itself.
            if not self._bot_user_id:
                logger.error("rocketchat: /me returned no _id and ROCKETCHAT_USER_ID empty; aborting")
                await self._teardown_on_connect_failure()
                return False
            self._typing_name = await self._resolve_typing_name(me if isinstance(me, dict) else {})

            # 5. Seed DM room set from subscriptions.get (also kept live via
            #    rooms-changed).
            subs = await self._rest.get("subscriptions.get")
            for sub in (subs.get("update") or []) if isinstance(subs, dict) else []:
                if isinstance(sub, dict) and sub.get("t") == "d" and sub.get("rid"):
                    self._dm_rooms.add(sub["rid"])
                elif isinstance(sub, dict) and sub.get("t") == "d" and sub.get("_id"):
                    # Some versions key the room id as _id on the subscription.
                    self._dm_rooms.add(sub["_id"])

            # 6. Build + start the DDP client, wiring in the REST ref + shared
            #    dm_rooms set + shared token cell + shared TLS ctx.
            self._ddp = RocketChatDDP(
                self._base_url,
                self._token_cell,
                self._bot_user_id,
                self._verify_tls,
                self._on_ddp_message,
                self._rest,
                self._dm_rooms,
                ssl_ctx=self._rest.ssl_ctx,
                bot_username=self._bot_username,
                password=self._password,
                set_fatal=self._on_ddp_fatal,
                proxy=self._proxy,
                watched=self._approval_prompts,
                on_watched=self._on_approval_prompt_update,
            )
            self._track_task(self._ddp.start())

            # 7. Mark connected.
            self._mark_connected()
            logger.info(
                "rocketchat: connected as @%s (%s)", self._bot_username, self._bot_user_id
            )
            return True
        except Exception as exc:
            logger.error("rocketchat: connect failed: %s", exc, exc_info=True)
            await self._teardown_on_connect_failure()
            return False

    async def _resolve_typing_name(self, me: Dict[str, Any]) -> str:
        """The identity the server accepts in ``user-activity`` frames.

        The server compares it with ``user.name`` when the workspace setting
        ``UI_Use_Real_Name`` is on and with ``user.username`` otherwise, and
        silently drops a mismatch. A failed lookup keeps the username.
        """
        username = me.get("username") if isinstance(me.get("username"), str) else ""
        display = me.get("name") if isinstance(me.get("name"), str) else ""
        username = username or self._bot_username
        if not display or self._rest is None:
            return username
        try:
            data = await self._rest.get("settings.public", {"_id": "UI_Use_Real_Name"})
        except Exception:
            return username
        for entry in (data.get("settings") or []) if isinstance(data, dict) else []:
            if isinstance(entry, dict) and entry.get("_id") == "UI_Use_Real_Name":
                return display if entry.get("value") is True else username
        return username

    def _track_task(self, task) -> None:
        """Track a background task on the base's bookkeeping set if present."""
        try:
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        except Exception:  # pragma: no cover - defensive
            pass

    def _on_ddp_fatal(self, code: str, message: str) -> None:
        """Bridge the DDP client's fatal signal to the gateway.

        ``_set_fatal_error`` only records state; the runner reconnects the
        platform (or marks it failed, for a rejected token) only when told via
        ``_notify_fatal_error()``. Without that, a DDP loop that gave up left the
        bot deaf for good while REST sends still worked. The notification runs in
        its own task, outside ``_background_tasks``: the runner's handler calls
        ``disconnect()``, which cancels those.
        """
        retryable = code != "rocketchat_auth"
        try:
            self._set_fatal_error(code, message, retryable=retryable)
        except Exception:  # pragma: no cover - defensive
            logger.error("rocketchat: %s: %s", code, message)
        notify = getattr(self, "_notify_fatal_error", None)
        if not callable(notify):
            return
        try:
            import asyncio

            task = asyncio.get_running_loop().create_task(notify())
        except RuntimeError:  # pragma: no cover - no running loop
            return
        self._fatal_notify_tasks.add(task)
        task.add_done_callback(self._fatal_notify_tasks.discard)

    async def _teardown_on_connect_failure(self) -> None:
        """Close REST/DDP and release the lock after a failed connect."""
        if self._ddp is not None:
            try:
                await self._ddp.close()
            except Exception:  # pragma: no cover - defensive
                pass
            self._ddp = None
        if self._rest is not None:
            try:
                await self._rest.close()
            except Exception:  # pragma: no cover - defensive
                pass
            self._rest = None
        if self._lock_acquired:
            self._release_platform_lock()
            self._lock_acquired = False

    async def disconnect(self) -> None:
        self._closing = True
        if self._ddp is not None:
            try:
                await self._ddp.close()
            except Exception:  # pragma: no cover - defensive
                logger.debug("rocketchat: error closing DDP", exc_info=True)
        if self._rest is not None:
            try:
                await self._rest.close()
            except Exception:  # pragma: no cover - defensive
                logger.debug("rocketchat: error closing REST", exc_info=True)
        # Cancel any tracked background tasks; await them so CancelledError is
        # actually swallowed and no task orphans into the loop's default handler
        # ('Task exception was never retrieved'). Holds regardless of which
        # tasks are tracked or call order relative to _ddp.close().
        import asyncio as _asyncio

        pending = [t for t in list(getattr(self, "_background_tasks", set())) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await _asyncio.gather(*pending, return_exceptions=True)
        # Always release the platform lock (even on error paths).
        if self._lock_acquired:
            self._release_platform_lock()
            self._lock_acquired = False
        self._mark_disconnected()

    def is_connected(self) -> bool:
        return bool(getattr(self, "_running", False))

    # ------------------------------------------------------------------ #
    # inbound: DDP callback -> classify -> MessageEvent
    # ------------------------------------------------------------------ #
    async def _on_ddp_message(
        self, msg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> None:
        """Receive a frame-filtered message (self/system/republish/dedup done).

        Wrapped broadly: one bad event never crashes the loop.
        """
        try:
            await self._handle_inbound(msg, meta)
        except Exception:
            logger.warning("rocketchat: error handling inbound message", exc_info=True)

    async def _handle_inbound(
        self, msg: Dict[str, Any], meta: Optional[Dict[str, Any]] = None
    ) -> None:
        u = msg.get("u") or {}
        rid = msg.get("rid") or ""
        _id = msg.get("_id") or ""
        tmid = msg.get("tmid")
        text = msg.get("msg", "") or ""
        meta = meta if isinstance(meta, dict) else {}

        if not rid or not isinstance(text, str):
            return

        # 0. The result of a delegation THIS agent started, arriving in the very
        #    DM its task went to (a verified two-member DM with the peer), goes
        #    back to the conversation that asked for it. Never a turn.
        kind, delegation_id, body = parse_envelope(text)
        if kind == RESULT:
            entry = LEDGER.lookup(delegation_id, rid)
            if entry is not None:
                await self._relay_delegation_result(entry, body)
                return

        # 1. USER ALLOWLIST — hard gate (access control). When active, drop
        #    messages from non-allowlisted senders BEFORE any agent work: no token
        #    spend, no prompt-injection surface. Applies to BOTH DMs and channel
        #    @mentions. Hot-reloaded (mtime-cached) so edits need no gateway
        #    restart. Inactive (None) => the gateway's own allowlist governs.
        if self._allowlist is not None and not self._allowlist.is_allowed(u.get("_id")):
            # Dropped either way. Recorded (audit log, owner ping) only when the
            # message was meant for the bot — a DM or a mention in a room the bot
            # belongs to — never for ordinary chatter streamed from public rooms.
            # Decided without any REST call, so a stranger still costs no work.
            is_dm_hint = rid in self._dm_rooms or meta.get("roomType") == "d"
            joined = meta.get("roomParticipant") is not False
            if joined and (is_dm_hint or self._is_mentioned(msg, allow_broadcast=False)):
                self._allowlist.audit_blocked(u, rid, text, is_dm_hint)
                self._spawn_blocked_notification(u, text)
            return

        # 2. Room type — the stream's metadata first, REST only for a cold room.
        assert self._ddp is not None
        chat_type = await self._ddp.resolve_chat_type(rid, meta)
        if chat_type is None:
            # Guessing "channel" would mention-gate a DM and drop it silently.
            logger.warning("rocketchat: dropping a message whose room type is unknown (rid=%s)", rid)
            return
        is_dm = chat_type == "dm"

        # 3. Membership — __my_messages__ also streams readable public rooms.
        if meta.get("roomParticipant") is False and self._require_membership:
            logger.debug("rocketchat: ignored message from a room the bot has not joined")
            return

        # 3b. Private conversations — only the DM allowlist (and peer agents, for
        #     delegation) may talk to the agent in a DM. A person gets a short
        #     pointer to the channels, at most once per cooldown; a bot gets
        #     nothing (two bots must never trade auto-replies).
        if is_dm and not await self._dm_allowed(u):
            logger.info(
                "rocketchat: declined a DM from @%s (ROCKETCHAT_DM_POLICY=%s)",
                u.get("username") or u.get("_id"), self._dm_policy,
            )
            if not is_bot_sender(msg, self._bot_peers):
                await self._decline_dm(u, rid, tmid)
            return

        # 4. Delegation envelopes (DM only) and the bot-sender policy.
        if kind is not None and not is_dm:
            kind = delegation_id = None  # in channels an envelope is ordinary text
        if kind == RESULT:
            logger.info("rocketchat: ignored terminal delegation result")
            return
        gateway_control = True
        if kind == TASK:
            if not body.strip() or "allow_gateway_control" not in _MESSAGE_EVENT_FIELDS:
                if body.strip():
                    logger.warning(
                        "rocketchat: this Hermes build cannot run a delegated task without "
                        "gateway control; task ignored"
                    )
                return
            text = body
            # A peer agent may request a turn, never /restart, /update, /model …
            gateway_control = False
        is_bot = is_bot_sender(msg, self._bot_peers)
        # Unless ROCKETCHAT_BOT_MESSAGES=all, a bot addresses the agent only with a
        # DIRECT mention: no broadcast, no thread bypass, no free-response room.
        restricted_bot = is_bot and self._bot_messages != "all"
        mentioned = self._is_mentioned(msg, allow_broadcast=not restricted_bot)
        if restricted_bot and kind != TASK:
            if self._bot_messages == "ignore" or not mentioned:
                logger.debug("rocketchat: ignored bot message (ROCKETCHAT_BOT_MESSAGES=%s)", self._bot_messages)
                return
        if is_dm and kind is None and not is_bot and self._reply_mode != "thread":
            # Flat mode has one conversation per DM: a person writing there ends
            # the delegation exchange, so replies stop being wrapped as results.
            # (In thread mode each task has its own thread; nothing to end.)
            self._delegation_threads.pop(f"{rid}:", None)

        # 5. Channel gating (non-DM only). DMs bypass it — a DM is inherently
        #    addressed to the agent; the user allowlist still applies (gateway).
        if mentioned and kind != TASK:
            # "@bot, /new" -> "/new" when a command follows; otherwise drop the
            # first @bot wherever it is.
            exposed = strip_leading_mention(text, self._bot_username)
            text = exposed if exposed != text else self._strip_mention(text)
        if not is_dm:
            if self._allowed_channels and rid not in self._allowed_channels:
                return
            free = rid in self._free_response_channels and not restricted_bot
            if self._require_mention and not free and not mentioned:
                addressed = self._thread_bypasses_mention(rid, tmid, chat_type) or (
                    gateway_control and self._approval_reply_bypasses_mention(rid, tmid, text)
                )
                if restricted_bot or not addressed:
                    return

        # 6. Typed commands: "@bot /cmd" in a DM and the "!cmd" alias both reach
        #    the gateway as "/cmd" (commands.py). Never for a delegated task.
        if gateway_control:
            if is_dm:
                text = strip_leading_mention(text, self._bot_username)
            text = normalize_bang_command(text)
        is_command = gateway_control and text.startswith("/")

        # 7. Thread routing.
        #
        # A top-level message carries no ``tmid``, but under reply_mode=thread the
        # reply we are about to send *creates* a thread rooted at this very
        # message (see _thread_root_for_send). Keying the session on the room
        # alone would then split the conversation in half: the user's first
        # in-thread follow-up DOES carry a ``tmid``, so it hashes to a different,
        # empty session and the agent loses the answer it just gave. Seed the
        # thread root now so the session key matches where the conversation will
        # actually live. Mirrors Slack's ``thread_ts = ts`` fallback.
        #
        # Deliberately NOT gated on chat type: _thread_root_for_send threads DMs
        # too, so DMs need identical seeding. The escape hatch is reply_mode=flat,
        # which posts to the room and correctly keeps the room-level session.
        thread_id = self._effective_thread_root(tmid, _id)

        # 8. Source + gateway authorization BEFORE any credentialed side effect.
        chat_name = None if is_dm else (meta.get("roomName") or await self._lazy_room_name(rid, is_dm))
        source = self.build_source(
            chat_id=rid,
            chat_name=chat_name,
            chat_type=chat_type,
            user_id=u.get("_id"),
            user_name=u.get("username"),
            thread_id=thread_id,
            chat_topic=None,
            message_id=_id,
            is_bot=is_bot,
        )
        if self._preflight_authorized(source) is False:
            # The runner rejects (or offers pairing to) this sender itself; send
            # it the bare text only — no downloads, no thread history.
            await self.handle_message(
                self._message_event(
                    text=text,
                    message_type=MessageType.COMMAND if is_command else MessageType.TEXT,
                    source=source,
                    raw_message=msg,
                    message_id=_id,
                    allow_gateway_control=gateway_control,
                )
            )
            return

        # Progress reactions are for messages the gateway will actually handle —
        # not a reaction turned into a command: its id is the approval prompt's.
        if not msg.get(_FROM_REACTION):
            _remember_bounded(self._reactable, _id, _THREAD_MEMORY_MAX)
        if kind == TASK and delegation_id:
            # Keyed by the task's own thread, so concurrent tasks in one DM keep
            # their results apart.
            _remember_bounded(
                self._delegation_threads, f"{rid}:{thread_id or ''}", _DELEGATION_ROOMS_MAX, delegation_id
            )
        if mentioned and not is_dm and not self._strict_mention:
            # Remember the thread so follow-ups here need no re-mention. Uses the
            # EFFECTIVE root, so a top-level mention registers the thread the
            # reply is about to create.
            if thread_id:
                _remember_bounded(self._mentioned_threads, thread_id, _THREAD_MEMORY_MAX)

        # 9. Attachments.
        media_urls: List[str] = []
        media_types: List[str] = []
        media_names: List[str] = []
        try:
            media_urls, media_types = await collect_inbound_media(
                self._rest,
                msg,
                base_url=self._base_url,
                allow_private_redirects=self._allow_private_file_redirects,
                names=media_names,
            )
        except Exception:
            media_names.clear()  # labels must stay aligned with media_urls
            logger.debug("rocketchat: inbound media handling error", exc_info=True)
        message_type = MessageType.COMMAND if is_command else MessageType.TEXT
        if media_urls and not is_command:
            message_type = self._media_message_type(media_types[0])

        # 10. Thread context. Only for a REAL thread reply — a seeded root has
        # no prior conversation by definition. See the comment below and
        # _thread_context: joining brings the thread so far, every later turn
        # what was posted since. The root pointer is always set, since it
        # disambiguates *which* message is being answered.
        channel_context = None
        reply_to_text = None
        reply_to_id = None
        reply_to_is_own = False
        root_raw = ""
        context_msgs: List[Dict[str, Any]] = []
        if tmid:
            # Everything posted in the thread since the agent was last addressed
            # there (or the whole thread, the first time) — see _thread_context.
            # A command is handled by the gateway, not the agent: it gets no context.
            history, root_raw, reply_to_is_own, context_msgs = await self._thread_context(
                rid, tmid, trigger_id=_id, chat_type=chat_type, history=not is_command
            )
            channel_context = history or None
            if root_raw:
                # Both fields are required together — gateway/run.py gates the
                # "[Replying to: …]" prefix on the pair.
                reply_to_text = root_raw
                reply_to_id = tmid
        elif thread_id:
            # Seeded root: THIS message opens the thread, so it is its own root.
            # Deliberately the RAW msg, not the mention-stripped ``text`` — a
            # later turn reads the root back from the server, which returns it
            # raw, and the two must produce the same topic string (below).
            root_raw = str(msg.get("msg") or "")

        if context_msgs:
            # Files from the messages being shown, in thread order — earlier
            # messages' first, then this message's own — and labelled, so the
            # agent knows which picture belongs to which message.
            extra_urls, extra_types, extra_names = await self._context_media(context_msgs)
            if extra_urls:
                media_urls = extra_urls + list(media_urls)
                media_types = extra_types + list(media_types)
                labels = extra_names + [f"{n} (this message)" for n in media_names]
                listing = "; ".join(f"{i}) {name}" for i, name in enumerate(labels, 1))
                channel_context = f"{channel_context}\n[Files attached to this turn, in order: {listing}]"

        # 11. Thread topic. RC threads have no name, but they are rooted on
        # a real message, so the root text IS a discoverable name — no config
        # needed. MUST be derived from the root ALONE and never from the latest
        # message: chat_topic lands in the CACHED system prompt, so a value that
        # changed per turn would bust the prompt cache on every message.
        chat_topic = self._thread_topic(root_raw) if thread_id else None
        if chat_topic:
            source = self.build_source(
                chat_id=rid,
                chat_name=chat_name,
                chat_type=chat_type,
                user_id=u.get("_id"),
                user_name=u.get("username"),
                thread_id=thread_id,
                chat_topic=chat_topic,
                message_id=_id,
                is_bot=is_bot,
            )

        extra = getattr(self.config, "extra", {}) or {}
        event = self._message_event(
            text=text,
            message_type=message_type,
            source=source,
            raw_message=msg,
            message_id=_id,
            media_urls=media_urls,
            media_types=media_types,
            channel_prompt=resolve_channel_prompt(extra, rid, None),
            # RC's equivalent of Telegram group_topics skill binding.
            # parent_id stays None: RC has no channel hierarchy, and a thread
            # shares its parent's ``rid``, so thread inheritance is automatic.
            auto_skill=resolve_channel_skills(extra, rid, None),
            channel_context=channel_context,
            reply_to_message_id=reply_to_id,
            reply_to_text=reply_to_text,
            reply_to_is_own_message=reply_to_is_own,
            allow_gateway_control=gateway_control,
        )
        if thread_id and not is_command:
            # The agent has the thread up to here once this turn completes.
            posted = parse_rc_timestamp(msg.get("ts")) or time.time()
            _remember_bounded(self._turn_marks, _id, _THREAD_MEMORY_MAX, (rid, thread_id, chat_type, posted))
        elif thread_id and (text.split(maxsplit=1) or [""])[0].lower() in _SESSION_RESETS:
            # /new: the next session starts empty — forget turns still in flight here.
            for mid in [k for k, v in self._turn_marks.items() if v[:2] == (rid, thread_id)]:
                self._turn_marks.pop(mid, None)
        await self.handle_message(event)

    async def _relay_delegation_result(self, entry: Delegation, body: str) -> None:
        """Post a peer agent's result into the conversation that delegated the task,
        and copy it into the delegation's thread in the log channel."""
        await self._log_delegation_result(entry, body)
        if not entry.origin_room:
            logger.info("rocketchat: delegation result from @%s stays in its DM (no origin)", entry.peer)
            return
        text = f"{_RELAY_PREFIX}{entry.peer} (delegated task):\n\n{body.strip() or '(empty reply)'}"
        result = await self.send(
            entry.origin_room,
            text,
            metadata={"thread_id": entry.origin_thread} if entry.origin_thread else None,
        )
        if not result.success:
            logger.warning("rocketchat: could not deliver a delegation result: %s", result.error)

    async def _log_delegation_result(self, entry: Delegation, body: str) -> None:
        """Reply in the delegation's log thread (whatever the reply mode). Never raises."""
        if not (entry.log_room and entry.log_thread) or self._rest is None:
            return
        me = f"@{self._bot_username}" if self._bot_username else "this agent"
        text = self.format_message(defuse_mentions(
            f"↩️ **@{entry.peer} → {me}** · result\n\n{body.strip() or '(empty reply)'}"
        ))
        try:
            for chunk in self.truncate_message(text, MAX_MESSAGE_LENGTH, len_fn=utf16_len):
                status, resp = await self._rest.post_raw("chat.sendMessage", {"message": {
                    "_id": _random_message_id(), "rid": entry.log_room,
                    "tmid": entry.log_thread, "msg": chunk,
                }})
                if not 200 <= status < 300:
                    logger.warning("rocketchat: could not copy a delegation result to the log (%s)",
                                   self._error_text(resp) or f"HTTP {status}")
                    return
        except Exception:  # pragma: no cover - the log must never break the relay
            logger.debug("rocketchat: delegation log failed", exc_info=True)

    @staticmethod
    def _message_event(**kwargs: Any) -> MessageEvent:
        """A ``MessageEvent`` with only the fields this Hermes build defines."""
        return MessageEvent(**{k: v for k, v in kwargs.items() if k in _MESSAGE_EVENT_FIELDS})

    def _preflight_authorized(self, source: Any) -> Optional[bool]:
        """The gateway's own authorization verdict, asked BEFORE any side effect.

        The runner re-checks on dispatch (allowlist, pairing, bot loop guard);
        asking first means an unauthorized sender triggers no attachment
        download and no thread-history fetch with the bot's credentials. None
        when no verdict is available (e.g. no runner attached).
        """
        runner = getattr(self, "gateway_runner", None)
        checker = getattr(runner, "_is_user_authorized_for_source", None) or getattr(
            runner, "_is_user_authorized", None
        )
        if not callable(checker):
            return None
        try:
            return bool(checker(source))
        except Exception as exc:
            # A failing check must not open the door to credentialed side effects.
            logger.warning("rocketchat: preflight authorization failed (%s)", type(exc).__name__)
            return False

    # ------------------------------------------------------------------ #
    # private conversations (ROCKETCHAT_DM_POLICY)
    # ------------------------------------------------------------------ #
    async def _dm_allowed(self, u: Dict[str, Any]) -> bool:
        """Whether this sender may talk to the agent in a DM.

        ``open``: everyone (the gateway's allowlist still decides). ``allowlist``:
        users named in this profile's ROCKETCHAT_DM_ALLOWED_USERS by username or
        id. ``admins`` (the default): those users plus Rocket.Chat server admins.
        Under both, other agents may DM too — the peers in ROCKETCHAT_BOT_PEERS
        and the bots of sibling profiles served by this process — since
        delegation runs over DMs.
        """
        if self._dm_policy == "open":
            return True
        uid = str(u.get("_id") or "")
        username = str(u.get("username") or "").casefold()
        for name in (uid.casefold(), username):
            if name and name in self._dm_allowed_users:
                return True
        if self._is_sibling_agent(uid):
            return True
        if is_bot_sender({"u": {"_id": uid, "username": u.get("username")}}, self._bot_peers):
            return True
        if self._dm_policy == "admins":
            return await self._is_server_admin(uid)
        return False

    async def _is_server_admin(self, uid: str) -> bool:
        """Whether ``uid`` holds Rocket.Chat's global ``admin`` role. Fails closed.

        Read with ``users.info`` (the bot needs ``view-full-other-user-info`` to
        see other users' roles; a server-admin bot has it). A definite answer is
        cached for five minutes, a failed lookup for one, so a stranger writing
        repeatedly does not cost a REST call per message.
        """
        if not uid or uid == self._bot_user_id:
            return False
        now = time.monotonic()
        hit = self._admin_cache.get(uid)
        if hit is not None and now < hit[0]:
            return hit[1]
        answer, ttl = False, _ADMIN_CACHE_FAIL_TTL
        try:
            rest = self._rest
            status, body = await rest.get_raw("users.info", {"userId": uid}) if rest else (0, {})
            roles = (body.get("user") or {}).get("roles") if status == 200 else None
            if isinstance(roles, list):
                answer, ttl = "admin" in roles, _ADMIN_CACHE_TTL
            elif not self._warned_admin_roles:
                self._warned_admin_roles = True
                logger.warning(
                    "rocketchat: cannot read users' roles, so no admin can DM the agent "
                    "(ROCKETCHAT_DM_POLICY=admins). Give the bot view-full-other-user-info, "
                    "or list the admins in ROCKETCHAT_DM_ALLOWED_USERS."
                )
        except Exception as exc:  # never let a lookup break inbound handling
            logger.debug("rocketchat: admin lookup failed (%s)", type(exc).__name__)
        _remember_bounded(self._admin_cache, uid, _THREAD_MEMORY_MAX, (now + ttl, answer))
        return answer

    def _is_sibling_agent(self, uid: str) -> bool:
        """Whether ``uid`` is the bot of another profile this process serves.

        Matched by user id on the same server, both from each adapter's own
        credentials (refreshed from /me) — never from anything a sender controls.
        """
        if not uid or uid == self._bot_user_id:
            return False
        for other in list(_LIVE_ADAPTERS):
            if other is not self and other._bot_user_id == uid and other._base_url == self._base_url:
                return True
        return False

    def _dm_decline_text(self) -> str:
        if self._dm_decline_message:
            return self._dm_decline_message
        handle = f"@{self._bot_username}" if self._bot_username else "me"
        return (
            "Hi! I don't take private messages — I work in channels, where the whole "
            "team can see the answers and build on them. Mention me there "
            f"({handle}) with what you need and I'll jump in."
        )

    async def _decline_dm(self, u: Dict[str, Any], rid: str, tmid: Optional[str]) -> None:
        """Tell a person, once per cooldown, that DMs are closed. Never raises."""
        uid = str(u.get("_id") or "")
        if not uid or uid == self._bot_user_id:
            return
        now = time.monotonic()
        last = self._dm_declined.get(uid)
        if last is not None and now - last < _DM_DECLINE_COOLDOWN:
            return
        _remember_bounded(self._dm_declined, uid, _THREAD_MEMORY_MAX, now)
        try:
            result = await self.send(rid, self._dm_decline_text(), reply_to=tmid)
            if not result.success:
                logger.warning("rocketchat: could not send the DM decline: %s", result.error)
        except Exception:  # pragma: no cover - a decline must never break the recv path
            logger.debug("rocketchat: DM decline failed", exc_info=True)

    async def _lazy_room_name(self, rid: str, is_dm: bool) -> Optional[str]:
        """Best-effort room display name; cheap, non-fatal."""
        if is_dm:
            return None
        try:
            assert self._rest is not None
            room = await self._rest.room_info(rid)
            if room:
                return room.get("name") or room.get("fname")
        except Exception:  # pragma: no cover - defensive
            pass
        return None

    @staticmethod
    def _media_message_type(content_type: str) -> MessageType:
        ct = (content_type or "").lower()
        if ct.startswith("image/"):
            return MessageType.PHOTO
        if ct.startswith("video/"):
            return MessageType.VIDEO
        if ct.startswith("audio/"):
            # VOICE for voice notes, AUDIO for music — RC cannot distinguish, so
            # default to VOICE (most inbound audio in a chat bot is a voice note).
            return MessageType.VOICE
        return MessageType.DOCUMENT

    def _effective_thread_root(
        self, tmid: Optional[str], message_id: Optional[str]
    ) -> Optional[str]:
        """The thread this message belongs to — including the thread the bot is
        *about* to create when replying to a top-level message.

        Single source of truth for both the session's ``thread_id`` and the
        bypass bookkeeping, so the two can never disagree about which
        thread a turn belongs to.
        """
        if tmid:
            return tmid
        if self._reply_mode == "thread":
            return message_id or None
        return None

    def _thread_bypasses_mention(
        self, rid: str, tmid: Optional[str], chat_type: str
    ) -> bool:
        """True when an UNMENTIONED channel message may still be answered
        because it lands in a thread the bot is already part of.

        SYNCHRONOUS ON PURPOSE — same hazard as ``_thread_root_for_send``:
        an un-awaited coroutine evaluates truthy, and here that would fail *open*,
        answering every unmentioned message in every channel. Never make this
        ``async``; keep the call site free of ``await``.

        Requires a real ``tmid``: a top-level unmentioned message is not part of
        any thread yet and must stay gated, even though a root will
        later be seeded for it.
        """
        if self._strict_mention or not tmid:
            return False
        if tmid in self._bot_thread_roots:
            return True          # the bot itself opened this thread
        if tmid in self._mentioned_threads:
            return True          # the bot was mentioned in it earlier
        # Live session for the thread — the robust condition, and the only one
        # that survives a gateway restart (the two sets above are in-process).
        return self._has_active_session_for_thread(rid, tmid, chat_type)

    def _thread_session_key(self, rid: str, thread_id: str, chat_type: str) -> Optional[str]:
        """The gateway's session key for this thread, or None without a session store.

        Built with ``build_session_key`` rather than by hand so it honours
        ``group_sessions_per_user`` / ``thread_sessions_per_user``; a hand-rolled
        key would silently stop matching if those defaults change. ``chat_type``
        is passed through because RC rooms resolve to ``channel`` *or* ``group``
        and the key differs.
        """
        store = getattr(self, "_session_store", None)
        if not store:
            return None
        from gateway.session import SessionSource, build_session_key

        cfg = getattr(store, "config", None)
        source = SessionSource(platform=self.platform, chat_id=rid, chat_type=chat_type, thread_id=thread_id)
        kwargs: Dict[str, Any] = {}
        profile = self._key_profile(source, store)
        if profile:  # only when set: cores without profiles have no such argument
            kwargs["profile"] = profile
        return build_session_key(
            source,
            group_sessions_per_user=getattr(cfg, "group_sessions_per_user", True) if cfg else True,
            thread_sessions_per_user=getattr(cfg, "thread_sessions_per_user", False) if cfg else False,
            **kwargs,
        )

    def _key_profile(self, source: Any, store: Any) -> Optional[str]:
        """The profile this bot's session keys live under (``agent:<profile>:…``), or None
        for the default ``agent:main:`` namespace.

        In a multiplexed gateway every secondary profile (e.g. "agent-5") keys its sessions
        under its own name; a key built without it never finds the session, so the
        thread mark is neither read nor saved and every turn re-sends the whole thread.
        Same order as the core's own resolver: the adapter's (Hermes v0.22+), then the
        owning profile, then the session store's.
        """
        resolve = getattr(self, "_session_key_profile", None)
        candidates: List[Any] = []
        try:
            if callable(resolve):
                candidates.append(resolve(source))
            else:
                candidates.append(getattr(self, "_owner_profile", None))
                store_resolve = getattr(store, "_resolve_profile_for_key", None)
                if callable(store_resolve):
                    candidates.append(store_resolve(source))
        except Exception:
            logger.warning("rocketchat: could not resolve the session profile", exc_info=True)
        for name in candidates:
            if isinstance(name, str) and name.strip() and name.strip() != "default":
                return name.strip()
        return None

    def _has_active_session_for_thread(self, rid: str, tmid: str, chat_type: str) -> bool:
        """Whether the gateway already holds a session for this thread."""
        try:
            key = self._thread_session_key(rid, tmid, chat_type)
            if not key:
                return False
            store = self._session_store
            store._ensure_loaded()
            return key in store._entries
        except Exception:
            # Fail CLOSED: an unreadable store must not open the mention gate.
            logger.debug("rocketchat: session lookup failed for thread gate", exc_info=True)
            return False

    def _thread_mark(
        self, rid: str, thread_id: str, chat_type: str, thread: List[Dict[str, Any]]
    ) -> Optional[float]:
        """Server time of the last thread message the agent's current session has,
        or None when it has none (new to the thread, or a /new emptied it).

        The saved mark, or a turn in flight here, whichever is newer. A session
        from before marks existed is migrated once, from its own transcript:
        Hermes records the platform id of every turn it stores.
        """
        marks = [v[3] for v in self._turn_marks.values() if v[:2] == (rid, thread_id)]
        try:
            key = self._thread_session_key(rid, thread_id, chat_type)
            store = self._session_store
            if key:
                store._ensure_loaded()
            entry = store._entries.get(key) if key else None
            if entry is not None:
                saved = store.get_session_metadata(key, _THREAD_MARK_KEY)
                if saved is None:
                    saved = self._mark_from_transcript(store, entry.session_id, thread)
                    if saved is not None:
                        store.set_session_metadata(key, _THREAD_MARK_KEY, saved)
                if isinstance(saved, (int, float)):
                    marks.append(float(saved))
        except Exception:
            logger.warning("rocketchat: thread mark unavailable; the thread is shown in full", exc_info=True)
        return max(marks) if marks else None

    def _mark_from_transcript(
        self, store: Any, session_id: str, thread: List[Dict[str, Any]]
    ) -> Optional[float]:
        """The newest thread message the session's transcript holds (migration)."""
        for m in reversed(thread):
            if m.get("_id") and store.has_platform_message_id(session_id, m["_id"]):
                return parse_rc_timestamp(m.get("ts"))
        return None

    def _save_thread_mark(self, rid: str, thread_id: str, chat_type: str, posted: float) -> None:
        """Advance the thread mark once a turn completed (the session exists by now)."""
        try:
            key = self._thread_session_key(rid, thread_id, chat_type)
            store = self._session_store
            if not key:
                return
            saved = store.get_session_metadata(key, _THREAD_MARK_KEY)
            if not isinstance(saved, (int, float)) or posted > saved:
                if store.set_session_metadata(key, _THREAD_MARK_KEY, posted) is False:
                    # The turn completed, so its session exists: no entry means the
                    # key is wrong, and every later turn would re-send the whole thread.
                    logger.warning("rocketchat: no session %s to keep the thread mark on", key)
        except Exception:
            logger.warning("rocketchat: could not save the thread mark", exc_info=True)

    # ------------------------------------------------------------------ #
    # thread context backfill
    # ------------------------------------------------------------------ #
    def _cached_thread_ctx(self, rid: str, tmid: str) -> Optional[Tuple[float, str, bool, Any]]:
        entry = self._thread_ctx_cache.get(f"{rid}:{tmid}")
        if not entry:
            return None
        if (time.monotonic() - entry[0]) >= _THREAD_CONTEXT_TTL:
            self._thread_ctx_cache.pop(f"{rid}:{tmid}", None)
            return None
        return entry

    def _store_thread_ctx(
        self, rid: str, tmid: str, root_text: str, root_is_own: bool, root_msg: Any,
    ) -> None:
        key = f"{rid}:{tmid}"
        self._thread_ctx_cache.pop(key, None)
        self._thread_ctx_cache[key] = (time.monotonic(), root_text, root_is_own, root_msg)
        while len(self._thread_ctx_cache) > _THREAD_CONTEXT_CACHE_MAX:
            self._thread_ctx_cache.popitem(last=False)

    def _speaker_label(self, msg: Dict[str, Any]) -> str:
        u = msg.get("u") or {}
        name = str(u.get("username") or u.get("name") or "unknown")
        is_own = bool(self._bot_user_id and u.get("_id") == self._bot_user_id)
        return f"{name} [bot]" if is_own else name

    async def _fetch_thread_root(self, tmid: str) -> Tuple[str, bool, Dict[str, Any]]:
        """(root text, root_is_own, root message). Empty on any failure — never fatal."""
        if self._rest is None:
            return "", False, {}
        try:
            root = await self._rest.get_message(tmid)
        except Exception:
            logger.debug("rocketchat: thread root fetch failed", exc_info=True)
            return "", False, {}
        if not root:
            return "", False, {}
        u = root.get("u") or {}
        is_own = bool(self._bot_user_id and u.get("_id") == self._bot_user_id)
        return str(root.get("msg") or "").strip(), is_own, root

    async def _thread_context(
        self, rid: str, tmid: str, trigger_id: Optional[str], chat_type: str, history: bool = True
    ) -> Tuple[str, str, bool, List[Dict[str, Any]]]:
        """``(block, root_text, root_is_own, messages_shown)`` for a turn in thread ``tmid``.

        The agent is shown every message posted after the thread mark (the last
        message its current session has, see _thread_mark) and before the
        trigger, or the whole thread when it has none — new to the thread, or
        a /new emptied the session. Its own replies are in the session already,
        so nothing is shown twice, and with the session the agent has the whole
        thread on every turn — including messages it was not @mentioned in and
        anything posted while the gateway was down. Over the size cap the
        oldest messages give way; the root stays in the ``[Replying to: …]``
        pointer.

        ``root_text`` feeds the ``[Replying to: …]`` pointer on every turn (the
        root is TTL-cached). Senders the managed allowlist blocks are left out;
        senders the gateway would not authorise are marked ``[unverified
        sender]``. Never raises: a failed fetch degrades to "no context".
        """
        cached = self._cached_thread_ctx(rid, tmid)
        if cached:
            root_text, root_is_own, root_msg = cached[1], cached[2], cached[3] or {}
        else:
            root_text, root_is_own, root_msg = await self._fetch_thread_root(tmid)
            if root_msg:  # a failed fetch is retried next turn, not cached
                self._store_thread_ctx(rid, tmid, root_text, root_is_own, root_msg)

        if not history or self._rest is None or self._thread_context_limit <= 0:
            return "", root_text, root_is_own, []
        try:
            # Newest-first + reverse: the most recent N replies, chronological.
            # (sort={"ts":-1} verified on RC 8.5.1.)
            replies = await self._rest.get_thread_messages(
                tmid, count=self._thread_context_limit, newest_first=True
            )
        except Exception:
            logger.debug("rocketchat: thread history fetch failed", exc_info=True)
            replies = []
        replies = [m for m in reversed(replies) if isinstance(m, dict) and m.get("_id") != tmid]
        ids = [m.get("_id") for m in replies]
        if trigger_id in ids:
            # Stop at the trigger: anything posted after it belongs to later turns.
            replies = replies[: ids.index(trigger_id)]
        thread = ([root_msg] if root_msg else []) + replies

        speakers: Dict[Any, Optional[str]] = {}

        def speaker(m: Dict[str, Any]) -> Optional[str]:
            uid = (m.get("u") or {}).get("_id")
            if uid not in speakers:  # one verdict per sender per turn
                speakers[uid] = self._context_speaker(m, chat_type)
            return speakers[uid]

        def own(m: Dict[str, Any]) -> bool:
            return bool(self._bot_user_id and (m.get("u") or {}).get("_id") == self._bot_user_id)

        def relayed(m: Dict[str, Any]) -> bool:
            # A peer's delegation result, posted under the bot's name: the agent never saw it.
            return own(m) and str(m.get("msg") or "").startswith(_RELAY_PREFIX)

        since = self._thread_mark(rid, tmid, chat_type, thread)
        first_time = since is None
        entries: List[Tuple[str, Optional[Dict[str, Any]]]] = []  # (line, message whose files may be fetched)
        for m in thread:
            label = speaker(m)
            if label is None:
                continue  # sender blocked by the managed allowlist
            if not first_time:
                posted = parse_rc_timestamp(m.get("ts"))
                if m is root_msg or (posted is not None and posted <= since):
                    continue  # the session has it
                if own(m) and not relayed(m):
                    continue  # its own reply: already in the session
            if m is root_msg:
                label += ", thread opener"
            # One line per message: a message's own line breaks can neither
            # blur where it ends nor forge a "[someone] …" line of its own.
            body = " ".join(str(m.get("msg") or "").split())[:_THREAD_CONTEXT_PER_MSG_CHARS]
            files = [
                str(f.get("name"))
                for f in (m.get("files") or [])
                if isinstance(f, dict) and f.get("name") and not str(f.get("name")).startswith("thumb-")
            ]
            if files:
                body = f"{body} [files: {', '.join(files[:5])}]".strip()
            if body:
                trusted = not own(m) and not label.endswith(_UNVERIFIED)
                entries.append((f"[{label}] {body}", m if trusted else None))
        if not entries:
            return "", root_text, root_is_own, []

        header = "[Earlier messages in this thread]" if first_time else "[New in this thread since your last turn]"
        budget = _THREAD_CONTEXT_MAX_CHARS - len(header)
        kept: List[Tuple[str, Optional[Dict[str, Any]]]] = []
        for entry in reversed(entries):  # newest first: the latest messages matter most
            budget -= len(entry[0]) + 1
            if budget < 0:
                break
            kept.append(entry)
        kept.reverse()
        lines = [line for line, _ in kept]
        if len(kept) < len(entries):
            lines.insert(0, f"[… {len(entries) - len(kept)} earlier messages left out]")
        shown = [m for _, m in kept if m is not None]
        return header + "\n" + "\n".join(lines), root_text, root_is_own, shown

    def _context_speaker(self, msg: Dict[str, Any], chat_type: str) -> Optional[str]:
        """The label for a thread message in context, or None to leave it out."""
        u = msg.get("u") or {}
        if self._allowlist is not None and u.get("_id") != self._bot_user_id:
            if not self._allowlist.is_allowed(u.get("_id")):
                return None
        label = self._speaker_label(msg)
        if u.get("_id") and u.get("_id") != self._bot_user_id:
            source = self.build_source(
                chat_id=str(msg.get("rid") or ""), chat_type=chat_type,
                user_id=u.get("_id"), user_name=u.get("username"),
                is_bot=is_bot_sender(msg, self._bot_peers),
            )
            if self._preflight_authorized(source) is False:
                label += _UNVERIFIED
        return label

    async def _context_media(
        self, messages: List[Dict[str, Any]]
    ) -> Tuple[List[str], List[str], List[str]]:
        """Files from the thread messages being shown — the newest four, returned
        in thread order (oldest first) — with a label for each."""
        picked: List[Tuple[List[str], List[str], List[str]]] = []
        count = 0
        for m in reversed(messages):  # newest first, so the cap keeps the latest files
            if count >= _THREAD_CONTEXT_MEDIA_MAX:
                break
            if not (m.get("file") or m.get("files")):
                continue
            names: List[str] = []
            try:
                got_urls, got_types = await collect_inbound_media(
                    self._rest,
                    m,
                    base_url=self._base_url,
                    allow_private_redirects=self._allow_private_file_redirects,
                    names=names,
                )
            except Exception:
                logger.debug("rocketchat: thread context media failed", exc_info=True)
                continue
            sender = (m.get("u") or {}).get("username") or "someone"
            room = _THREAD_CONTEXT_MEDIA_MAX - count
            picked.append((
                got_urls[:room],
                got_types[:room],
                [f"{name} (from @{sender}, earlier in the thread)" for name in names[:room]],
            ))
            count += len(got_urls[:room])
        urls: List[str] = []
        types: List[str] = []
        labels: List[str] = []
        for got_urls, got_types, got_labels in reversed(picked):  # back to thread order
            urls += got_urls
            types += got_types
            labels += got_labels
        return urls, types, labels

    @staticmethod
    def _thread_topic(root_text: str) -> Optional[str]:
        """Normalise a thread root into a short, STABLE topic label.

        Stability is the whole point: ``chat_topic`` is rendered into the cached
        system prompt, so this must return the same string on every turn of a
        thread. Both call sites feed it the RAW root text for that reason — a
        mention-stripped variant on turn 1 and a server-fetched variant on turn 2
        would differ and bust the prompt cache. (A user *editing* the root does
        change it; that is one unavoidable re-cache, not a per-turn one.)
        """
        collapsed = " ".join(str(root_text or "").split())
        if not collapsed:
            return None
        if len(collapsed) > _THREAD_TOPIC_MAX_CHARS:
            return collapsed[:_THREAD_TOPIC_MAX_CHARS].rstrip() + "…"
        return collapsed

    def _is_mentioned(self, msg: Dict[str, Any], *, allow_broadcast: bool = True) -> bool:
        """True if the bot is addressed: @mentioned by id/username/regex, or —
        only when ``respond_to_all_here`` is enabled and ``allow_broadcast`` —
        by an @all/@here broadcast.

        The gate that uses this runs BEFORE the model, so "is this for me?" is a
        mechanical decision here, never a judgement the agent makes.
        """
        import re

        for mn in msg.get("mentions") or []:
            if not isinstance(mn, dict):
                continue
            if mn.get("_id") == self._bot_user_id:
                return True
            if self._bot_username and mn.get("username") == self._bot_username:
                return True
            if mn.get("_id") in {"all", "here"} and self._respond_to_all_here and allow_broadcast:
                return True
        if self._bot_username:
            pattern = r"(^|\W)@%s(\W|$)" % re.escape(self._bot_username)
            if re.search(pattern, msg.get("msg", "") or "", flags=re.IGNORECASE):
                return True
        return False

    def _strip_mention(self, text: str) -> str:
        """Remove a leading/inline @bot mention from the dispatched text."""
        import re

        if not self._bot_username:
            return text
        pattern = r"(^|\s)@%s\b" % re.escape(self._bot_username)
        return re.sub(pattern, r"\1", text, count=1, flags=re.IGNORECASE).strip() or text

    # ------------------------------------------------------------------ #
    # outbound: send
    # ------------------------------------------------------------------ #
    @property
    def message_len_fn(self):
        """Rocket.Chat counts ``Message_MaxAllowedSize`` in UTF-16 code units."""
        return utf16_len

    def _delegation_for_reply(
        self, chat_id: str, tmid: Optional[str], metadata: Optional[Dict[str, Any]]
    ) -> Optional[str]:
        """The delegation id a FINAL reply in this thread answers, if any.

        Only the reply the gateway marks ``notify`` (the turn's answer) becomes
        a terminal result; tool-progress bubbles and interim messages go out
        plain, and the delegating agent ignores them as ordinary bot chatter.
        """
        if not (metadata or {}).get("notify"):
            return None
        return self._delegation_threads.get(f"{chat_id}:{tmid or ''}")

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not content:
            return SendResult(success=True)
        if self._rest is None:
            return _send_result(
                success=False, error="not connected", error_kind="transient", retryable=True
            )

        formatted = self.format_message(content)
        tmid = self._thread_root_for_send(reply_to, metadata)
        delegation_id = self._delegation_for_reply(chat_id, tmid, metadata)
        limit = MAX_MESSAGE_LENGTH - (_ENVELOPE_RESERVE if delegation_id else 0)
        chunks = self.truncate_message(formatted, limit, len_fn=utf16_len)

        last_message_id: Optional[str] = None
        for chunk in chunks:
            message_obj: Dict[str, Any] = {
                "_id": _random_message_id(),  # idempotent per chunk (S8)
                "rid": chat_id,
                "msg": build_envelope(RESULT, delegation_id, chunk) if delegation_id else chunk,
            }
            if tmid:
                message_obj["tmid"] = tmid
            status, body = await self._rest.post_raw(
                "chat.sendMessage", {"message": message_obj}
            )
            if 200 <= status < 300:
                msg = body.get("message") or {}
                last_message_id = msg.get("_id", message_obj["_id"])
                continue
            # Duplicate-_id => already delivered (idempotent success).
            if self._is_duplicate_id_error(body):
                last_message_id = message_obj["_id"]
                continue
            kind, retryable = self._classify_send_failure(status, body)
            return _send_result(
                success=False,
                error=self._error_text(body) or f"HTTP {status}",
                error_kind=kind,
                retryable=retryable,
                message_id=last_message_id,
            )

        self._remember_own_thread(tmid)
        return SendResult(success=True, message_id=last_message_id)

    async def send_private_notice(
        self,
        chat_id: str,
        user_id: Optional[str],
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Route an operational notice to the HOME CHANNEL, not the conversation.

        The gateway calls this for setup / credit / usage-band notices whenever
        ``notice_delivery: private`` is set for the platform. Slack implements
        "private" as an ephemeral message; **Rocket.Chat has no ephemeral
        messages**, and a DM is the wrong shape here — an agent-wide notice
        (credits depleted, no home channel set) concerns the whole team, not one
        person. So "private" for RC means *out of the working conversation and
        into the operator's own channel*: ``ROCKETCHAT_HOME_CHANNEL``, the same
        place gateway startup/shutdown notices already land.

        Posts TOP-LEVEL in the home channel (or its configured thread), never
        threaded into the originating conversation — the whole point is to keep
        threads clean. Carries a one-line origin pointer so the notice stays
        actionable once it is out of context.

        Falls back to the base behaviour (a normal send to the conversation)
        when no home channel is configured, or when the notice already targets
        the home channel.
        """
        extra = getattr(self.config, "extra", {}) or {}
        home = extra.get("home_channel")
        if isinstance(home, dict):  # config.yaml may hold {chat_id, name}
            home = home.get("chat_id")
        home = str(home or get_str(None, None, "ROCKETCHAT_HOME_CHANNEL")).strip()
        if not home or home == chat_id:
            # Base has send_private_notice on current builds (it just forwards to
            # send()); guard anyway so an older build without it still delivers.
            base_impl = getattr(super(), "send_private_notice", None)
            if base_impl is not None:
                return await base_impl(
                    chat_id, user_id, content, reply_to=reply_to, metadata=metadata
                )
            return await self.send(
                chat_id, content, reply_to=reply_to, metadata=metadata
            )

        origin = await self._notice_origin_label(chat_id, metadata)
        body = f"{content}\n\n_(notice from {origin})_" if origin else content

        home_thread = get_str(None, None, "ROCKETCHAT_HOME_CHANNEL_THREAD_ID")
        # Deliberately drop the caller's reply_to/metadata: they point at the
        # originating thread, which is exactly where this must NOT go.
        return await self.send(
            home,
            body,
            reply_to=None,
            metadata={"thread_id": home_thread} if home_thread else None,
        )

    async def _notice_origin_label(
        self, chat_id: str, metadata: Optional[Dict[str, Any]]
    ) -> str:
        """Human-readable "where did this come from" for a redirected notice."""
        label = ""
        try:
            is_dm = chat_id in self._dm_rooms
            name = await self._lazy_room_name(chat_id, is_dm)
            label = f"#{name}" if name else f"room `{chat_id}`"
            thread = (metadata or {}).get("thread_id") or (metadata or {}).get("tmid")
            if thread:
                label += f", thread `{thread}`"
        except Exception:
            logger.debug("rocketchat: notice origin label failed", exc_info=True)
            return f"room `{chat_id}`"
        return label

    def _remember_own_thread(self, tmid: Optional[str]) -> None:
        """Record a thread the bot has posted into, for the mention bypass.

        Recorded on the SEND path, not on receive: the realtime layer drops the
        bot's own messages before the adapter ever sees them (self/loop guard),
        so this is the only place the fact is observable. Only called after a
        successful send — a failed send may not have created the thread at all.
        """
        if tmid:
            _remember_bounded(self._bot_thread_roots, tmid, _THREAD_MEMORY_MAX)

    def _thread_root_for_send(
        self, reply_to: Optional[str], metadata: Optional[Dict[str, Any]]
    ) -> Optional[str]:
        """Resolve a thread root (``tmid``) for an outbound send.

        SYNCHRONOUS: RC accepts any message ``_id`` as a ``tmid``, so
        there is no round-trip. A copy-paste of Mattermost's *async* root
        resolver would yield an un-awaited coroutine that evaluates truthy and
        threads every message — this MUST stay ``def``, called without await.
        """
        if self._reply_mode != "thread":
            return None
        metadata = metadata or {}
        return (
            reply_to
            or metadata.get("thread_id")
            or metadata.get("tmid")
            or metadata.get("message_id")
            or None
        )

    @staticmethod
    def _is_duplicate_id_error(body: Dict[str, Any]) -> bool:
        err = (str(body.get("error", "")) + " " + str(body.get("errorType", ""))).lower()
        return "already exists" in err or "duplicate" in err

    @staticmethod
    def _error_text(body: Dict[str, Any]) -> str:
        if not isinstance(body, dict):
            return ""
        return str(body.get("error") or body.get("message") or body.get("errorType") or "")[:300]

    def _classify_send_failure(
        self, status: int, body: Dict[str, Any]
    ) -> Tuple[str, bool]:
        """Map (status, body) -> (error_kind, retryable) (status table below).

        Adapter-private (the base has no status->kind mapper). error_kind is
        drawn from the shared SEND_ERROR_KINDS vocabulary.
        """
        err = (str(body.get("error", "")) + " " + str(body.get("errorType", ""))).lower()

        # 429: rate-limited (REST layer already backed off and still failing).
        if status == 429:
            return "rate_limited", True
        # 3xx: the REST layer never follows redirects (the token must not travel);
        # retrying cannot help — ROCKETCHAT_URL points at the wrong place.
        if 300 <= status < 400:
            return "unknown", False
        # 5xx / network drop (status==0 from REST transport failure) / timeout.
        if status >= 500 or status == 0:
            return "transient", True
        # 413 / message-size rejection.
        if status == 413 or "message-size" in err or "max-allowed-size" in err or "size-exceeded" in err:
            return "too_long", False
        # 401/403 / not-allowed / forbidden room.
        if status in (401, 403) or "not-allowed" in err or "forbidden" in err:
            return "forbidden", False
        # 404 / unknown room.
        if status == 404 or "not-found" in err or "unknown" in err:
            return "not_found", False
        # Markup-parse rejection, if RC ever returns one.
        if "bad_format" in err or "parse" in err:
            return "bad_format", False
        # Anything else: fail-open to a retry rather than dropping a reply.
        return "transient", True

    # ------------------------------------------------------------------ #
    # typing
    # ------------------------------------------------------------------ #
    async def send_typing(
        self, chat_id: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        if self._ddp is None:
            return
        await self._ddp.notify_activity(
            chat_id,
            self._typing_name or self._bot_username,
            ["user-typing"],
            self._thread_root_for_send(None, metadata),
        )

    async def stop_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        if self._ddp is None:
            return
        await self._ddp.notify_activity(
            chat_id,
            self._typing_name or self._bot_username,
            [],
            self._thread_root_for_send(None, metadata),
        )

    # ------------------------------------------------------------------ #
    # progress reactions on the triggering message
    # ------------------------------------------------------------------ #
    def _reactions_enabled(self) -> bool:
        return self._reactions

    async def on_processing_start(self, event: MessageEvent) -> None:
        """⏳ on the message the agent is working on."""
        self._queue_reactions(event, [(_REACTION_WORKING, True)])

    async def on_processing_complete(self, event: MessageEvent, outcome: Any) -> None:
        """Remove ⏳ — the reply is the signal; a failed turn gets ❌."""
        name = str(getattr(outcome, "name", outcome)).upper()
        mark = self._turn_marks.pop(getattr(event, "message_id", None) or "", None)
        if mark and not name.endswith(("FAILURE", "CANCELLED")):
            self._save_thread_mark(*mark)
        ops = [(_REACTION_WORKING, False)]
        if name.endswith("FAILURE"):
            ops.append((_REACTION_FAILED, True))
        self._queue_reactions(event, ops)

    def _queue_reactions(self, event: MessageEvent, ops: List[Tuple[str, bool]]) -> None:
        """Apply reaction changes in the background, in order per message.

        The hooks run on the turn's critical path, and ``chat.react`` is
        rate-limited per route: waiting on it could delay a reply by minutes.
        Reactions are best-effort UX, so they never block the turn. Only
        messages that passed the gateway preflight get them — a stranger's
        message is not acknowledged.
        """
        message_id = getattr(event, "message_id", None)
        if not (self._reactions and message_id and message_id in self._reactable):
            return
        import asyncio

        previous = self._reaction_chains.get(message_id)

        async def _run() -> None:
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            for emoji, should_react in ops:
                try:
                    await self._set_reaction(message_id, emoji, should_react)
                except Exception:  # best-effort UX
                    logger.debug("rocketchat: reaction %s failed", emoji, exc_info=True)

        task = asyncio.get_running_loop().create_task(_run())
        self._reaction_chains[message_id] = task
        self._track_task(task)

        def _forget(done: Any, key: str = message_id) -> None:
            if self._reaction_chains.get(key) is done:
                self._reaction_chains.pop(key, None)

        task.add_done_callback(_forget)

    async def _reactions_idle(self) -> None:
        """Wait for queued reaction changes (tests, orderly shutdown)."""
        import asyncio

        while self._reaction_chains:
            await asyncio.gather(*list(self._reaction_chains.values()), return_exceptions=True)

    async def _set_reaction(self, message_id: str, emoji: str, should_react: bool) -> bool:
        """Set or clear the bot's reaction. ``shouldReact`` is always explicit:
        the bare endpoint toggles, so a retried call would invert the state."""
        if self._rest is None or not message_id:
            return False
        status, _ = await self._rest.post_raw(
            "chat.react",
            {"messageId": message_id, "emoji": emoji, "shouldReact": should_react},
            quick=True,
        )
        return 200 <= status < 300

    # ------------------------------------------------------------------ #
    # image / file sends
    # ------------------------------------------------------------------ #
    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        from tools.url_safety import is_safe_url

        if not is_safe_url(image_url):
            logger.warning("rocketchat: blocked unsafe image URL (SSRF); falling back to text")
            return await self.send(
                chat_id, f"{caption or ''}\n{image_url}".strip(), reply_to, metadata=metadata
            )

        # Download via the redirect-guarded path. cache_image_from_url applies
        # the SSRF redirect guard AND the inbound size cap internally.
        try:
            from gateway.platforms.base import cache_image_from_url

            path = await cache_image_from_url(image_url)
        except ValueError:
            logger.warning("rocketchat: image URL rejected by SSRF/size guard; text fallback")
            return await self.send(
                chat_id, f"{caption or ''}\n{image_url}".strip(), reply_to, metadata=metadata
            )
        except Exception as exc:
            logger.warning("rocketchat: image download failed (%s); text fallback", exc)
            return await self.send(
                chat_id, f"{caption or ''}\n{image_url}".strip(), reply_to, metadata=metadata
            )

        return await self._send_local_file(chat_id, path, caption, reply_to, metadata)

    # Core calls these with the BasePlatformAdapter parameter names as KEYWORDS
    # (``send_image_file(image_path=...)``, ``send_voice(audio_path=...)``,
    # ``send_video(video_path=...)``) from the MEDIA:-tag dispatcher, and
    # positionally from the send_message tool — so the names must match the base
    # exactly. A mismatched name raises TypeError that the dispatcher swallows,
    # silently dropping the attachment. ``file_path`` stays accepted as a legacy
    # keyword alias.
    async def send_image_file(
        self,
        chat_id: str,
        image_path: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(
            chat_id, image_path or kwargs.get("file_path"), caption, reply_to, metadata
        )

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(
            chat_id, file_path, caption, reply_to, metadata, file_name=file_name
        )

    async def send_voice(
        self,
        chat_id: str,
        audio_path: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(
            chat_id, audio_path or kwargs.get("file_path"), caption, reply_to, metadata
        )

    async def send_video(
        self,
        chat_id: str,
        video_path: Optional[str] = None,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> SendResult:
        return await self._send_local_file(
            chat_id, video_path or kwargs.get("file_path"), caption, reply_to, metadata
        )

    async def _send_local_file(
        self,
        chat_id: str,
        path: Optional[str],
        caption: Optional[str],
        reply_to: Optional[str],
        metadata: Optional[Dict[str, Any]],
        file_name: Optional[str] = None,
    ) -> SendResult:
        # Missing file -> explicit, non-retryable failure (no path leak). A
        # success here would tell the agent its attachment was delivered.
        if not path or not Path(path).is_file():
            return _send_result(
                success=False, error="file not found", error_kind="not_found", retryable=False
            )
        if self._rest is None:
            return _send_result(
                success=False, error="not connected", error_kind="transient", retryable=True
            )

        fname = file_name or Path(path).name
        content_type, _ = mimetypes.guess_type(fname)
        content_type = content_type or "application/octet-stream"
        tmid = self._thread_root_for_send(reply_to, metadata)

        # The caption becomes the file message's ``msg``, which RC caps at
        # Message_MaxAllowedSize like any message. Too long -> post it as a
        # normal (chunked) message first and upload the file bare.
        formatted_caption = self.format_message(caption) if caption else None
        if formatted_caption and utf16_len(formatted_caption) > MAX_MESSAGE_LENGTH:
            text_result = await self.send(chat_id, caption, reply_to, metadata=metadata)
            if not text_result.success:
                return text_result
            formatted_caption = None

        try:
            import asyncio

            data = await asyncio.to_thread(Path(path).read_bytes)
        except OSError as exc:
            logger.warning("rocketchat: cannot read file for upload: %s", exc)
            return _send_result(
                success=False, error="file read error", error_kind="transient", retryable=True
            )

        status, body = await self._rest.upload(
            chat_id, data, fname, content_type, caption=formatted_caption, tmid=tmid
        )
        if 200 <= status < 300:
            msg = body.get("message") or {}
            self._remember_own_thread(tmid)
            return SendResult(success=True, message_id=msg.get("_id"))
        kind, retryable = self._classify_send_failure(status, body)
        return _send_result(
            success=False,
            error=self._error_text(body) or f"upload HTTP {status}",
            error_kind=kind,
            retryable=retryable,
        )

    # ------------------------------------------------------------------ #
    # edit / delete / react
    # ------------------------------------------------------------------ #
    async def edit_message(
        self, chat_id: str, message_id: str, content: str, *, finalize: bool = False
    ) -> SendResult:
        if self._rest is None:
            return _send_result(
                success=False, error="not connected", error_kind="transient", retryable=True
            )
        status, body = await self._rest.post_raw(
            "chat.update",
            {"roomId": chat_id, "msgId": message_id, "text": self.format_message(content)},
        )
        if 200 <= status < 300:
            return SendResult(success=True, message_id=message_id)
        kind, retryable = self._classify_send_failure(status, body)
        return _send_result(
            success=False,
            error=self._error_text(body) or f"HTTP {status}",
            error_kind=kind,
            retryable=retryable,
            message_id=message_id,
        )

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Delete a message (base depends on this for fresh-final cleanup).

        ``asUser:true`` deletes as the bot identity, so a non-admin bot can
        delete its own messages (S10 least-privilege). Never raises.
        """
        if self._rest is None:
            return False
        status, body = await self._rest.post_raw(
            "chat.delete", {"roomId": chat_id, "msgId": message_id, "asUser": True}
        )
        if 200 <= status < 300:
            return True
        logger.debug("rocketchat: delete_message failed (status %s)", status)
        return False

    async def react(self, chat_id: str, message_id: str, emoji: str) -> bool:
        """Add a reaction (optional UX). Never raises."""
        name = emoji.strip().strip(":")
        return await self._set_reaction(message_id, f":{name}:", True)

    # ------------------------------------------------------------------ #
    # chat info
    # ------------------------------------------------------------------ #
    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        if self._rest is None:
            return {"name": chat_id, "type": "channel"}
        room = await self._rest.room_info(chat_id)
        if not room:
            return {"name": chat_id, "type": "channel"}
        ch_type = _ROOM_TYPE_MAP.get(room.get("t", "c"), "channel")
        name = room.get("name") or room.get("fname") or chat_id
        return {"name": name, "type": ch_type, "chat_id": chat_id}

    # ------------------------------------------------------------------ #
    # formatting
    # ------------------------------------------------------------------ #
    def format_message(self, content: str) -> str:
        return _format_message(content)

    # ------------------------------------------------------------------ #
    # exec approvals
    # ------------------------------------------------------------------ #
    # Clarify prompts keep the base's numbered text. Exec approvals are posted by
    # the plugin so it knows which message is waiting: while it waits, "!approve"
    # and "!deny" in its thread need no @mention, and ✅ / ❌ on the prompt stand
    # for them. Both reach the gateway as the typed command from that user, so
    # they are authorised, resolved and confirmed exactly like a typed reply.
    async def send_exec_approval(
        self,
        chat_id: str,
        command: str,
        session_key: str,
        description: str = "dangerous command",
        metadata: Optional[Dict[str, Any]] = None,
        allow_permanent: bool = True,
        allow_session: bool = True,
        smart_denied: bool = False,
    ) -> SendResult:
        if hasattr(BasePlatformAdapter, "_send_exec_approval_prompt"):
            # Hermes builds the shared prompt text and calls the hook below.
            return await super().send_exec_approval(
                chat_id=chat_id,
                command=command,
                session_key=session_key,
                description=description,
                metadata=metadata,
                allow_permanent=allow_permanent,
                allow_session=allow_session,
                smart_denied=smart_denied,
            )
        # Older Hermes (< 0.21) has no shared text: the gateway's own wording.
        choices = ["once"]
        if not smart_denied and allow_session:
            choices.append("session")
            if allow_permanent:
                choices.append("always")
        heading = (
            "⚠️ **Smart DENY — owner override for one operation:**"
            if smart_denied
            else "⚠️ **Dangerous command requires approval:**"
        )
        preview = command[:200] + "..." if len(command) > 200 else command
        text = f"{heading}\n```\n{preview}\n```\nReason: {description}"
        return await self._post_approval_prompt(chat_id, session_key, text, choices, metadata)

    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        """Hermes >= 0.21 hook: render the shared prompt (text + choice set)."""
        return await self._post_approval_prompt(
            prompt.chat_id, prompt.session_key, prompt.text, list(prompt.choices), prompt.metadata
        )

    async def _post_approval_prompt(
        self,
        chat_id: str,
        session_key: str,
        text: str,
        choices: List[str],
        metadata: Optional[Dict[str, Any]],
    ) -> SendResult:
        options = ["`!approve` to run it once"]
        if "session" in choices:
            options.append("`!approve session` to allow it for this session")
        if "always" in choices:
            options.append("`!approve always` to always allow it")
        hint = (
            f"Reply {', '.join(options)}, or `!deny` to cancel — no @mention needed. "
            "Or react ✅ to run it once, ❌ to cancel."
        )
        result = await self.send(chat_id, f"{text}\n\n{hint}", metadata=metadata)
        if not (result.success and result.message_id):
            return result
        prompt_id = result.message_id
        # One prompt per session: an older one is answered or abandoned.
        for old in [k for k, p in self._approval_prompts.items() if p.session_key == session_key]:
            self._approval_prompts.pop(old, None)
        _remember_bounded(
            self._approval_prompts,
            prompt_id,
            _APPROVAL_PROMPTS_MAX,
            _ApprovalPrompt(chat_id, self._thread_root_for_send(None, metadata), session_key),
        )
        import asyncio

        self._track_task(asyncio.get_running_loop().create_task(self._seed_approval_reactions(prompt_id)))
        return result

    async def _seed_approval_reactions(self, prompt_id: str) -> None:
        """The bot reacts ✅ and ❌ first, so answering is one click."""
        for emoji in _APPROVAL_SEED_REACTIONS:
            try:
                await self._set_reaction(prompt_id, emoji, True)
            except Exception:
                logger.debug("rocketchat: approval reaction %s failed", emoji, exc_info=True)

    def _approval_waiting(self, prompt_id: str) -> bool:
        """Whether the prompt's approval is still waiting; forgets it once it is not.

        Asks Hermes, the only one who knows: an approval also ends by a typed
        reply, a timeout, /stop or /new.
        """
        prompt = self._approval_prompts.get(prompt_id)
        if prompt is None:
            return False
        try:
            from tools.approval import has_blocking_approval

            waiting = bool(has_blocking_approval(prompt.session_key))
        except Exception:
            logger.debug("rocketchat: approval lookup failed", exc_info=True)
            waiting = False
        if not waiting:
            self._approval_prompts.pop(prompt_id, None)
        return waiting

    def _approval_reply_bypasses_mention(self, rid: str, tmid: Optional[str], text: str) -> bool:
        """True for an unmentioned ``!approve`` / ``!deny`` where an approval waits.

        "Where" is the prompt's own thread (its room, in flat reply mode), so the
        answer goes to the bot that asked and to no other bot in the room.
        SYNCHRONOUS for the same reason as ``_thread_bypasses_mention``.
        """
        if not _APPROVAL_REPLY_RE.match(text.lstrip()):
            return False
        candidates = [
            k for k, p in self._approval_prompts.items() if p.rid == rid and p.thread_root == (tmid or None)
        ]
        return any([self._approval_waiting(k) for k in candidates])

    async def _on_approval_prompt_update(self, msg: Dict[str, Any]) -> None:
        """A watched prompt changed: a new ✅ / ❌ from someone answers it.

        The reaction becomes the typed command from that user and goes through
        the normal inbound path (allowlist, bot policy, gateway authorization).
        """
        try:
            prompt_id = str(msg.get("_id") or "")
            prompt = self._approval_prompts.get(prompt_id)
            reactions = msg.get("reactions")
            if prompt is None or not isinstance(reactions, dict):
                return
            answers: List[Tuple[str, str]] = []
            for shortcode, entry in reactions.items():
                command = _APPROVAL_REACTIONS.get(shortcode)
                if command is None or not isinstance(entry, dict):
                    continue
                for username in entry.get("usernames") or []:
                    if not username or username == self._bot_username:
                        continue
                    if (shortcode, username) in prompt.seen:
                        continue
                    prompt.seen.add((shortcode, username))
                    answers.append((command, username))
            if not answers or not self._approval_waiting(prompt_id):
                return
            command, username = answers[0]  # one decision per update; later ones find it answered
            user_id = await self._user_id_for(username)
            if not user_id:
                logger.info("rocketchat: ignored an approval reaction from unknown user @%s", username)
                return
            logger.info("rocketchat: approval reaction from @%s -> %s", username, command)
            synthetic: Dict[str, Any] = {
                "_id": prompt_id,  # replies anchor on the prompt, i.e. land in its thread
                "rid": prompt.rid,
                "msg": command,
                "u": {"_id": user_id, "username": username},
                _FROM_REACTION: True,
            }
            if prompt.thread_root:
                synthetic["tmid"] = prompt.thread_root
            await self._handle_inbound(synthetic, {})
        except Exception:
            logger.warning("rocketchat: error handling an approval reaction", exc_info=True)

    async def _user_id_for(self, username: str) -> Optional[str]:
        """The user id behind ``username`` now (a reaction names only the username).

        Looked up every time rather than cached: usernames can be changed and
        re-taken, and the id is what the allowlist and the gateway check.
        """
        if self._rest is None:
            return None
        try:
            body = await self._rest.get("users.info", {"username": username})
        except Exception:
            logger.debug("rocketchat: users.info failed for @%s", username, exc_info=True)
            return None
        user = body.get("user") if isinstance(body, dict) else None
        return user.get("_id") if isinstance(user, dict) else None
