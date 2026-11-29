"""Rocket.Chat platform plugin for Hermes Agent.

Standalone platform adapter (registry key ``rocketchat``). The package
re-exports the plugin entry points so the Hermes plugin loader finds
``register`` directly on the package. ``tests/`` deliberately ships without an
``__init__.py`` so it can never shadow this re-export.

Modules:
  * ``plugin``     — ``register(ctx)``: platform entry, agent tools, config, setup
  * ``adapter``    — the live gateway adapter (inbound gating, outbound send)
  * ``realtime``   — DDP/WebSocket receive loop
  * ``rest``       — REST client and the two-step upload
  * ``tools``      — agent tools (read/act in Rocket.Chat, authorised per requester)
  * ``media``      — inbound attachment download + caching
  * ``filters``    — republished-message detection, replay dedup
  * ``commands``   — ``!command`` alias for clients that swallow ``/``
  * ``delegation`` — loop-safe agent-to-agent tasks, bot-sender detection
  * ``standalone`` — out-of-process sender for cron delivery
  * ``allowlist``  — optional managed, hot-reloaded user allowlist
  * ``settings``   — configuration readers
  * ``format``     — outbound formatting and message-size units

Two modules are imported for an import-time side effect, each wrapped so a
failure can never block plugin load: ``redact_patch`` masks bare Rocket.Chat
tokens in logs, and ``env_scrub`` keeps the bot's credentials out of the
processes the agent spawns.
"""
from __future__ import annotations

try:  # pragma: no cover - defensive import guard
    from . import redact_patch as _redact_patch  # noqa: F401
except Exception:  # pragma: no cover
    pass

try:  # pragma: no cover - defensive import guard
    from . import env_scrub as _env_scrub  # noqa: F401
except Exception:  # pragma: no cover
    pass

from .adapter import RocketChatAdapter  # noqa: E402
from .plugin import (  # noqa: E402
    check_requirements,
    is_connected,
    register,
    validate_config,
)

__all__ = [
    "RocketChatAdapter",
    "check_requirements",
    "is_connected",
    "register",
    "validate_config",
]
