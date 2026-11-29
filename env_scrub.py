"""Keep the bot's Rocket.Chat credentials out of the agent's shell.

Hermes scrubs its built-in platform tokens (``TELEGRAM_BOT_TOKEN``,
``SLACK_BOT_TOKEN``, …) from every process the agent spawns, so a prompt-
injected ``env`` or ``curl`` cannot act as the bot. Plugin platforms get no
such hook, so without this module ``ROCKETCHAT_AUTH_TOKEN`` sits in every
terminal child. The agent does not need it there: the plugin's own tools
(``tools.py``) call Rocket.Chat in-process.

We add our secret names to the same two module-level sets Hermes consults at
spawn time:

* ``_HERMES_PROVIDER_ENV_BLOCKLIST`` — terminal / background / script children;
* ``_ALWAYS_STRIP_KEYS`` — every spawn, including credential-inheriting CLIs.

They live in ``tools.environments.local_env_policy`` (v2026.9.x) or
``tools.environments.local`` (v2026.8.x); both are rebound so either layout is
covered. Anything unexpected — a missing module, a changed type — is a silent
no-op, never an import failure. Set ``ROCKETCHAT_SCRUB_SHELL_ENV=false`` to
opt out (e.g. an operator script that really needs the token in a child).

This is defence in depth, not isolation: the agent's shell runs as the same OS
user as the gateway and can still read the files the token is loaded from.
"""
from __future__ import annotations

import importlib
import logging
import sys

from .settings import get_bool

logger = logging.getLogger(__name__)

SECRET_ENV_KEYS = frozenset({"ROCKETCHAT_AUTH_TOKEN", "ROCKETCHAT_TOKEN", "ROCKETCHAT_PASSWORD"})

_MODULES = ("tools.environments.local_env_policy", "tools.environments.local")
_SETS = ("_HERMES_PROVIDER_ENV_BLOCKLIST", "_ALWAYS_STRIP_KEYS")


def install() -> bool:
    """Extend Hermes' spawn-time scrub sets with our secrets. Idempotent.

    Returns True when at least one scrub set now covers every secret name.
    """
    if not get_bool(None, None, "ROCKETCHAT_SCRUB_SHELL_ENV", True):
        return False
    covered = False
    for module_name in _MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except Exception:
                continue
        for attr in _SETS:
            current = getattr(module, attr, None)
            if not isinstance(current, (frozenset, set)):
                continue
            if not SECRET_ENV_KEYS <= current:
                setattr(module, attr, frozenset(current) | SECRET_ENV_KEYS)
            covered = True
    return covered


try:
    if install():
        logger.debug("rocketchat: bot credentials added to the shell env scrub")
except Exception as exc:  # pragma: no cover - defensive
    logger.debug("rocketchat: could not extend the shell env scrub (%s)", exc)
