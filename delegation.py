"""Loop-safe agent-to-agent delegation and bot-sender detection.

Two agents that answer each other's plain messages loop forever. Delegation
breaks the loop with a tiny envelope protocol carried in DMs:

* the delegating agent sends ``[hermes-delegation:v1:task:<id>]\\n<task>``;
* the receiving adapter strips the envelope, runs the task as one turn with
  gateway control disabled (a peer may request work, never ``/restart``,
  ``/update``, ``/model`` …), and wraps every reply in that DM as
  ``[hermes-delegation:v1:result:<id>]\\n<reply>``;
* a ``result`` envelope never starts a turn, so the exchange terminates.

The wire format is identical to HalfbitStudio/hermes-plugin-rocketchat (MIT),
so agents running either plugin can delegate to each other. Envelopes are
honoured only in DMs; in channels they are ordinary text.

Results come home: the delegating side records each task it sends
(``LEDGER``). A result envelope whose id is in the ledger AND that arrives in
the very DM the task went to is posted back into the conversation where the
delegation was requested — no one has to read the bots' DM, and nobody but
the operator can.
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple

_ENVELOPE_RE = re.compile(r"\A\[hermes-delegation:v1:(task|result):([0-9a-f]{32})\](?:\r?\n)?")
_ID_RE = re.compile(r"[0-9a-f]{32}")

TASK = "task"
RESULT = "result"


def new_delegation_id() -> str:
    return secrets.token_hex(16)


def build_envelope(kind: str, delegation_id: str, text: str) -> str:
    if kind not in (TASK, RESULT):
        raise ValueError("invalid delegation kind")
    if not _ID_RE.fullmatch(delegation_id or ""):
        raise ValueError("invalid delegation id")
    return f"[hermes-delegation:v1:{kind}:{delegation_id}]\n{text}"


def parse_envelope(text: Any) -> Tuple[Optional[str], Optional[str], str]:
    """``(kind, id, body)``; ordinary text yields ``(None, None, text)``."""
    if not isinstance(text, str):
        return None, None, ""
    match = _ENVELOPE_RE.match(text)
    if match is None:
        return None, None, text
    return match.group(1), match.group(2), text[match.end():]


def is_bot_sender(msg: dict, peers: Iterable[str] = ()) -> bool:
    """Whether a message comes from an automated sender.

    Rocket.Chat marks integration/app messages with ``bot`` (``true`` or
    ``{"i": integrationId}``) and webhook posts with ``alias``; message
    documents rarely carry the sender's roles, so another *bot user* (e.g. a
    second Hermes agent) is only recognisable when listed in
    ``ROCKETCHAT_BOT_PEERS`` by username or user id.
    """
    if not isinstance(msg, dict):
        return False
    if msg.get("bot") or msg.get("webhook") or msg.get("alias"):
        return True
    sender = msg.get("u") if isinstance(msg.get("u"), dict) else {}
    kind = sender.get("type")
    if isinstance(kind, str) and kind.casefold() in {"bot", "app"}:
        return True
    roles = sender.get("roles")
    if isinstance(roles, (list, tuple)) and any(
        isinstance(role, str) and role.casefold() == "bot" for role in roles
    ):
        return True
    sender_id = sender.get("_id")
    username = sender.get("username")
    folded = username.casefold() if isinstance(username, str) else ""
    for peer in peers:
        peer = str(peer).strip()
        if not peer:
            continue
        if peer == sender_id or peer.lstrip("@").casefold() == folded:
            return True
    return False


@dataclass(frozen=True)
class Delegation:
    """A task this process sent, and where its result should go."""

    dm_room: str
    peer: str
    origin_room: str = ""
    origin_thread: str = ""
    created: float = 0.0
    # Where the task was copied for people to follow (ROCKETCHAT_DELEGATION_LOG_CHANNEL):
    # the log room and the log message that roots this delegation's thread.
    log_room: str = ""
    log_thread: str = ""


class DelegationLedger:
    """Delegations started by this process (thread-safe, bounded, expiring).

    Written by the tool (agent thread), read by the adapter (event loop).
    In memory only: after a restart, results of older tasks stay in the DM.
    """

    def __init__(self, ttl_seconds: float = 24 * 3600.0, max_entries: int = 1000) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._entries: "OrderedDict[str, Delegation]" = OrderedDict()
        self._lock = threading.Lock()

    def record(self, delegation_id: str, *, dm_room: str, peer: str,
               origin_room: str = "", origin_thread: str = "",
               log_room: str = "", log_thread: str = "") -> None:
        entry = Delegation(dm_room, peer, origin_room, origin_thread, time.monotonic(), log_room, log_thread)
        with self._lock:
            self._entries[delegation_id] = entry
            self._entries.move_to_end(delegation_id)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def lookup(self, delegation_id: Optional[str], dm_room: str) -> Optional[Delegation]:
        """The delegation, only if it is live and ``dm_room`` is where its task went."""
        if not delegation_id:
            return None
        with self._lock:
            entry = self._entries.get(delegation_id)
            if entry is None:
                return None
            if time.monotonic() - entry.created > self._ttl:
                self._entries.pop(delegation_id, None)
                return None
        return entry if entry.dm_room == dm_room else None


LEDGER = DelegationLedger()
