"""Pure inbound filters: republished-document detection and replay dedup.

Rocket.Chat re-broadcasts the *whole* message document on
``stream-room-messages`` after every mutation: a thread reply bumps the root's
``tcount``/``tlm``/``replies``, a reaction rewrites ``reactions``, a pin sets
``pinned``/``pinnedAt``, a star sets ``starred``, an edit sets ``editedAt``. The
re-broadcast frame is shaped exactly like a fresh post, and it reaches
``__my_messages__`` too. Without a guard, a reply in an old thread — or a
reaction on an old message that mentioned the bot — makes the bot answer that
old message again, and after a gateway restart the in-memory dedup cannot help.

``is_mutation_republish`` checks the structural markers first (none of them
exist on a fresh insert) and the server-side ``_updatedAt - ts`` distance second.
``TTLDedup`` is the second line of defence for frames without usable markers.

Diagnosis and marker set credited to the HalfbitStudio/hermes-plugin-rocketchat
v1.5.0 audit (production capture by @immodigit), MIT licensed.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable, Optional

# Fields that only appear on a document that changed after it was inserted.
_REPUBLISH_MARKERS = ("editedAt", "tcount", "tlm", "replies", "pinnedAt", "pinnedBy", "starred")

# A fresh insert's ``_updatedAt`` equals its ``ts`` within seconds (the server
# resets client timestamps that drift more than ten seconds). Anything older than
# this is a mutation of an existing message.
REPUBLISH_TOLERANCE_SECONDS = 60.0

DEDUP_TTL_SECONDS = 6 * 60 * 60.0
DEDUP_MAX_ENTRIES = 20_000


def parse_rc_timestamp(value: Any) -> Optional[float]:
    """Epoch seconds from a DDP ``{"$date": ms}``, an epoch number (ms or s), or ISO text."""
    if isinstance(value, dict):
        value = value.get("$date")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        # DDP dates are epoch milliseconds; tolerate seconds.
        return float(value) / 1000.0 if value > 10_000_000_000 else float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def _marker_set(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, (list, dict, str)) and not value:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
        return False
    return True


def is_mutation_republish(msg: Any) -> bool:
    """True when ``msg`` is a re-broadcast of an existing message, not a new post.

    Frames without usable timestamps are treated as new; the dedup cache covers them.
    """
    if not isinstance(msg, dict):
        return False
    if any(_marker_set(msg.get(field)) for field in _REPUBLISH_MARKERS):
        return True
    if msg.get("pinned") is True:
        return True
    reactions = msg.get("reactions")
    if isinstance(reactions, dict) and reactions:
        return True
    posted = parse_rc_timestamp(msg.get("ts"))
    updated = parse_rc_timestamp(msg.get("_updatedAt"))
    if posted is None or updated is None:
        return False
    return (updated - posted) > REPUBLISH_TOLERANCE_SECONDS


class TTLDedup:
    """Record-and-check set of message ids with a time and size bound.

    ``seen(id)`` returns True if ``id`` was recorded within the TTL, and records
    it otherwise. Oldest entries are evicted first when the cap is reached.
    """

    def __init__(
        self,
        ttl_seconds: float = DEDUP_TTL_SECONDS,
        max_entries: int = DEDUP_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._max = int(max_entries)
        self._clock = clock
        self._entries: "OrderedDict[str, float]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: str) -> bool:
        stamp = self._entries.get(key)
        return stamp is not None and (self._clock() - stamp) < self._ttl

    def seen(self, key: str) -> bool:
        now = self._clock()
        stamp = self._entries.get(key)
        if stamp is not None and (now - stamp) < self._ttl:
            return True
        self._entries.pop(key, None)
        self._entries[key] = now
        # Expire from the front (oldest) while stale, then enforce the cap.
        while self._entries:
            oldest_key, oldest_stamp = next(iter(self._entries.items()))
            if (now - oldest_stamp) < self._ttl and len(self._entries) <= self._max:
                break
            self._entries.popitem(last=False)
        return False
