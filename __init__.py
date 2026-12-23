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
  * ``old_instructions`` — points the agent at the tools when an older skill uses a hidden key
  * ``format``     — outbound formatting and message-size units

The bot's credentials stay out of the processes the agent spawns because
``plugin.yaml`` declares them ``password: true``: Hermes strips a platform
plugin's declared secrets from every child it starts. ``redaction`` registers
the token-masking patterns from ``register()`` through Hermes' public hook.
"""
from __future__ import annotations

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
