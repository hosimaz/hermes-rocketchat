"""Mask Rocket.Chat tokens in Hermes logs and tool output.

Registered through Hermes' public ``ctx.register_redaction_patterns`` (Hermes
0.22.5+), so the plugin no longer rewires ``agent.redact`` at runtime.

Already covered by Hermes itself, so not repeated here:
  * the ``X-Auth-Token: <token>`` header form.

Added here (Hermes' built-ins miss them):
  * a token as a JSON value, as in the DDP login frame and REST payloads:
    ``"resume":"<token>"``, ``"authToken":"<token>"``, ``"token":"<token>"``…
  * a token in a query string: ``?authToken=<token>``, ``&rc_token=<token>``…

Hermes' rules for a registered pattern: it must start with at least two literal
characters (its cheap pre-check) and must not use a top-level ``|``. So each
key gets its own pattern. Hermes masks the whole match and keeps its first six
and last four characters, as it does for every other secret; the first six are
the key name, so at most the token's last four characters stay visible.

Registration never raises: on a Hermes without the hook the plugin still loads,
and these two forms are simply not masked.
"""
from __future__ import annotations

import logging
from typing import List

logger = logging.getLogger(__name__)

# A Rocket.Chat token or PAT: base64url-like, 40+ characters in practice.
_TOKEN_BODY = r"[A-Za-z0-9_\-.+/=]{20,}"

_JSON_KEYS = ("resume", "authToken", "auth_token", "token", "X-Auth-Token", "x-auth-token")
_QUERY_KEYS = ("authToken", "auth_token", "rc_token", "token", "X-Auth-Token", "x-auth-token")

PATTERNS: List[str] = (
    [rf'"{key}"\s*:\s*"{_TOKEN_BODY}' for key in _JSON_KEYS]
    + [rf"{key}={_TOKEN_BODY}" for key in _QUERY_KEYS]
)


def register(ctx) -> int:
    """Register the patterns with Hermes; the number it accepted (0 if it cannot)."""
    hook = getattr(ctx, "register_redaction_patterns", None)
    if not callable(hook):
        logger.info("rocketchat: this Hermes cannot register redaction patterns (needs 0.22.5+); "
                    "tokens in JSON bodies and query strings are not masked in its logs")
        return 0
    try:
        count = int(hook(list(PATTERNS)) or 0)
    except Exception as exc:  # a broken hook must never block plugin load
        logger.warning("rocketchat: registering redaction patterns failed: %s", exc)
        return 0
    if count < len(PATTERNS):
        logger.debug("rocketchat: Hermes accepted %d of %d redaction patterns", count, len(PATTERNS))
    return count
