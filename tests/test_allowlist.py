"""Tests for the hot-reloaded Rocket.Chat user allowlist.

Pure-Python: the module under test has no gateway imports, so we import it
directly and exercise it against tmp_path files. No network, no stubs.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

# conftest.py binds this checkout as ``plugins.rocketchat``.
from plugins.rocketchat.allowlist import DenyAllAllowlist, RocketChatAllowlist  # noqa: E402


# ---- helpers ---------------------------------------------------------- #
def _write_allow(path, entries):
    """Write an allowlist file with the given ``allow`` entries (list of dicts)."""
    path.write_text(
        json.dumps({"version": 1, "allow": entries}), encoding="utf-8"
    )


def _bump_mtime(path, seconds=2.0):
    """Force a strictly-newer mtime so the mtime-based reload triggers."""
    st = os.stat(str(path))
    os.utime(str(path), (st.st_atime + seconds, st.st_mtime + seconds))


def _read_audit_lines(path):
    if not os.path.exists(str(path)):
        return []
    with open(str(path), "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# ---- is_allowed ------------------------------------------------------- #
def test_is_allowed_matches_by_id(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [{"id": "abc123", "user": "alice"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("abc123", None) is True


def test_username_is_not_a_match_key(tmp_path):
    # The username is a LABEL only; matching is by uuid (id). Presenting the
    # right username but no/wrong id must NOT be allowed (impersonation guard).
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "Alice", "id": "abc123"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("abc123", None) is True       # right id -> allowed
    assert al.is_allowed(None, "alice") is False        # right name, no id -> denied
    assert al.is_allowed("other", "alice") is False     # right name, wrong id -> denied


def test_idless_entry_is_never_matched(tmp_path):
    # An allow entry carrying only a username (no id) grants access to no one.
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "alice"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed(None, "alice") is False
    assert al.is_allowed("", "alice") is False


def test_is_allowed_denies_unknown(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "alice", "id": "abc123"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("nope", "stranger") is False


def test_is_allowed_denies_when_id_none(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "alice", "id": "abc123"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed(None, None) is False
    assert al.is_allowed(None, "alice") is False


# ---- hot reload ------------------------------------------------------- #
def test_hot_reload_picks_up_new_entry_without_reconstruction(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "alice", "id": "a1"}])
    al = RocketChatAllowlist(str(f))

    assert al.is_allowed("a1", None) is True
    assert al.is_allowed("b2", None) is False

    # Rewrite with bob added; ensure mtime advances so the reload fires.
    _write_allow(f, [{"user": "alice", "id": "a1"}, {"user": "bob", "id": "b2"}])
    _bump_mtime(f)

    # Same object — proves the mtime-based reload, not a fresh construction.
    assert al.is_allowed("b2", None) is True
    assert al.is_allowed("a1", None) is True


# ---- fail-closed ------------------------------------------------------ #
def test_fail_closed_when_file_missing(tmp_path):
    f = tmp_path / "does-not-exist.json"
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("anyone", "anyone") is False
    assert al.is_allowed(None, None) is False


def test_fail_closed_when_allow_list_empty(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("abc123", "alice") is False


def test_fail_closed_on_corrupt_json_does_not_raise(tmp_path):
    f = tmp_path / "allow.json"
    f.write_text("{ this is not valid json ", encoding="utf-8")
    al = RocketChatAllowlist(str(f))
    # Must deny and must not raise.
    assert al.is_allowed("abc123", "alice") is False


def test_recovers_from_corrupt_to_valid_on_reload(tmp_path):
    f = tmp_path / "allow.json"
    f.write_text("{ broken", encoding="utf-8")
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("a1", None) is False

    _write_allow(f, [{"user": "alice", "id": "a1"}])
    _bump_mtime(f)
    assert al.is_allowed("a1", None) is True


# ---- coarse-mtime change detection (size/inode based) ----------------- #
def test_reload_detects_remove_when_mtime_unchanged(tmp_path):
    """A remove that shrinks the file must be picked up even if the mtime does
    not advance (coarse-resolution filesystems)."""
    f = tmp_path / "allow.json"
    _write_allow(f, [{"user": "alice", "id": "a1"}, {"user": "bob", "id": "b2"}])
    al = RocketChatAllowlist(str(f))
    assert al.is_allowed("b2", None) is True

    st = os.stat(str(f))
    # Rewrite with bob removed (file shrinks), then pin the mtime back to the
    # original value to simulate a same-second second write.
    _write_allow(f, [{"user": "alice", "id": "a1"}])
    os.utime(str(f), ns=(st.st_atime_ns, st.st_mtime_ns))

    # mtime is identical, but size changed -> reload fires, bob is now denied.
    assert os.stat(str(f)).st_mtime_ns == st.st_mtime_ns
    assert al.is_allowed("b2", None) is False
    assert al.is_allowed("a1", None) is True


# ---- deny-all sentinel (fail-closed on init failure) ------------------ #
def test_deny_all_sentinel_denies_everything():
    al = DenyAllAllowlist()
    assert al.is_allowed("anyone", "anyone") is False
    assert al.is_allowed(None, None) is False
    # audit_blocked must not raise.
    assert al.audit_blocked({"_id": "u", "username": "x"}, "r", "t", True) is None


# ---- audit_blocked ---------------------------------------------------- #
def test_audit_blocked_writes_record_shape(tmp_path):
    f = tmp_path / "allow.json"
    audit = tmp_path / "audit.log"
    _write_allow(f, [{"user": "alice", "id": "a1"}])
    al = RocketChatAllowlist(str(f), audit_path=str(audit))

    u = {"_id": "u-99", "username": "mallory"}
    al.audit_blocked(u, rid="room-1", text="hello there", is_dm=True)

    lines = _read_audit_lines(audit)
    assert len(lines) == 1
    rec = lines[0]
    assert rec["event"] == "blocked"
    assert rec["user"] == "mallory"
    assert rec["id"] == "u-99"
    assert rec["rid"] == "room-1"
    assert rec["kind"] == "dm"
    assert rec["preview"] == "hello there"
    assert "ts" in rec and rec["ts"]


def test_audit_blocked_channel_kind(tmp_path):
    f = tmp_path / "allow.json"
    audit = tmp_path / "audit.log"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f), audit_path=str(audit))
    al.audit_blocked({"_id": "u1", "username": "x"}, "r1", "hi", is_dm=False)
    rec = _read_audit_lines(audit)[0]
    assert rec["kind"] == "channel"


def test_audit_blocked_preview_truncated_to_120(tmp_path):
    f = tmp_path / "allow.json"
    audit = tmp_path / "audit.log"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f), audit_path=str(audit))

    long_text = "x" * 500
    al.audit_blocked({"_id": "u1", "username": "spammer"}, "r1", long_text, is_dm=True)

    rec = _read_audit_lines(audit)[0]
    assert len(rec["preview"]) == 120
    assert rec["preview"] == "x" * 120


def test_audit_blocked_rate_limited_same_sender(tmp_path):
    f = tmp_path / "allow.json"
    audit = tmp_path / "audit.log"
    _write_allow(f, [])
    # Large interval so the second immediate call is rate-limited.
    al = RocketChatAllowlist(str(f), audit_path=str(audit), block_log_interval=600)

    u = {"_id": "u1", "username": "spammer"}
    al.audit_blocked(u, "r1", "first", is_dm=True)
    al.audit_blocked(u, "r1", "second", is_dm=True)  # should be dropped

    lines = _read_audit_lines(audit)
    assert len(lines) == 1
    assert lines[0]["preview"] == "first"


def test_audit_blocked_different_sender_not_rate_limited(tmp_path):
    f = tmp_path / "allow.json"
    audit = tmp_path / "audit.log"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f), audit_path=str(audit), block_log_interval=600)

    al.audit_blocked({"_id": "u1", "username": "alice"}, "r1", "from-alice", is_dm=True)
    al.audit_blocked({"_id": "u2", "username": "bob"}, "r1", "from-bob", is_dm=True)

    lines = _read_audit_lines(audit)
    assert len(lines) == 2
    previews = {ln["preview"] for ln in lines}
    assert previews == {"from-alice", "from-bob"}


# ---- audit path defaulting -------------------------------------------- #
def test_audit_path_defaults_next_to_allowlist(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f))  # no audit_path

    expected = str(tmp_path / "allow-audit.log")
    assert al.audit_path == expected

    al.audit_blocked({"_id": "u1", "username": "z"}, "r1", "hey", is_dm=True)
    assert os.path.exists(expected)
    rec = _read_audit_lines(expected)[0]
    assert rec["user"] == "z"


# ---- audit never raises ----------------------------------------------- #
def test_audit_blocked_does_not_raise_on_normal_path(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [])
    al = RocketChatAllowlist(str(f), audit_path=str(tmp_path / "audit.log"))
    # Should simply return None without raising.
    assert al.audit_blocked({"_id": "u1", "username": "z"}, "r1", "x", is_dm=True) is None


def test_audit_blocked_does_not_raise_when_dir_unwritable(tmp_path):
    f = tmp_path / "allow.json"
    _write_allow(f, [])
    # Point the audit log inside a read-only directory so the write fails.
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    audit = ro_dir / "sub" / "audit.log"  # makedirs under ro_dir will fail
    al = RocketChatAllowlist(str(f), audit_path=str(audit))

    os.chmod(str(ro_dir), 0o500)
    try:
        if os.access(str(ro_dir), os.W_OK):
            pytest.skip("cannot simulate unwritable dir (likely running as root)")
        # Must swallow the OSError and not raise.
        assert al.audit_blocked({"_id": "u1", "username": "z"}, "r1", "x", is_dm=True) is None
        assert not os.path.exists(str(audit))
    finally:
        os.chmod(str(ro_dir), 0o700)
