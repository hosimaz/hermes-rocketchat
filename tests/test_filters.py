"""Republished-document detection and the TTL replay dedup (filters.py)."""
from __future__ import annotations

import pytest

from plugins.rocketchat.filters import (
    REPUBLISH_TOLERANCE_SECONDS,
    TTLDedup,
    is_mutation_republish,
    parse_rc_timestamp,
)

T0 = 1_727_700_000_000  # epoch ms


def _fresh(**extra):
    msg = {"_id": "M1", "rid": "R1", "msg": "hi", "ts": {"$date": T0}, "_updatedAt": {"$date": T0 + 400}}
    msg.update(extra)
    return msg


def test_fresh_insert_is_not_a_republish():
    assert is_mutation_republish(_fresh()) is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("editedAt", {"$date": T0 + 5000}),
        ("tcount", 3),                     # a thread reply bumped the root
        ("tlm", {"$date": T0 + 9000}),
        ("replies", ["U2"]),
        ("pinnedAt", {"$date": T0 + 9000}),
        ("pinnedBy", {"_id": "U2"}),
        ("starred", [{"_id": "U2"}]),
        ("pinned", True),
        ("reactions", {":eyes:": {"usernames": ["agent-1"]}}),
    ],
)
def test_structural_markers_flag_a_republish(field, value):
    assert is_mutation_republish(_fresh(**{field: value})) is True


@pytest.mark.parametrize("field,value", [("tcount", 0), ("replies", []), ("starred", []), ("pinned", False), ("reactions", {})])
def test_empty_markers_do_not(field, value):
    assert is_mutation_republish(_fresh(**{field: value})) is False


def test_old_document_updated_later_is_a_republish():
    late = T0 + int((REPUBLISH_TOLERANCE_SECONDS + 5) * 1000)
    assert is_mutation_republish(_fresh(_updatedAt={"$date": late})) is True


def test_iso_timestamps_are_understood():
    msg = _fresh(ts="2026-09-30T10:00:00.000Z", _updatedAt="2026-09-30T10:05:00.000Z")
    assert is_mutation_republish(msg) is True
    msg = _fresh(ts="2026-09-30T10:00:00.000Z", _updatedAt="2026-09-30T10:00:01.000Z")
    assert is_mutation_republish(msg) is False


def test_missing_timestamps_fall_through_to_dedup():
    msg = {"_id": "M1", "rid": "R1", "msg": "hi"}
    assert is_mutation_republish(msg) is False
    assert is_mutation_republish("not a dict") is False


def test_parse_timestamp_forms():
    assert parse_rc_timestamp({"$date": T0}) == pytest.approx(T0 / 1000)
    assert parse_rc_timestamp(T0 / 1000) == pytest.approx(T0 / 1000)
    assert parse_rc_timestamp("garbage") is None
    assert parse_rc_timestamp(True) is None


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_dedup_records_and_detects():
    d = TTLDedup(ttl_seconds=60, max_entries=10, clock=_Clock())
    assert d.seen("a") is False
    assert d.seen("a") is True
    assert "a" in d


def test_dedup_forgets_after_ttl():
    clock = _Clock()
    d = TTLDedup(ttl_seconds=60, max_entries=10, clock=clock)
    d.seen("a")
    clock.now += 61
    assert d.seen("a") is False  # expired, recorded again
    assert d.seen("a") is True


def test_dedup_evicts_oldest_past_the_cap():
    d = TTLDedup(ttl_seconds=3600, max_entries=3, clock=_Clock())
    for key in "abcd":
        d.seen(key)
    assert len(d) == 3
    assert "a" not in d
    assert "d" in d


def test_ddp_layer_drops_a_republished_thread_root(run_async, make_ddp):
    """After a restart the dedup is empty; a reply in an old thread re-sends its
    root (with tcount) — that must not start a new turn."""
    ddp = make_ddp()
    root = _fresh(u={"_id": "U1", "username": "alice"}, tcount=4, tlm={"$date": T0 + 90_000})
    run_async(ddp._classify_and_dispatch(root))
    run_async(ddp.drain())
    assert ddp._test_received == []


def test_ddp_layer_drops_a_reaction_republish(run_async, make_ddp):
    ddp = make_ddp()
    msg = _fresh(u={"_id": "U1", "username": "alice"}, reactions={":eyes:": {"usernames": ["agent-1"]}})
    run_async(ddp._classify_and_dispatch(msg))
    run_async(ddp.drain())
    assert ddp._test_received == []
