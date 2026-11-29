"""Managed, hot-reloaded user allowlist for the Rocket.Chat gateway plugin.

When ``ROCKETCHAT_ALLOWLIST_FILE`` is set, the adapter enforces this allowlist
itself, dropping messages from non-allowlisted senders BEFORE they reach the
agent — a *hard gate*: no model tokens are spent and untrusted users never reach
the model (no prompt-injection surface). The file is re-read when it changes
(mtime-cached), so adds/removes take effect on the next message with **no gateway
restart**.

This module is intentionally self-contained. The management CLI
(``scripts/rc-allowlist.py``) manipulates the same on-disk format directly and
does **not** import this module, so it runs regardless of plugin import paths.
The file FORMAT is the contract:

    allowlist file (JSON):
        {"version": 1, "allow": [
            {"user": "alice", "id": "abc123", "added_by": "admin",
             "reason": "design team", "ts": "2026-06-30T16:00:00Z"}
        ]}

    audit log (JSON lines, append-only):
        {"ts": "...", "event": "add"|"remove", "user": "...", "actor": "...", "reason": "..."}
        {"ts": "...", "event": "blocked", "user": "...", "id": "...", "rid": "...", "preview": "..."}

A sender is allowed iff their Rocket.Chat user ``id`` (uuid) appears in
``allow``; the ``user`` (username) field is a human-readable LABEL only and is
NOT matched on — usernames are mutable and can be freed/re-registered, so
matching on them would be an impersonation vector. The uuid is the sole match
authority. When the file is set but missing / unreadable / empty / corrupt, the
gate is **fail-closed** (deny all) — activating the gate means you must seed it
(at least the owner). Telegram (the owner control channel) is a separate platform
and is unaffected, so the owner always retains a way in.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional, Set

logger = logging.getLogger(__name__)

_BLOCK_LOG_INTERVAL = 600  # seconds between logged "blocked" entries per sender
_BLOCK_LOG_MAX_KEYS = 2000  # cap the in-memory rate-limit table


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class RocketChatAllowlist:
    """Hot-reloaded user allowlist + blocked-attempt audit writer.

    Read path (``is_allowed``) is called once per inbound message, so it is
    cheap: a single ``stat`` for the mtime check, and a JSON parse only when the
    file actually changed.
    """

    def __init__(
        self,
        path: str,
        audit_path: Optional[str] = None,
        block_log_interval: int = _BLOCK_LOG_INTERVAL,
    ) -> None:
        self._path = os.path.expanduser(path)
        # Default the audit log next to the allowlist file when not given.
        self._audit_path = (
            os.path.expanduser(audit_path)
            if audit_path
            else os.path.splitext(self._path)[0] + "-audit.log"
        )
        self._block_log_interval = block_log_interval
        # Cache key for change detection. We key on a tuple derived from a single
        # os.stat() — (st_mtime_ns, st_size, st_ino) — rather than getmtime()
        # alone, so two atomic writes inside the same coarse-resolution second
        # (HFS+, some network/overlay filesystems) still trigger a reload: size
        # catches the common remove (file shrinks), st_mtime_ns gives ns
        # resolution where supported, st_ino catches the atomic-replace inode
        # swap. Sentinels: None (initial, never stat'd), -2 (missing/unreadable)
        # — neither of which a real os.stat tuple can equal.
        self._stat_key: object = None
        # The authoritative match key is the Rocket.Chat user _id (uuid).
        # Usernames are mutable / re-registerable, so they are stored only as a
        # readable label in the file and are NOT matched on (Q2 owner decision).
        self._ids: Set[str] = set()
        self._last_block_log: dict = {}  # sender-key -> monotonic ts (rate limit)

    @property
    def audit_path(self) -> str:
        return self._audit_path

    # ---- read path ------------------------------------------------------ #
    def _reload_if_changed(self) -> None:
        try:
            st = os.stat(self._path)
            stat_key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            # Missing / unreadable -> fail-closed (empty set). Sentinel key
            # avoids re-statting churn while still re-trying on appearance.
            if self._stat_key != -2:
                logger.warning(
                    "rocketchat allowlist: file not readable (%s) — denying all "
                    "until it is restored (fail-closed)",
                    self._path,
                )
                self._stat_key = -2
                self._ids = set()
            return
        if stat_key == self._stat_key:
            return
        ids: Set[str] = set()
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for entry in (data.get("allow") or []) if isinstance(data, dict) else []:
                # Only the uuid (id) is a match key; username is a label.
                if isinstance(entry, dict) and entry.get("id"):
                    ids.add(str(entry["id"]))
        except Exception:
            # Corrupt JSON -> fail-closed; record this stat key so we do not spin
            # on it, but recover automatically once the file changes again.
            logger.warning(
                "rocketchat allowlist: %s is unparseable — denying all "
                "(fail-closed) until fixed",
                self._path,
                exc_info=True,
            )
            self._stat_key = stat_key
            self._ids = set()
            return
        self._stat_key = stat_key
        self._ids = ids
        logger.info(
            "rocketchat allowlist: loaded %d id%s",
            len(ids),
            "" if len(ids) == 1 else "s",
        )

    def is_allowed(self, uid: Optional[str], username: Optional[str] = None) -> bool:
        """Allow iff the sender's Rocket.Chat user _id (uuid) is in the list.

        ``username`` is accepted for call-site compatibility but is intentionally
        NOT a match key: usernames are mutable / re-registerable, so matching on
        them would be an impersonation vector. The uuid is the sole authority.
        """
        self._reload_if_changed()
        return bool(uid and str(uid) in self._ids)

    # ---- audit path ----------------------------------------------------- #
    def audit_blocked(self, u: Optional[dict], rid: str, text: str, is_dm: bool) -> None:
        """Append a rate-limited 'blocked' record (the proposal/audit queue).

        Rate-limited per sender so a hammering blocked user cannot flood the
        log. Never raises — auditing must not break message handling.
        """
        u = u or {}
        key = str(u.get("_id") or u.get("username") or "?")
        now = time.monotonic()
        last = self._last_block_log.get(key)
        # ``last is None``, not a 0.0 default: monotonic time is small right
        # after boot, and ``now - 0.0`` would rate-limit the first record.
        if last is not None and now - last < self._block_log_interval:
            return
        if len(self._last_block_log) > _BLOCK_LOG_MAX_KEYS:
            self._last_block_log.clear()
        self._last_block_log[key] = now
        self._append_audit(
            {
                "ts": _utc_now(),
                "event": "blocked",
                "user": u.get("username"),
                "id": u.get("_id"),
                "rid": rid,
                "kind": "dm" if is_dm else "channel",
                "preview": (text or "")[:120],
            }
        )

    def _append_audit(self, rec: dict) -> None:
        try:
            parent = os.path.dirname(self._audit_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self._audit_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:  # pragma: no cover - auditing is best-effort
            logger.debug("rocketchat allowlist: could not write audit record", exc_info=True)


class DenyAllAllowlist:
    """Fail-closed sentinel: denies every sender, allows no message through.

    Installed when the operator explicitly set ``ROCKETCHAT_ALLOWLIST_FILE``
    (opting into the hard gate) but the real allowlist could not be constructed.
    The promised security posture is "fail closed", so instead of reverting to a
    different (env-based) governance path we deny everything — the gate stays ON
    and loudly broken rather than silently looser.
    """

    audit_path = ""

    def is_allowed(self, uid: Optional[str], username: Optional[str]) -> bool:
        return False

    def audit_blocked(self, u: Optional[dict], rid: str, text: str, is_dm: bool) -> None:
        # No durable audit target available; best-effort log only.
        logger.debug("rocketchat allowlist: deny-all sentinel blocked a sender")
