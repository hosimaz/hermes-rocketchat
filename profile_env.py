"""Resolve a Rocket.Chat setting or credential for the ACTIVE Hermes profile.

Several agents can share one host as Hermes profiles, each with its own
``HERMES_HOME`` holding its own ``config.yaml``, ``.env`` and bot identity, all
served by one multiplexed gateway process. ``os.getenv`` is process-wide, so it
can never be the source of a bot's identity.

**Credentials** (``CREDENTIALS``: the token, its alias, the password and the
paired user id) come only from the profile itself, the same rule the other
plugins of this set follow:

1. **The secret scope Hermes bound for this turn or adapter**, when there is
   one. It is the whole answer: a miss yields nothing.
2. **With no scope bound, a scope built from the profile's own home**: its
   ``.env``, its secret sources and administrator-managed values
   (``build_profile_secret_scope``). On a multiplexed gateway the home is the
   one Hermes named for this context; a context Hermes bound to no profile gets
   nothing, except a launch-profile body Hermes itself marks, which reads the
   launch profile's own mapping.

The process environment is never consulted for a credential. A token that sits
only in a systemd ``Environment=`` line, an ``op run`` wrapper or a shell
export is ignored, with one warning naming the variable. (Hermes itself puts
the launch environment into the scope it binds for the *launch* profile of a
multiplexed gateway; that is Hermes' ruling about whose environment it is, and
rung 1 honours it.)

**Ordinary settings** (URL, gating policy, paths, ...) keep one more rung: the
process environment, after the profile. ``config.yaml`` values are bridged
there for the agent tools (``settings.export_to_env``), and a non-secret
setting shared by a single-profile process is harmless.

Resolution only ever READS. A profile's token is never written into
``os.environ``, so it is never inherited by another profile's subprocesses and
the ``env_scrub`` spawn-time stripping is not weakened.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = ["resolve", "profile_scoped", "invalidate_cache", "CREDENTIALS", "ignored_env_credentials"]

# The bot's identity. Never read from the process environment.
CREDENTIALS: FrozenSet[str] = frozenset(
    {"ROCKETCHAT_AUTH_TOKEN", "ROCKETCHAT_TOKEN", "ROCKETCHAT_PASSWORD", "ROCKETCHAT_USER_ID"}
)


# --------------------------------------------------------------------------- #
# Ordinary settings — the scope Hermes bound, with Hermes' own fallback
# --------------------------------------------------------------------------- #
def _scoped(name: str) -> Tuple[Optional[str], bool]:
    """``(value, authoritative)``. When authoritative the caller must not fall through."""
    try:
        from agent.secret_scope import current_secret_scope
    except Exception:  # no secret-scope machinery (older runtime / standalone)
        return None, False

    try:
        installed = current_secret_scope() is not None
    except Exception:  # pragma: no cover - defensive
        installed = False

    # The runtime's own wrapper already encodes the default-profile carve-out.
    try:
        from gateway.platforms._shared import get_scoped_secret

        value = get_scoped_secret(name, None)
        return (None if value is None else str(value)), installed
    except Exception:
        pass

    try:
        from agent.secret_scope import UnscopedSecretError, get_secret
    except Exception:  # pragma: no cover - defensive
        return None, False

    try:
        value = get_secret(name, None)
    except UnscopedSecretError:
        # The default profile constructs unscoped under multiplexing; there
        # os.environ is its own value, so let rung 3 answer.
        return None, False
    except Exception:  # pragma: no cover - defensive
        return None, False
    return (None if value is None else str(value)), installed


# --------------------------------------------------------------------------- #
# The profile's own values, when Hermes bound no scope
# --------------------------------------------------------------------------- #
_CACHE: Dict[str, Tuple[int, int, float, Dict[str, str]]] = {}
_CACHE_TTL = 60.0  # seconds; secret sources can change without ``.env`` changing
_WARNED: set = set()


def invalidate_cache() -> None:
    """Drop the cached profile values (tests; a hot credential rotation)."""
    _CACHE.clear()
    _WARNED.clear()


def _hermes_home() -> Optional[Path]:
    """The ACTIVE profile's home.

    ``get_hermes_home()`` honours the per-turn override the multiplexer sets,
    so it beats reading ``HERMES_HOME`` from ``os.environ`` (which names the
    launching profile, not the served one).
    """
    try:
        from hermes_constants import get_hermes_home

        home = get_hermes_home()
        if home:
            return Path(home)
    except Exception:
        pass
    raw = (os.environ.get("HERMES_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    default = Path.home() / ".hermes"
    return default if default.is_dir() else None


def _credential_home() -> Optional[Path]:
    """The home whose own values may answer for a credential with no scope bound.

    On a multiplexed gateway only a home Hermes named for this context counts:
    "no override" there means "bound to no profile", and the process home is
    not this context's to borrow.
    """
    try:
        from agent.secret_scope import is_multiplex_active

        multiplexed = bool(is_multiplex_active())
    except Exception:
        multiplexed = False
    if multiplexed:
        try:
            from hermes_constants import get_hermes_home_override

            home = get_hermes_home_override()
        except Exception:
            home = None
        return Path(home) if home else None
    return _hermes_home()


def _parse(text: str) -> Dict[str, str]:
    """``KEY=value`` lines, ``export`` prefix allowed, surrounding quotes stripped.

    Only used outside Hermes (tests, standalone). Inline ``#`` is NOT treated
    as a comment: it is legal inside a PAT.
    """
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        out[key] = value
    return out


def _own_values(home: Optional[Path]) -> Dict[str, str]:
    """``home``'s own values: Hermes' profile secret scope (``.env``, secret
    sources, managed values), cached on the ``.env`` file's identity and a short
    time limit. Outside Hermes, the ``.env`` file alone."""
    if home is None:
        return {}
    path = Path(home) / ".env"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (-1, -1)

    key = str(home)
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached is not None and cached[:2] == stamp and now - cached[2] < _CACHE_TTL:
        return cached[3]

    data: Optional[Dict[str, str]] = None
    try:
        from agent.secret_scope import build_profile_secret_scope

        data = {str(k): str(v) for k, v in dict(build_profile_secret_scope(Path(home)) or {}).items()
                if v is not None}
    except ImportError:
        data = None  # not inside Hermes
    except Exception:
        logger.debug("rocketchat: could not build the profile's secret scope", exc_info=True)
        data = None
    if data is None:
        try:
            data = _parse(path.read_text(encoding="utf-8-sig")) if stamp != (-1, -1) else {}
        except Exception:  # pragma: no cover - unreadable file
            logger.debug("rocketchat: could not read %s", path, exc_info=True)
            data = {}

    _CACHE[key] = (stamp[0], stamp[1], now, data)
    return data


def _bound_scope():
    """The mapping Hermes bound for this context, or None."""
    try:
        from agent.secret_scope import current_secret_scope

        return current_secret_scope()
    except Exception:
        return None


def _launch_body(name: str) -> Optional[str]:
    """Hermes' own answer for an unbound context on a multiplexed gateway.

    ``get_secret`` there reads the launch profile's mapping inside a body Hermes
    marked as the launch profile's, and raises otherwise. It never reads
    ``os.environ`` for a profile secret on that path.
    """
    try:
        from agent.secret_scope import get_secret

        value = get_secret(name, None)
    except Exception:
        return None
    return None if value is None else str(value)


def _credential(name: str) -> Optional[str]:
    scope = _bound_scope()
    if scope is not None:
        value = scope.get(name)
    else:
        home = _credential_home()
        if home is not None:
            value = _own_values(home).get(name)
            if not value and os.environ.get(name) and name not in _WARNED:
                _WARNED.add(name)
                logger.warning(
                    "rocketchat: %s is set in the process environment but not in this profile "
                    "(%s). It is ignored: a bot's credentials are read only from its own profile. "
                    "Move it into the profile's .env or a secret source.",
                    name, home,
                )
        else:
            value = _launch_body(name)
    value = None if value is None else str(value).strip()
    return value or None


def ignored_env_credentials() -> List[str]:
    """Credential names present in the process environment but not in the profile.

    For status output: these are being ignored. Names only, never values.
    """
    return sorted(n for n in CREDENTIALS if os.environ.get(n) and not _credential(n))


# --------------------------------------------------------------------------- #
# Public
# --------------------------------------------------------------------------- #
def resolve(name: str) -> Optional[str]:
    """The active profile's value for ``name``, or None when nothing defines it."""
    if not name:
        return None
    if name in CREDENTIALS:
        return _credential(name)

    value, authoritative = _scoped(name)
    if authoritative:
        return value  # the scope is the whole answer; no ambient fallthrough
    if value is not None:
        return value

    from_profile = _own_values(_hermes_home()).get(name)
    if from_profile is not None:
        return from_profile

    return os.environ.get(name)


def profile_scoped() -> bool:
    """True inside a MULTIPLEXED secondary profile's scope.

    The guard for "must not mutate process-global state": ``os.environ`` writes
    are first-writer-wins, so a write made while serving one profile would pin
    that profile's setting for every other profile the process serves. The
    default profile runs unscoped even under multiplexing and keeps the legacy
    behaviour.
    """
    try:
        from agent.secret_scope import current_secret_scope, is_multiplex_active

        return bool(is_multiplex_active() and current_secret_scope() is not None)
    except Exception:
        return False
