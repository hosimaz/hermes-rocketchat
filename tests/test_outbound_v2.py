"""Outbound behaviour added in v2: UTF-16 splitting, typing identity, progress reactions."""
from __future__ import annotations

import enum

import pytest

from plugins.rocketchat.adapter import RocketChatAdapter
from plugins.rocketchat.format import MAX_MESSAGE_LENGTH, utf16_len


class _REST:
    def __init__(self, settings_value=None):
        self.posts = []
        self.gets = []
        self._settings_value = settings_value

    async def post_raw(self, path, payload=None, **_kw):
        self.posts.append((path, payload))
        return 200, {"success": True, "message": {"_id": f"S{len(self.posts)}"}}

    async def get(self, path, params=None):
        self.gets.append((path, params))
        if path == "settings.public" and self._settings_value is not None:
            return {"settings": [{"_id": "UI_Use_Real_Name", "value": self._settings_value}]}
        return {}


class _DDP:
    def __init__(self):
        self.activity = []

    async def notify_activity(self, rid, name, activities, tmid=None):
        self.activity.append((rid, name, list(activities), tmid))


def _adapter(rc_config):
    a = RocketChatAdapter(rc_config)
    a._rest = _REST()
    a._ddp = _DDP()
    a._bot_username = "agent-1"
    return a


def test_message_length_is_measured_in_utf16(rc_config):
    a = _adapter(rc_config)
    assert a.message_len_fn("😀") == 2
    assert utf16_len("سلام") == 4  # Persian letters are one unit each


def test_emoji_heavy_reply_is_split_within_the_server_limit(run_async, rc_config):
    a = _adapter(rc_config)
    text = "😀" * 3000  # 3000 code points, 6000 UTF-16 units
    run_async(a.send("ROOM1", text))
    chunks = [p[1]["message"]["msg"] for p in a._rest.posts if p[0] == "chat.sendMessage"]
    assert len(chunks) >= 2
    assert all(utf16_len(c) <= MAX_MESSAGE_LENGTH for c in chunks)


def test_typing_indicator_targets_the_thread(run_async, rc_config):
    a = _adapter(rc_config)
    a._typing_name = "Agent-1"
    run_async(a.send_typing("ROOM1", {"thread_id": "ROOT1"}))
    run_async(a.stop_typing("ROOM1", {"thread_id": "ROOT1"}))
    assert a._ddp.activity == [
        ("ROOM1", "Agent-1", ["user-typing"], "ROOT1"),
        ("ROOM1", "Agent-1", [], "ROOT1"),
    ]


def test_typing_falls_back_to_username_and_flat_mode(run_async, rc_config):
    a = _adapter(rc_config)
    a._reply_mode = "flat"
    run_async(a.send_typing("ROOM1", {"thread_id": "ROOT1"}))
    assert a._ddp.activity == [("ROOM1", "agent-1", ["user-typing"], None)]


@pytest.mark.parametrize("real_name,expected", [(True, "Agent-1 Bot"), (False, "agent-1"), (None, "agent-1")])
def test_typing_identity_follows_ui_use_real_name(run_async, rc_config, real_name, expected):
    a = _adapter(rc_config)
    a._rest = _REST(settings_value=real_name)
    name = run_async(a._resolve_typing_name({"username": "agent-1", "name": "Agent-1 Bot"}))
    assert name == expected


class _Outcome(enum.Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"


class _Event:
    message_id = "MSG1"


def _reactions(a, run_async):
    run_async(a._reactions_idle())
    return [(p[1]["emoji"], p[1]["shouldReact"]) for p in a._rest.posts if p[0] == "chat.react"]


def test_progress_reactions_on_success(run_async, rc_config):
    a = _adapter(rc_config)
    a._reactable["MSG1"] = None  # passed the gateway preflight
    run_async(a.on_processing_start(_Event()))
    run_async(a.on_processing_complete(_Event(), _Outcome.SUCCESS))
    assert _reactions(a, run_async) == [(":hourglass_flowing_sand:", True), (":hourglass_flowing_sand:", False)]


def test_progress_reactions_on_failure_and_cancel(run_async, rc_config):
    a = _adapter(rc_config)
    a._reactable["MSG1"] = None
    run_async(a.on_processing_complete(_Event(), _Outcome.FAILURE))
    run_async(a.on_processing_complete(_Event(), _Outcome.CANCELLED))
    assert _reactions(a, run_async) == [
        (":hourglass_flowing_sand:", False), (":x:", True), (":hourglass_flowing_sand:", False),
    ]


def test_progress_reactions_can_be_disabled(run_async, rc_config, monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_REACTIONS", "false")
    a = RocketChatAdapter(rc_config)
    a._rest = _REST()
    a._reactable["MSG1"] = None
    run_async(a.on_processing_start(_Event()))
    run_async(a.on_processing_complete(_Event(), _Outcome.SUCCESS))
    assert _reactions(a, run_async) == []


def test_reaction_calls_are_idempotent(run_async, rc_config):
    """Every chat.react call states shouldReact explicitly (the bare call toggles)."""
    a = _adapter(rc_config)
    run_async(a.react("ROOM1", "MSG1", "thumbsup"))
    assert a._rest.posts == [("chat.react", {"messageId": "MSG1", "emoji": ":thumbsup:", "shouldReact": True})]


def test_edits_are_never_wrapped_as_results(run_async, rc_config):
    """Only a fresh final reply is a result; the delegating side drops edits anyway."""
    a = _adapter(rc_config)
    a._delegation_threads["DMROOM:T1"] = "b" * 32
    run_async(a.edit_message("DMROOM", "MSG1", "updated"))
    assert a._rest.posts[-1][1]["text"] == "updated"


def test_redirect_answers_are_not_retried(rc_config):
    a = _adapter(rc_config)
    assert a._classify_send_failure(302, {}) == ("unknown", False)
