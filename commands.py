"""Typed-command normalisation for Rocket.Chat.

Rocket.Chat's web and desktop clients treat a leading ``/`` as a client-side
slash command: an unknown one (``/approve``, ``/new``, ``/stop``) is rejected
in the composer and never sent, unless the workspace enables
``Message_AllowUnrecognizedSlashCommand``. Mobile clients send it as text.

So, like Hermes' Matrix and Slack adapters, the plugin advertises ``!`` as the
prefix users can always type (``typed_command_prefix = "!"`` — the gateway uses
it in its own prompts, e.g. "Reply ``!approve``"), and rewrites ``!name`` to
``/name`` when ``name`` is a real gateway or skill command. Ordinary
exclamations ("!important", "!!!") stay chat text. ``/name`` keeps working
wherever the client delivers it.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

_BANG_COMMAND_RE = re.compile(r"^!([A-Za-z][A-Za-z0-9_-]*)(?=$|\s)(.*)$", re.DOTALL)


def _resolve_command(name: str) -> Optional[str]:
    """The dispatchable token for ``name`` if it is a known command, else None."""
    candidates = list(dict.fromkeys((name.lower(), name.lower().replace("_", "-"))))
    try:
        from hermes_cli.commands import is_gateway_known_command

        for candidate in candidates:
            if is_gateway_known_command(candidate):
                return candidate
    except Exception:
        logger.debug("rocketchat: gateway command lookup failed for %r", name, exc_info=True)
    try:
        from agent.skill_commands import get_skill_commands

        skill_commands = get_skill_commands() or {}  # keys are "/name"
        for candidate in candidates:
            if f"/{candidate}" in skill_commands:
                return candidate
    except Exception:
        logger.debug("rocketchat: skill command lookup failed for %r", name, exc_info=True)
    return None


def normalize_bang_command(text: str) -> str:
    """``!approve now`` → ``/approve now`` for known commands; anything else unchanged."""
    if not text or not text.startswith("!"):
        return text
    match = _BANG_COMMAND_RE.match(text)
    if match is None:
        return text
    resolved = _resolve_command(match.group(1))
    if resolved is None:
        return text
    return f"/{resolved}{match.group(2) or ''}"


def strip_leading_mention(text: str, bot_username: str) -> str:
    """Drop a leading ``@bot`` (plus ``,`` / ``:`` / ``-``) so a command sits at position 0.

    Some clients keep the addressee in DMs ("@agent-1 /new"); a command is only a
    command at position zero, so the prefix would otherwise hide it.
    """
    if not text or not bot_username:
        return text
    pattern = r"^@%s(?:\s+|[,:-]\s*)" % re.escape(bot_username)
    stripped = re.sub(pattern, "", text, count=1, flags=re.IGNORECASE)
    return stripped if stripped != text and stripped.lstrip().startswith(("/", "!")) else text
