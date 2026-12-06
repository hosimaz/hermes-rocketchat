"""Shared fixtures for the Rocket.Chat plugin test suite.

These tests run with **NO live network**. Two layers of fakes make that work:

  * ``aiohttp.ClientSession`` is replaced (per-test, via ``mock_rest_session``)
    with a fake that returns canned JSON keyed on the request path. The DDP layer
    is driven by a fake websocket that yields *scripted* DDP frames — no real
    socket is ever opened.

  * The plugin imports a handful of Hermes core modules (``gateway.config``,
    ``gateway.platforms.base``, ``hermes_cli.config``, ``tools.url_safety``, …)
    that are **not installed in CI** — only this plugin is checked out there.
    So this conftest installs lightweight ``sys.modules`` stubs for exactly
    those modules, faithfully mirroring the real Hermes signatures
    (``Platform`` + registry-backed ``_missing_``,
    ``PlatformConfig``, ``SessionSource`` with ``to_dict``/``from_dict``,
    ``BasePlatformAdapter`` with the lock / fatal-error / build_source / typing
    helpers the adapter actually calls). If the real Hermes packages ARE
    importable (e.g. running inside the full tree), the stubs are skipped so the
    tests exercise the genuine core.

CRITICAL: the ``_register_rocketchat`` autouse fixture seeds the platform
registry (via ``register(mock_ctx)``) BEFORE any test constructs the adapter, so
``Platform("rocketchat")`` resolves instead of returning ``None``.

CRITICAL: env helpers are patched on ``hermes_cli.config`` — the same
module ``is_connected`` / ``interactive_setup`` import from — never a sibling.

This file deliberately lives WITHOUT a ``tests/__init__.py`` so the test tree can
never shadow the plugin package's re-exported ``register``.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
import types
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import pytest

# --------------------------------------------------------------------------- #
# Make THIS plugin importable as ``plugins.rocketchat`` — anchored to THIS repo's
# directory, regardless of what other ``plugins`` package may sit on sys.path
# (e.g. when the full Hermes tree is also importable). We bind the package name
# to the on-disk location explicitly via importlib so the relative imports inside
# the plugin (``from .adapter import …``) resolve against THESE files.
# --------------------------------------------------------------------------- #
import importlib.util as _ilu  # noqa: E402

_PLUGIN_DIR = Path(__file__).resolve().parent.parent          # the repository root


def _bind_local_package() -> None:
    """Bind ``plugins.rocketchat`` to THIS checkout, whatever its directory name.

    Idempotent. If ``plugins.rocketchat`` already points at our adapter.py we do
    nothing; otherwise we (re)bind it to this directory so the plugin's
    intra-package relative imports load our files, not a shadowing ``plugins``
    package from another tree on sys.path (the Hermes checkout has one).
    """
    want = str((_PLUGIN_DIR / "adapter.py").resolve())
    existing = sys.modules.get("plugins.rocketchat")
    if existing is not None:
        sub = getattr(existing, "adapter", None)
        if sub is not None and getattr(sub, "__file__", None) == want:
            return

    # A parent ``plugins`` package must exist; an empty namespace is enough
    # because ``plugins.rocketchat`` is bound explicitly below.
    if "plugins" not in sys.modules:
        pkg = types.ModuleType("plugins")
        pkg.__path__ = []
        sys.modules["plugins"] = pkg

    # Bind ``plugins.rocketchat`` from our __init__.py via importlib spec.
    init_path = _PLUGIN_DIR / "__init__.py"
    spec = _ilu.spec_from_file_location(
        "plugins.rocketchat", str(init_path), submodule_search_locations=[str(_PLUGIN_DIR)]
    )
    module = _ilu.module_from_spec(spec)
    sys.modules["plugins.rocketchat"] = module
    spec.loader.exec_module(module)


# =========================================================================== #
# sys.modules STUBS for the Hermes core (installed only if the real ones are
# unimportable). Faithful to the real Hermes signatures.
# =========================================================================== #
def _real_core_available() -> bool:
    # Test modules re-import this file as ``conftest`` after pytest loaded it
    # under its own name; the stubs installed by that first load must not be
    # mistaken for the real core.
    if getattr(sys.modules.get("gateway"), "__rc_test_stub__", False):
        return False
    try:  # the one import the adapter cannot live without
        importlib.import_module("gateway.config")
        importlib.import_module("gateway.platforms.base")
        importlib.import_module("hermes_cli.config")
        return True
    except Exception:
        return False


STUBBED_CORE = not _real_core_available()


# --- a tiny module-backed platform registry (mirrors gateway.platform_registry) #
class _StubRegistry:
    def __init__(self) -> None:
        self._entries: Dict[str, Any] = {}

    def register_entry(self, name: str, entry: Any) -> None:
        self._entries[name] = entry

    def is_registered(self, name: str) -> bool:
        return name in self._entries

    def get(self, name: str) -> Any:
        return self._entries.get(name)

    def clear(self) -> None:
        self._entries.clear()


def _install_core_stubs() -> None:
    """Install faithful lightweight stubs for the Hermes modules the plugin imports."""

    # ----------------------------- gateway.config -------------------------- #
    registry = _StubRegistry()

    class Platform(Enum):
        """Identity-stable pseudo-member factory (mirrors config.py:136/_missing_).

        Faithful to the real enum: an UNregistered name returns ``None`` from
        ``_missing_`` which makes ``Platform(name)`` raise ``ValueError`` (this is
        why the autouse ``register`` fixture must run first). A registered
        name yields a pseudo-member cached in ``_value2member_map_`` so that
        ``Platform("rocketchat") is Platform("rocketchat")`` holds.
        """

        LOCAL = "local"

        @classmethod
        def _missing_(cls, value):
            if not isinstance(value, str) or not value.strip():
                return None
            value = value.strip().lower()
            if value in cls._value2member_map_:
                return cls._value2member_map_[value]
            if registry.is_registered(value):
                pseudo = object.__new__(cls)
                pseudo._value_ = value
                pseudo._name_ = value.upper().replace("-", "_").replace(" ", "_")
                cls._value2member_map_[value] = pseudo
                cls._member_map_[pseudo._name_] = pseudo
                return pseudo
            return None

    @dataclass
    class HomeChannel:
        chat_id: str = ""
        name: str = ""

        def to_dict(self) -> Dict[str, Any]:
            return {"chat_id": self.chat_id, "name": self.name}

        @classmethod
        def from_dict(cls, d: Dict[str, Any]) -> "HomeChannel":
            return cls(chat_id=d.get("chat_id", ""), name=d.get("name", ""))

    @dataclass
    class PlatformConfig:
        enabled: bool = False
        token: Optional[str] = None
        api_key: Optional[str] = None
        home_channel: Optional[HomeChannel] = None
        reply_to_mode: str = "first"
        gateway_restart_notification: bool = True
        typing_indicator: bool = True
        extra: Dict[str, Any] = field(default_factory=dict)

    gateway_pkg = types.ModuleType("gateway")
    gateway_pkg.__path__ = []  # mark as package
    gateway_pkg.__rc_test_stub__ = True
    gateway_config = types.ModuleType("gateway.config")
    gateway_config.Platform = Platform
    gateway_config.PlatformConfig = PlatformConfig
    gateway_config.HomeChannel = HomeChannel
    gateway_config.platform_registry = registry

    # --------------------------- gateway.session --------------------------- #
    @dataclass
    class SessionSource:
        platform: Any
        chat_id: str
        chat_name: Optional[str] = None
        chat_type: str = "dm"
        user_id: Optional[str] = None
        user_name: Optional[str] = None
        thread_id: Optional[str] = None
        chat_topic: Optional[str] = None
        user_id_alt: Optional[str] = None
        chat_id_alt: Optional[str] = None
        is_bot: bool = False
        scope_id: Optional[str] = None
        guild_id: Optional[str] = None
        parent_chat_id: Optional[str] = None
        message_id: Optional[str] = None
        role_authorized: bool = False
        profile: Optional[str] = None

        def to_dict(self) -> Dict[str, Any]:
            d = {
                "platform": self.platform.value,
                "chat_id": self.chat_id,
                "chat_name": self.chat_name,
                "chat_type": self.chat_type,
                "user_id": self.user_id,
                "user_name": self.user_name,
                "thread_id": self.thread_id,
                "chat_topic": self.chat_topic,
            }
            if self.message_id:
                d["message_id"] = self.message_id
            if self.parent_chat_id:
                d["parent_chat_id"] = self.parent_chat_id
            if self.profile:
                d["profile"] = self.profile
            return d

        @classmethod
        def from_dict(cls, data: Dict[str, Any]) -> "SessionSource":
            return cls(
                platform=Platform(data["platform"]),
                chat_id=str(data["chat_id"]),
                chat_name=data.get("chat_name"),
                chat_type=data.get("chat_type", "dm"),
                user_id=data.get("user_id"),
                user_name=data.get("user_name"),
                thread_id=data.get("thread_id"),
                chat_topic=data.get("chat_topic"),
                parent_chat_id=data.get("parent_chat_id"),
                message_id=data.get("message_id"),
                profile=data.get("profile"),
            )

    def build_session_key(
        source,
        group_sessions_per_user: bool = True,
        thread_sessions_per_user: bool = False,
        profile: Optional[str] = None,
    ) -> str:
        """Stub of gateway.session.build_session_key.

        Mirrors the real builder for the shapes this plugin produces; verified
        against the live core on 2026-08-10 (RC keys in production read e.g.
        ``agent:main:rocketchat:dm:<rid>:<tmid>``). The load-bearing rule is that
        a present ``thread_id`` DROPS the user id, so a thread is one shared
        session — the plugin's thread gate depends on reproducing that exactly.
        """
        ns = "agent:main" if not profile or profile == "default" else f"agent:{profile}"
        platform = source.platform.value
        if source.chat_type == "dm":
            base = source.chat_id or source.user_id_alt or source.user_id
            if not base:
                return f"{ns}:{platform}:dm" if not source.thread_id else \
                    f"{ns}:{platform}:dm:{source.thread_id}"
            return (
                f"{ns}:{platform}:dm:{base}:{source.thread_id}"
                if source.thread_id else f"{ns}:{platform}:dm:{base}"
            )
        parts = [ns, platform, source.chat_type]
        if source.chat_id:
            parts.append(source.chat_id)
        if source.thread_id:
            parts.append(source.thread_id)
        isolate = group_sessions_per_user
        if source.thread_id and not thread_sessions_per_user:
            isolate = False
        pid = source.user_id_alt or source.user_id
        if isolate and pid:
            parts.append(str(pid))
        return ":".join(parts)

    gateway_session = types.ModuleType("gateway.session")
    gateway_session.SessionSource = SessionSource
    gateway_session.build_session_key = build_session_key

    # ----------------------- gateway.platforms.base ------------------------ #
    gateway_platforms = types.ModuleType("gateway.platforms")
    gateway_platforms.__path__ = []
    base_mod = types.ModuleType("gateway.platforms.base")

    class MessageType(Enum):
        TEXT = "text"
        LOCATION = "location"
        PHOTO = "photo"
        VIDEO = "video"
        AUDIO = "audio"
        VOICE = "voice"
        DOCUMENT = "document"
        STICKER = "sticker"
        COMMAND = "command"

    @dataclass
    class MessageEvent:
        text: str
        message_type: Any = MessageType.TEXT
        source: Any = None
        raw_message: Any = None
        message_id: Optional[str] = None
        platform_update_id: Optional[int] = None
        media_urls: List[str] = field(default_factory=list)
        media_types: List[str] = field(default_factory=list)
        reply_to_message_id: Optional[str] = None
        # Present on the real core dataclass (gateway/platforms/base.py); the
        # thread-context backfill sets these, and run.py gates the
        # "[Replying to: …]" prefix on reply_to_text + reply_to_message_id.
        reply_to_text: Optional[str] = None
        reply_to_author_id: Optional[str] = None
        reply_to_author_name: Optional[str] = None
        reply_to_is_own_message: bool = False
        auto_skill: Optional[Any] = None
        channel_prompt: Optional[str] = None
        channel_context: Optional[str] = None
        internal: bool = False
        metadata: Dict[str, Any] = field(default_factory=dict)
        # Present on both supported cores (v2026.8.x, v2026.9.x): False blocks
        # gateway control commands for this event (delegated agent tasks).
        allow_gateway_control: bool = True

    @dataclass
    class SendResult:
        success: bool
        message_id: Optional[str] = None
        error: Optional[str] = None
        raw_response: Any = None
        retryable: bool = False
        retry_after: Optional[float] = None
        continuation_message_ids: tuple = ()
        error_kind: Optional[str] = None

    SEND_ERROR_KINDS = frozenset(
        {"too_long", "bad_format", "forbidden", "not_found", "rate_limited", "transient", "unknown"}
    )

    def classify_send_error(exc, error_text: str = "") -> str:
        return "unknown"

    def resolve_channel_prompt(config_extra, channel_id, parent_id=None):
        prompts = (config_extra or {}).get("channel_prompts") or {}
        val = prompts.get(channel_id)
        if val is None and parent_id is not None:
            val = prompts.get(parent_id)
        return val or None

    def resolve_channel_skills(config_extra, channel_id, parent_id=None):
        """Stub of gateway.platforms.base.resolve_channel_skills.

        Mirrors the real resolver: ``channel_skill_bindings`` is a list of
        ``{id, skills|skill}`` entries; ``skill`` may be a bare string; result is
        a deduplicated list preserving order, or None when nothing matches.
        """
        bindings = (config_extra or {}).get("channel_skill_bindings") or []
        if not isinstance(bindings, list) or not bindings:
            return None
        ids = {str(x) for x in (channel_id, parent_id) if x}
        if not ids:
            return None
        for entry in bindings:
            if not isinstance(entry, dict) or str(entry.get("id", "")) not in ids:
                continue
            skills = entry.get("skills") or entry.get("skill")
            if isinstance(skills, str):
                s = skills.strip()
                return [s] if s else None
            if isinstance(skills, list) and skills:
                seen = []
                for name in skills:
                    n = str(name).strip()
                    if n and n not in seen:
                        seen.append(n)
                return seen or None
        return None

    def resolve_proxy_url(platform_env_var=None, *, target_hosts=None):
        return None

    def proxy_kwargs_for_aiohttp(proxy_url):
        return {}, {}

    _INBOUND_MEDIA_MAX = 128 * 1024 * 1024

    def get_inbound_media_max_bytes() -> int:
        return _INBOUND_MEDIA_MAX

    # Media cache helpers — return a deterministic fake local path so tests can
    # assert media_urls without touching disk.
    def cache_image_from_bytes(data: bytes, ext: str = ".jpg") -> str:
        return f"/tmp/rc_test_cache/image_{len(data)}{ext}"

    def cache_audio_from_bytes(data: bytes, ext: str = ".ogg") -> str:
        return f"/tmp/rc_test_cache/audio_{len(data)}{ext}"

    def cache_document_from_bytes(data: bytes, filename: str) -> str:
        return f"/tmp/rc_test_cache/doc_{filename}"

    async def cache_image_from_url(url: str, ext: str = ".jpg", retries: int = 2) -> str:
        return f"/tmp/rc_test_cache/url_image{ext}"

    class BasePlatformAdapter:
        """Faithful-enough base: implements the helpers the RC adapter calls."""

        supports_code_blocks = False
        supports_async_delivery = True
        splits_long_messages = False
        typed_command_prefix = "/"

        def __init__(self, config, platform) -> None:
            self.config = config
            self.platform = platform
            self._message_handler = None
            self._running = False
            self._fatal_error_code = None
            self._fatal_error_message = None
            self._fatal_error_retryable = True
            self._background_tasks: set = set()
            self._typing_paused: set = set()
            self._platform_lock_scope = None
            self._platform_lock_identity = None
            # Test bookkeeping for lock + fatal calls.
            self.lock_acquire_should_succeed = True
            self.acquired_locks: List[Tuple[str, str, str]] = []
            self.released_locks = 0
            self.fatal_calls: List[Tuple[str, str, bool]] = []
            self.handled_events: List[Any] = []

        # --- notices ------------------------------------------------------- #
        async def send_private_notice(
            self, chat_id, user_id, content, reply_to=None, metadata=None
        ):
            """Mirrors gateway/platforms/base.py: default is a normal send, so
            one call path works on platforms with no private/ephemeral channel."""
            return await self.send(
                chat_id=chat_id, content=content, reply_to=reply_to, metadata=metadata
            )

        # --- lock helpers (3 positional args) -------------------------- #
        def _acquire_platform_lock(self, scope: str, identity: str, resource_desc: str) -> bool:
            if not self.lock_acquire_should_succeed:
                self._set_fatal_error(f"{scope}_lock", "lock contended", retryable=True)
                return False
            self._platform_lock_scope = scope
            self._platform_lock_identity = identity
            self.acquired_locks.append((scope, identity, resource_desc))
            return True

        def _release_platform_lock(self) -> None:
            if self._platform_lock_identity is None:
                return
            self.released_locks += 1
            self._platform_lock_scope = None
            self._platform_lock_identity = None

        # --- fatal / connected state -------------------------------------- #
        def _set_fatal_error(self, code: str, message: str, *, retryable: bool) -> None:
            self._running = False
            self._fatal_error_code = code
            self._fatal_error_message = message
            self._fatal_error_retryable = retryable
            self.fatal_calls.append((code, message, retryable))

        def _mark_connected(self) -> None:
            self._running = True
            self._fatal_error_code = None

        def _mark_disconnected(self) -> None:
            self._running = False

        # --- typing pause helpers ----------------------------------------- #
        def pause_typing_for_chat(self, chat_id: str) -> None:
            self._typing_paused.add(chat_id)

        def resume_typing_for_chat(self, chat_id: str) -> None:
            self._typing_paused.discard(chat_id)

        # --- formatting + truncation -------------------------------------- #
        def format_message(self, content: str) -> str:
            return content

        @staticmethod
        def truncate_message(content: str, max_length: int = 4096, len_fn=None) -> List[str]:
            # Honours len_fn like the real splitter (no fence handling needed here).
            measure = len_fn or len
            if measure(content) <= max_length:
                return [content]
            chunks, current = [], ""
            for ch in content:
                if current and measure(current + ch) > max_length:
                    chunks.append(current)
                    current = ""
                current += ch
            return chunks + ([current] if current else [])

        # --- source builder ----------------------------------------------- #
        def build_source(
            self,
            chat_id: str,
            chat_name=None,
            chat_type: str = "dm",
            user_id=None,
            user_name=None,
            thread_id=None,
            chat_topic=None,
            user_id_alt=None,
            chat_id_alt=None,
            is_bot: bool = False,
            guild_id=None,
            parent_chat_id=None,
            message_id=None,
            role_authorized: bool = False,
        ):
            return SessionSource(
                platform=self.platform,
                chat_id=str(chat_id),
                chat_name=chat_name,
                chat_type=chat_type,
                user_id=str(user_id) if user_id else None,
                user_name=user_name,
                thread_id=str(thread_id) if thread_id else None,
                chat_topic=(chat_topic or None) or None,
                is_bot=is_bot,
                message_id=str(message_id) if message_id else None,
                role_authorized=role_authorized,
            )

        # --- inbound hand-off --------------------------------------------- #
        async def handle_message(self, event) -> None:
            self.handled_events.append(event)

    base_mod.BasePlatformAdapter = BasePlatformAdapter
    base_mod.MessageEvent = MessageEvent
    base_mod.MessageType = MessageType
    base_mod.SendResult = SendResult
    base_mod.SEND_ERROR_KINDS = SEND_ERROR_KINDS
    base_mod.classify_send_error = classify_send_error
    base_mod.resolve_channel_prompt = resolve_channel_prompt
    base_mod.resolve_channel_skills = resolve_channel_skills
    base_mod.resolve_proxy_url = resolve_proxy_url
    base_mod.proxy_kwargs_for_aiohttp = proxy_kwargs_for_aiohttp
    base_mod.get_inbound_media_max_bytes = get_inbound_media_max_bytes
    base_mod.cache_image_from_bytes = cache_image_from_bytes
    base_mod.cache_audio_from_bytes = cache_audio_from_bytes
    base_mod.cache_document_from_bytes = cache_document_from_bytes
    base_mod.cache_image_from_url = cache_image_from_url

    # ------------------------------ tools.* -------------------------------- #
    tools_pkg = types.ModuleType("tools")
    tools_pkg.__path__ = []
    url_safety = types.ModuleType("tools.url_safety")
    url_safety.is_safe_url = lambda url: True  # default-allow in tests; overridable
    approval = types.ModuleType("tools.approval")
    approval.resolve_gateway_approval = lambda session_key, choice, resolve_all=False: 1
    clarify_gateway = types.ModuleType("tools.clarify_gateway")
    clarify_gateway.mark_awaiting_text = lambda clarify_id: True
    clarify_gateway.resolve_gateway_clarify = lambda clarify_id, response: True

    # ------------------------- hermes_cli.config --------------------------- #
    hermes_cli_pkg = types.ModuleType("hermes_cli")
    hermes_cli_pkg.__path__ = []
    hermes_config = types.ModuleType("hermes_cli.config")
    _env_store: Dict[str, str] = {}

    def get_env_value(name: str):
        return _env_store.get(name)

    def save_env_value(name: str, value: str) -> None:
        _env_store[name] = value

    hermes_config.get_env_value = get_env_value
    hermes_config.save_env_value = save_env_value
    hermes_config._env_store = _env_store  # test handle

    cli_output = types.ModuleType("hermes_cli.cli_output")
    cli_output.print_header = lambda *a, **k: None
    cli_output.print_info = lambda *a, **k: None
    cli_output.print_success = lambda *a, **k: None
    cli_output.prompt = lambda *a, **k: ""
    cli_output.prompt_yes_no = lambda *a, **k: False

    # ----------------------------- agent.redact ---------------------------- #
    agent_pkg = types.ModuleType("agent")
    agent_pkg.__path__ = []
    redact_mod = types.ModuleType("agent.redact")
    import re as _re

    # `x-auth-token` IS already covered by the built-in secret
    # header regex, so the stub redactor scrubs the HEADER form already — the RC
    # patch only needs to add the bare JSON-body token form.
    _HEADER_RE = _re.compile(r"(?i)(x-auth-token\s*:\s*)(\S+)")

    # Plugin-registered patterns, modelled on Hermes 0.22.5 ``agent.redact``:
    # same acceptance rules, same ``(?<!word)(…)(?!word)`` matcher, and the
    # whole match masked keeping its first 6 and last 4 characters.
    _plugin_patterns: list = []
    _plugin_re = [None]

    def _literal_prefix(pattern):
        out = []
        for ch in pattern:
            if ch in "\\[](){}.*+?|^$":
                break
            out.append(ch)
        return "".join(out)

    def register_redaction_patterns(patterns, source="plugin"):
        accepted = 0
        for pattern in patterns or []:
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            pattern = pattern.strip()
            try:
                _re.compile(pattern)
            except _re.error:
                continue
            depth, top_alt = 0, False
            for i, ch in enumerate(pattern):
                if ch == "(" and (i == 0 or pattern[i - 1] != "\\"):
                    depth += 1
                elif ch == ")" and pattern[i - 1] != "\\":
                    depth -= 1
                elif ch == "|" and depth == 0:
                    top_alt = True
            if top_alt or len(_literal_prefix(pattern)) < 2 or pattern in _plugin_patterns:
                continue
            _plugin_patterns.append(pattern)
            accepted += 1
        if _plugin_patterns:
            _plugin_re[0] = _re.compile(
                r"(?<![A-Za-z0-9_-])(" + "|".join(_plugin_patterns) + r")(?![A-Za-z0-9_-])")
        return accepted

    def _mask(token):
        return token[:6] + "..." + token[-4:] if len(token) >= 18 else "***"

    def redact_sensitive_text(text, *, force=False, code_file=False, file_read=False):
        if not text:
            return text
        text = _HEADER_RE.sub(r"\1***", text)
        if _plugin_re[0] is not None:
            text = _plugin_re[0].sub(lambda m: _mask(m.group(1)), text)
        return text

    def redact_terminal_output(text, *args, **kwargs):
        return redact_sensitive_text(text)

    redact_mod.redact_sensitive_text = redact_sensitive_text
    redact_mod.redact_terminal_output = redact_terminal_output
    redact_mod.register_redaction_patterns = register_redaction_patterns
    redact_mod._plugin_patterns = _plugin_patterns

    # ------------------------- gateway.session_context --------------------- #
    # Mirrors the real module's surface the plugin reads: ``_VAR_MAP`` (name ->
    # ContextVar), the ``_UNSET`` sentinel, and set/clear/reset helpers.
    import contextvars as _cv

    session_context = types.ModuleType("gateway.session_context")
    _unset = object()
    _names = (
        "HERMES_SESSION_PLATFORM", "HERMES_SESSION_SOURCE", "HERMES_SESSION_CHAT_ID",
        "HERMES_SESSION_THREAD_ID", "HERMES_SESSION_USER_ID", "HERMES_SESSION_USER_NAME",
        "HERMES_SESSION_KEY", "HERMES_CRON_SESSION",
    )
    _var_map = {n: _cv.ContextVar(n, default=_unset) for n in _names}

    def set_session_vars(platform="", source="", chat_id="", thread_id="", user_id="",
                         user_name="", session_key="", cron_session=_unset, **_ignored):
        values = {
            "HERMES_SESSION_PLATFORM": platform, "HERMES_SESSION_SOURCE": source,
            "HERMES_SESSION_CHAT_ID": chat_id, "HERMES_SESSION_THREAD_ID": thread_id,
            "HERMES_SESSION_USER_ID": user_id, "HERMES_SESSION_USER_NAME": user_name,
            "HERMES_SESSION_KEY": session_key,
        }
        tokens = [_var_map[k].set(v) for k, v in values.items()]
        if cron_session is not _unset:
            tokens.append(_var_map["HERMES_CRON_SESSION"].set(cron_session))
        return tokens

    def clear_session_vars(tokens):
        for var in _var_map.values():
            var.set("")

    def reset_session_vars():
        for var in _var_map.values():
            var.set(_unset)

    session_context._VAR_MAP = _var_map
    session_context._UNSET = _unset
    session_context.set_session_vars = set_session_vars
    session_context.clear_session_vars = clear_session_vars
    session_context.reset_session_vars = reset_session_vars
    gateway_pkg.session_context = session_context

    # Core's MEDIA-path policy (non-strict): an existing regular file outside
    # the system/credential denylist.
    def validate_media_delivery_path(path, session_key=""):
        import os as _os

        try:
            resolved = _os.path.realpath(_os.path.expanduser(str(path)))
        except (TypeError, ValueError):
            return None
        if not _os.path.isabs(str(path)) or not _os.path.isfile(resolved):
            return None
        denied = ("/etc", "/proc", "/sys", "/dev", "/root", _os.path.expanduser("~/.ssh"))
        for d in {x for p in denied for x in (p, _os.path.realpath(p))}:  # /etc -> /private/etc
            if resolved == d or resolved.startswith(d + "/"):
                return None
        return resolved

    base_mod.validate_media_delivery_path = validate_media_delivery_path

    # Register every stub module.
    for name, mod in [
        ("gateway", gateway_pkg),
        ("gateway.config", gateway_config),
        ("gateway.session", gateway_session),
        ("gateway.session_context", session_context),
        ("gateway.platforms", gateway_platforms),
        ("gateway.platforms.base", base_mod),
        ("tools", tools_pkg),
        ("tools.url_safety", url_safety),
        ("tools.approval", approval),
        ("tools.clarify_gateway", clarify_gateway),
        ("hermes_cli", hermes_cli_pkg),
        ("hermes_cli.config", hermes_config),
        ("hermes_cli.cli_output", cli_output),
        ("agent", agent_pkg),
        ("agent.redact", redact_mod),
    ]:
        sys.modules.setdefault(name, mod)


if STUBBED_CORE:
    _install_core_stubs()


# =========================================================================== #
# Import the plugin AFTER stubs are in place. Bind the package to THIS repo's
# directory first (so its relative imports load our files even if another
# ``plugins`` package is on sys.path).
# =========================================================================== #
_bind_local_package()
from plugins.rocketchat import adapter as rc_adapter  # noqa: E402,F401  (import = load check)
from plugins.rocketchat.plugin import register  # noqa: E402


def _platform_registry():
    """Return the live platform registry (stub or real).

    The stub exposes it as ``gateway.config.platform_registry``; the real tree
    keeps it in ``gateway.platform_registry.platform_registry``. Try both.
    """
    import gateway.config as gc

    reg = getattr(gc, "platform_registry", None)
    if reg is not None:
        return reg
    try:
        from gateway.platform_registry import platform_registry as real_reg

        return real_reg
    except Exception:
        return None


# =========================================================================== #
# Mock context for register(ctx)
# =========================================================================== #
class MockPluginContext:
    """Captures the kwargs register() passes to ctx.register_platform()."""

    def __init__(self) -> None:
        self.register_calls: List[Dict[str, Any]] = []

    def register_redaction_patterns(self, patterns) -> int:
        from agent.redact import register_redaction_patterns

        self.redaction_patterns = list(patterns)
        return register_redaction_patterns(patterns, source="plugin:rocketchat-platform")

    def register_platform(self, **kwargs) -> None:
        self.register_calls.append(kwargs)
        # Seed the registry so Platform("rocketchat") resolves. Works
        # against BOTH the conftest stub registry (register_entry) and the real
        # gateway.platform_registry (register(PlatformEntry)).
        reg = _platform_registry()
        if reg is None:
            return
        name = kwargs.get("name")
        if not name or reg.is_registered(name):
            return
        if hasattr(reg, "register_entry"):
            reg.register_entry(name, types.SimpleNamespace(**kwargs))
        elif hasattr(reg, "register"):
            # Real registry: build a genuine PlatformEntry from the kwargs.
            try:
                from gateway.platform_registry import PlatformEntry

                kwargs.setdefault("plugin_name", "rocketchat")
                reg.register(PlatformEntry(**kwargs))
            except Exception:
                pass


@pytest.fixture
def mock_ctx() -> MockPluginContext:
    return MockPluginContext()


# =========================================================================== #
# AUTOUSE: register BEFORE any adapter is constructed.
# =========================================================================== #
@pytest.fixture(autouse=True)
def _register_rocketchat():
    """Ensure ``rocketchat`` is registered so ``Platform("rocketchat")`` resolves.

    Runs before every test (autouse). Idempotent: register() is a no-op on the
    real registry's second call only if the registry rejects dupes, so we guard.
    """
    reg = _platform_registry()
    if reg is not None and not reg.is_registered("rocketchat"):
        register(MockPluginContext())
    yield


# =========================================================================== #
# Env isolation: clear ROCKETCHAT_* env around each test.
# =========================================================================== #
@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    """Neutralize real backoff sleeps so the suite stays fast (no wall time).

    REST 429 retries and DDP reconnect ladders both ``await asyncio.sleep(...)``;
    tests assert on the *computed* delay, not on real elapsed time, so we replace
    sleep with an instant no-op. Tests that need to read the requested delay
    monkeypatch ``asyncio.sleep`` themselves with a capturing stub.
    """
    real_sleep = asyncio.sleep

    async def _instant(delay, *a, **k):
        return await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _instant)
    yield


@pytest.fixture(autouse=True)
def _isolated_hermes_home(monkeypatch, tmp_path):
    """Media caches and plugin state (thread markers) resolve under HERMES_HOME:
    keep them in a temp dir instead of the developer's own ~/.hermes.

    This also pins the profile ``.env`` rung that ``profile_env.resolve`` reads,
    so a developer with a real ``~/.hermes/.env`` cannot have their own live bot
    token bleed into the suite. The parsed-``.env`` cache is dropped around each
    test so one test's profile file never answers for another's.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    from plugins.rocketchat import profile_env

    profile_env.invalidate_cache()
    yield
    profile_env.invalidate_cache()


