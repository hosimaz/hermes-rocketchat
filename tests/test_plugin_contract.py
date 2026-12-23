"""Registration, config bridge, secret stripping, standalone sender splitting, and — when a
real Hermes core is importable — loading the plugin through Hermes' own loader."""
from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

import pytest

from _profile import del_secret, set_secret

from conftest import STUBBED_CORE
from plugins.rocketchat.plugin import PLATFORM_HINT, _apply_yaml_config, register
from plugins.rocketchat.tools import TOOLS

PLUGIN_DIR = Path(__file__).resolve().parents[1]


class _Ctx:
    def __init__(self):
        self.platforms, self.tools = [], []

    def register_platform(self, **kw):
        self.platforms.append(kw)

    def register_tool(self, **kw):
        self.tools.append(kw)


def test_register_adds_platform_and_all_tools():
    ctx = _Ctx()
    register(ctx)
    assert ctx.platforms[0]["name"] == "rocketchat"
    assert {t["name"] for t in ctx.tools} == {name for _ts, name, *_ in TOOLS}
    for tool in ctx.tools:
        assert tool["is_async"] is True and callable(tool["check_fn"])
        assert tool["toolset"] in ("rocketchat_read", "rocketchat_write")


def test_register_survives_a_core_without_tool_support():
    class _Old:
        def __init__(self):
            self.platforms = []

        def register_platform(self, **kw):
            self.platforms.append(kw)

    ctx = _Old()
    register(ctx)
    assert ctx.platforms


def test_platform_hint_teaches_the_new_surface():
    for phrase in ("rocketchat_* tools", "rocketchat_delegate", "!approve", "MEDIA:/", "never post it", "starts a new thread is short"):
        assert phrase in PLATFORM_HINT


def test_yaml_bridge_maps_every_documented_key(monkeypatch):
    for env in ("ROCKETCHAT_REQUIRE_MEMBERSHIP", "ROCKETCHAT_BOT_PEERS", "ROCKETCHAT_REACTIONS"):
        monkeypatch.delenv(env, raising=False)
    _apply_yaml_config({}, {"require_membership": False, "bot_peers": ["agent-2", "agent-3"], "reactions": True})
    import os

    assert os.environ["ROCKETCHAT_REQUIRE_MEMBERSHIP"] == "false"
    assert os.environ["ROCKETCHAT_BOT_PEERS"] == "agent-2,agent-3"
    assert os.environ["ROCKETCHAT_REACTIONS"] == "true"


def test_yaml_bridge_never_overrides_env(monkeypatch):
    monkeypatch.setenv("ROCKETCHAT_REQUIRE_MENTION", "true")
    _apply_yaml_config({}, {"require_mention": False})
    import os

    assert os.environ["ROCKETCHAT_REQUIRE_MENTION"] == "true"


# --------------------------------------------------------------------------- #
# secrets out of spawned processes (Hermes strips declared platform secrets)
# --------------------------------------------------------------------------- #
SECRET_ENV_KEYS = {"ROCKETCHAT_AUTH_TOKEN", "ROCKETCHAT_TOKEN", "ROCKETCHAT_PASSWORD"}


def test_manifest_declares_the_credentials_as_secrets():
    import yaml

    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
    entries = (manifest.get("requires_env") or []) + (manifest.get("optional_env") or [])
    secret = {e["name"] for e in entries if isinstance(e, dict) and e.get("password")}
    assert SECRET_ENV_KEYS <= secret


@pytest.mark.skipif(STUBBED_CORE, reason="needs the real Hermes core")
def test_hermes_strips_the_credentials_from_the_terminal_env(tmp_path, monkeypatch):
    import os

    home = tmp_path / "hermes-home"
    shutil.copytree(
        PLUGIN_DIR,
        home / "plugins" / "rocketchat-desk",
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache", ".git", ".github"),
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    for name in SECRET_ENV_KEYS:
        monkeypatch.setenv(name, "secret-value-1234567890")
    try:
        from terminal_backends import local
    except ImportError:  # Hermes before the terminal_backends move
        from tools.environments import local

    child = local._sanitize_subprocess_env(dict(os.environ))
    assert not SECRET_ENV_KEYS & set(child)


# --------------------------------------------------------------------------- #
# standalone sender
# --------------------------------------------------------------------------- #
def test_standalone_splits_long_text_in_utf16_units(run_async, monkeypatch, fake_session_factory):
    import aiohttp

    from conftest import FakeResponse
    from plugins.rocketchat.format import MAX_MESSAGE_LENGTH, utf16_len
    from plugins.rocketchat.standalone import _standalone_send

    factory, calls = fake_session_factory
    session = factory({"chat.sendMessage": FakeResponse(200, {"success": True, "message": {"_id": "X"}})})

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _Ctx())
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "BOT")
    from gateway.config import PlatformConfig

    res = run_async(_standalone_send(PlatformConfig(extra={}), "ROOM1", "😀" * 3000))
    assert res["success"] is True
    bodies = [c["kw"]["json"]["message"]["msg"] for c in calls]
    assert len(bodies) >= 2 and all(utf16_len(b) <= MAX_MESSAGE_LENGTH for b in bodies)


# --------------------------------------------------------------------------- #
# the real Hermes plugin loader
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(STUBBED_CORE, reason="needs the real Hermes core")
# ``git clone … rocketchat`` and ``hermes plugins install`` (which names the
# directory after the manifest) must both load.
@pytest.mark.parametrize("dirname", ["rocketchat", "rocketchat-desk"])
def test_loads_through_the_real_plugin_manager(tmp_path, monkeypatch, dirname):
    home = tmp_path / "hermes-home"
    shutil.copytree(
        PLUGIN_DIR,
        home / "plugins" / dirname,
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache", ".git", ".github"),
    )
    (home / "config.yaml").write_text("plugins:\n  enabled: [rocketchat-desk]\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "BOT")

    from hermes_cli.plugins import PluginManager
    from tools.registry import registry

    try:
        mgr = PluginManager()
        mgr.discover_and_load()
        loaded = {p["name"]: p for p in mgr.list_plugins()}
        assert "rocketchat-desk" in loaded, sorted(loaded)
        assert loaded["rocketchat-desk"].get("error") in (None, ""), loaded["rocketchat-desk"]
        for _ts, name, *_ in TOOLS:
            assert registry.get_entry(name) is not None, name
    finally:
        for mod in [m for m in sys.modules if m.startswith("hermes_plugins")]:
            sys.modules.pop(mod, None)


def test_tool_settings_in_extra_reach_the_tools(monkeypatch, make_config):
    import os

    from plugins.rocketchat import tools
    from plugins.rocketchat.adapter import RocketChatAdapter

    for env in ("ROCKETCHAT_AGENT_TOOLS", "ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS", "ROCKETCHAT_BOT_PEERS"):
        monkeypatch.delenv(env, raising=False)
    RocketChatAdapter(make_config(extra={
        "url": "https://chat.example.com", "agent_tools": "read",
        "tools_trusted_platforms": ["telegram"], "bot_peers": ["agent-2"],
    }))
    try:
        assert tools.tool_mode() == "read"
        assert tools.trusted_platforms() == frozenset({"telegram"})
        assert os.environ["ROCKETCHAT_BOT_PEERS"] == "agent-2"
    finally:
        for env in ("ROCKETCHAT_AGENT_TOOLS", "ROCKETCHAT_TOOLS_TRUSTED_PLATFORMS", "ROCKETCHAT_BOT_PEERS"):
            os.environ.pop(env, None)
