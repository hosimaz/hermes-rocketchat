"""Configuration readers for the Rocket.Chat plugin.

Every setting has one config.yaml key (under ``platforms.rocketchat.extra``) and
one environment variable. Precedence is the same for all of them: a value set in
``extra`` wins, then the environment, then the default. Readers are cheap and
side-effect free, so callers read at the point of use rather than caching —
the agent tools run outside the adapter and must see the same values.

The environment rung is resolved against the ACTIVE Hermes profile
(``profile_env.resolve``), not the raw process environment: one multiplexed
gateway serves several profiles from one process, so a bare ``os.getenv``
would hand every profile the same bot identity. See ``profile_env`` for the
resolution ladder and the single-profile compatibility guarantee.

The authoritative inventory of names and defaults is ``plugin.yaml`` plus the
README's configuration table; keep all three in sync when adding a setting.
"""
from __future__ import annotations

import os
from typing import Any, FrozenSet, Iterable, Mapping, Optional

from .profile_env import profile_scoped
from .profile_env import resolve as _resolve_env

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _raw(extra: Optional[Mapping[str, Any]], key: Optional[str], env: str) -> Any:
    """The configured raw value: ``extra[key]`` if set, else ``$env``, else None.

    ``$env`` is this PROFILE's value (``profile_env.resolve``), so two profiles
    served by one gateway process read their own ``.env`` rather than whichever
    value the process happened to be launched with.
    """
    if extra and key:
        value = extra.get(key)
        if value is not None and value != "":
            return value
    value = _resolve_env(env)
    if value is None or value.strip() == "":
        return None
    return value


def parse_bool(value: Any, default: bool) -> bool:
    """``1/true/yes/on`` → True, ``0/false/no/off`` → False, anything else → default."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return default


def get_bool(extra: Optional[Mapping[str, Any]], key: Optional[str], env: str, default: bool) -> bool:
    return parse_bool(_raw(extra, key, env), default)


def get_str(extra: Optional[Mapping[str, Any]], key: Optional[str], env: str, default: str = "") -> str:
    value = _raw(extra, key, env)
    return default if value is None else str(value).strip()


def get_csv(extra: Optional[Mapping[str, Any]], key: Optional[str], env: str) -> FrozenSet[str]:
    """A comma-separated env value or a YAML list, as a set of trimmed strings."""
    value = _raw(extra, key, env)
    if value is None:
        return frozenset()
    items: Iterable[Any] = value if isinstance(value, (list, tuple, set, frozenset)) else str(value).split(",")
    return frozenset(s for s in (str(v).strip() for v in items) if s)


def get_int(
    extra: Optional[Mapping[str, Any]],
    key: Optional[str],
    env: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """An integer clamped to ``[minimum, maximum]``; unparseable values keep the default."""
    value = _raw(extra, key, env)
    if value is None:
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def get_choice(
    extra: Optional[Mapping[str, Any]],
    key: Optional[str],
    env: str,
    default: str,
    choices: FrozenSet[str],
) -> str:
    """A lower-cased value restricted to ``choices``; anything else keeps the default."""
    value = _raw(extra, key, env)
    if value is None:
        return default
    text = str(value).strip().lower()
    return text if text in choices else default


# --------------------------------------------------------------------------- #
# Connection settings shared by the adapter, the agent tools and the standalone
# (out-of-process cron) sender.
# --------------------------------------------------------------------------- #
def base_url(extra: Optional[Mapping[str, Any]] = None) -> str:
    return get_str(extra, "url", "ROCKETCHAT_URL").rstrip("/")


def auth_token(extra: Optional[Mapping[str, Any]] = None, config_token: Optional[str] = None) -> str:
    """The bot's PAT. ``ROCKETCHAT_TOKEN`` is accepted as a back-compat alias."""
    if config_token:
        return str(config_token).strip()
    return get_str(extra, "token", "ROCKETCHAT_AUTH_TOKEN") or get_str(None, None, "ROCKETCHAT_TOKEN")


def bot_user_id(extra: Optional[Mapping[str, Any]] = None) -> str:
    return get_str(extra, "user_id", "ROCKETCHAT_USER_ID")


def verify_tls(extra: Optional[Mapping[str, Any]] = None) -> bool:
    return get_bool(extra, "verify_tls", "ROCKETCHAT_VERIFY_TLS", True)


def export_to_env(extra: Optional[Mapping[str, Any]], names: Mapping[str, str]) -> None:
    """Copy ``extra[key]`` into ``os.environ[env]`` where the variable is unset.

    The agent tools run outside the adapter and cannot see ``PlatformConfig.extra``;
    exporting at adapter start makes a config.yaml value apply to them too.

    Skipped entirely under a multiplexed secondary profile's scope: ``os.environ``
    is process-wide and first-writer-wins, so exporting there would pin THIS
    profile's config.yaml value for every other profile the gateway serves. Those
    profiles' tools read their own ``.env`` through ``profile_env.resolve``
    instead.
    """
    if profile_scoped():
        return
    for key, env in names.items():
        value = (extra or {}).get(key)
        if value is None or value == "" or _resolve_env(env):
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            value = ",".join(str(v) for v in value)
        elif isinstance(value, bool):
            value = "true" if value else "false"
        os.environ[env] = str(value)


# Settings the agent tools read (they only see the environment).
TOOL_SETTINGS = {
    "agent_tools": "ROCKETCHAT_AGENT_TOOLS",
    "tools_trusted_platforms": "ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS",
    "bot_peers": "ROCKETCHAT_BOT_PEERS",
    "delegation_log_channel": "ROCKETCHAT_DELEGATION_LOG_CHANNEL",
}


_OFF = frozenset({"off", "none", "false", "0", "no"})


def delegation_log_channel(extra: Optional[Mapping[str, Any]] = None) -> str:
    """Room id where delegations between agents are copied for people to follow.

    Defaults to ``ROCKETCHAT_HOME_CHANNEL``; ``off`` turns the copy off. Empty
    when there is nowhere to copy to.
    """
    value = get_str(extra, "delegation_log_channel", "ROCKETCHAT_DELEGATION_LOG_CHANNEL")
    if value.lower() in _OFF:
        return ""
    if value:
        return value
    home = (extra or {}).get("home_channel")
    if isinstance(home, str) and home.strip():
        return home.strip()
    return get_str(None, None, "ROCKETCHAT_HOME_CHANNEL")

# Values for ROCKETCHAT_BOT_MESSAGES: how ordinary (non-delegation) messages from
# other bots are treated. See the README "Bots and agents" section.
BOT_MESSAGE_POLICIES = frozenset({"ignore", "mentions", "all"})

# Values for ROCKETCHAT_DM_POLICY: who may hold a private (DM) conversation with
# the agent. "admins" (default) — Rocket.Chat server admins plus the users in
# ROCKETCHAT_DM_ALLOWED_USERS; "allowlist" — only those users (an empty list
# means nobody); "open" — everyone the gateway allows. Peer agents may always DM
# (delegation runs over DMs). See the README.
DM_POLICIES = frozenset({"admins", "allowlist", "open"})

# Values for ROCKETCHAT_AGENT_TOOLS.
AGENT_TOOL_MODES = frozenset({"all", "read", "off"})