@pytest.fixture(autouse=True)
def _clean_rc_env(monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("ROCKETCHAT_"):
            monkeypatch.delenv(key, raising=False)
    # Reset the stub env store too.
    if STUBBED_CORE:
        import hermes_cli.config as hc

        hc._env_store.clear()
    yield


# =========================================================================== #
# Fake PlatformConfig
# =========================================================================== #
@pytest.fixture
def make_config():
    """Factory: build a PlatformConfig with the given extra/token."""
    from gateway.config import PlatformConfig

    def _make(extra: Optional[Dict[str, Any]] = None, token: Optional[str] = None):
        return PlatformConfig(enabled=True, token=token, extra=extra or {})

    return _make


@pytest.fixture
def rc_config(make_config):
    """A minimal valid RC config (url + token + user_id in extra)."""
    return make_config(
        extra={
            "url": "https://chat.example.com",
            "token": "pat_TESTTOKEN_aaaaaaaaaaaaaaaaaaaaaa",
            "user_id": "BOTUSERID01",
            "username": "agent-1",
            # Most tests DM the agent as an ordinary user; the default policy
            # (server admins only) has its own tests in test_inbound_gating.py.
            "dm_policy": "open",
        }
    )


# =========================================================================== #
# Mock aiohttp ClientSession — canned JSON per path
# =========================================================================== #
class FakeResponse:
    def __init__(self, status: int, json_body: Any = None, headers=None, raw_text="", raw_bytes=None):
        import json as _json

        self.status = status
        self._json_body = json_body
        self.headers = headers or {}
        self._raw_text = raw_text
        # The body stream, as aiohttp exposes it: the REST layer reads JSON from
        # here (bounded) rather than via resp.json(), and downloads stream it.
        if raw_bytes is not None:
            body = raw_bytes
        elif json_body is not None:
            body = _json.dumps(json_body).encode()
        else:
            body = raw_text.encode() if raw_text else b""
        self.content = _FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        if self._json_body is None:
            raise ValueError("no json")
        return self._json_body

    async def text(self):
        return self._raw_text


class _FakeContent:
    def __init__(self, data: bytes):
        self._data = data

    async def iter_chunked(self, n):
        for i in range(0, len(self._data), n):
            yield self._data[i : i + n]


class FakeClientSession:
    """Routes by (method, path-substring) to canned FakeResponses.

    ``routes`` maps a path substring -> FakeResponse OR a callable(method, url,
    **kw) -> FakeResponse. ``calls`` records every request for assertions.
    """

    def __init__(self, routes: Dict[str, Any], record: List[Dict[str, Any]]):
        self._routes = routes
        self.calls = record
        self.closed = False

    def _match(self, method: str, url: str, **kw) -> FakeResponse:
        self.calls.append({"method": method, "url": url, "kw": kw})
        for frag, resp in self._routes.items():
            if frag in url:
                if callable(resp):
                    return resp(method, url, **kw)
                return resp
        return FakeResponse(404, {"success": False, "error": "no route", "errorType": "not-found"})

    # aiohttp surface used by rest.py
    def request(self, method, url, **kw):
        return self._match(method, url, **kw)

    def get(self, url, **kw):
        return self._match("GET", url, **kw)

    def post(self, url, **kw):
        return self._match("POST", url, **kw)

    async def close(self):
        self.closed = True


@pytest.fixture
def fake_session_factory():
    """Returns (factory, calls): factory(routes) -> FakeClientSession sharing calls."""
    calls: List[Dict[str, Any]] = []

    def _factory(routes: Dict[str, Any]) -> FakeClientSession:
        return FakeClientSession(routes, calls)

    return _factory, calls


@pytest.fixture
def make_rest(fake_session_factory):
    """Build a RocketChatREST with its aiohttp session pre-stubbed by routes."""
    from plugins.rocketchat.rest import RocketChatREST

    factory, calls = fake_session_factory

    def _make(routes: Dict[str, Any], token_cell=None, **kw):
        rest = RocketChatREST(
            "https://chat.example.com",
            "pat_TESTTOKEN",
            "BOTUSERID01",
            True,
            token_cell=token_cell,
            **kw,
        )
        rest._session = factory(routes)
        return rest

    return _make, calls


# =========================================================================== #
# Mock websocket yielding scripted DDP frames
# =========================================================================== #
class FakeWSMessage:
    def __init__(self, mtype, data):
        self.type = mtype
        self.data = data


class FakeWebSocket:
    """Scripted DDP websocket.

    ``incoming`` is a list of already-JSON-encoded strings the server "sends".
    Sent frames are captured in ``sent`` (parsed dicts). Iterating yields TEXT
    messages; ``receive()`` pops the next scripted frame.
    """

    def __init__(self, incoming: List[str]):
        import aiohttp

        self._incoming = list(incoming)
        self.sent: List[Dict[str, Any]] = []
        self.closed = False
        self._WSMsgType = aiohttp.WSMsgType

    async def send_str(self, payload: str) -> None:
        import json

        self.sent.append(json.loads(payload))

    async def receive(self):
        if self._incoming:
            return FakeWSMessage(self._WSMsgType.TEXT, self._incoming.pop(0))
        return FakeWSMessage(self._WSMsgType.CLOSED, None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._incoming:
            raise StopAsyncIteration
        return FakeWSMessage(self._WSMsgType.TEXT, self._incoming.pop(0))

    async def close(self):
        self.closed = True


@pytest.fixture
def make_ws():
    """Factory building a FakeWebSocket from a list of dict frames (auto-JSON)."""
    import json

    def _make(frames: List[Dict[str, Any]]) -> FakeWebSocket:
        return FakeWebSocket([json.dumps(f) for f in frames])

    return _make


# =========================================================================== #
# A DDP client with a fake REST for room-type lookups
# =========================================================================== #
class FakeREST:
    """Minimal REST double for the DDP client's rooms.info lookups."""

    def __init__(self, rooms: Optional[Dict[str, Dict[str, Any]]] = None):
        self._rooms = rooms or {}
        self.room_info_calls: List[str] = []
        self.ssl_ctx = None

    async def room_info(self, rid: str) -> Dict[str, Any]:
        self.room_info_calls.append(rid)
        return self._rooms.get(rid, {})

    async def get(self, path: str) -> Dict[str, Any]:
        return {}


@pytest.fixture
def make_ddp():
    """Factory for a RocketChatDDP wired to a FakeREST + capturing on_message."""
    from plugins.rocketchat.realtime import RocketChatDDP

    def _make(
        rooms: Optional[Dict[str, Dict[str, Any]]] = None,
        dm_rooms: Optional[set] = None,
        bot_user_id: str = "BOTUSERID01",
        bot_username: str = "agent-1",
        on_message: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        set_fatal=None,
        password: str = "",
    ):
        received: List[Dict[str, Any]] = []

        async def _default_on_message(msg, meta=None):
            received.append(msg)

        rest = FakeREST(rooms)
        ddp = RocketChatDDP(
            "https://chat.example.com",
            ["pat_TESTTOKEN"],
            bot_user_id,
            True,
            on_message or _default_on_message,
            rest,
            dm_rooms if dm_rooms is not None else set(),
            bot_username=bot_username,
            password=password,
            set_fatal=set_fatal,
        )
        ddp._test_received = received
        ddp._test_rest = rest
        return ddp

    return _make


# =========================================================================== #
# Hermes task-local session context (who is asking) for the agent-tool tests.
# Works against the stub and the real ``gateway.session_context`` alike.
# =========================================================================== #
@pytest.fixture
def rc_session():
    from gateway import session_context as sc

    def _bind(platform="rocketchat", chat_id="ROOM1", user_id="USER7", thread_id="", cron=False):
        kwargs = dict(platform=platform, chat_id=chat_id, user_id=user_id, thread_id=thread_id)
        if cron:
            kwargs["cron_session"] = "1"
        sc.set_session_vars(**kwargs)

    yield _bind
    sc.reset_session_vars()


# =========================================================================== #
# Event loop helper for synchronous test bodies that drive coroutines.
# =========================================================================== #
@pytest.fixture
def run_async():
    # One loop per test, shared by its calls. Python 3.14 (Hermes v0.22's
    # runtime) no longer makes one on demand: get_event_loop() raises there.
    loop = asyncio.new_event_loop()

    def _run(coro):
        return loop.run_until_complete(coro)

    yield _run
    loop.close()
