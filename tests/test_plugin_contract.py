"""Registration, config bridge, env scrub, standalone sender splitting, and — when a
real Hermes core is importable — loading the plugin through Hermes' own loader."""
from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path

import pytest

from _profile import del_secret, set_secret

from conftest import STUBBED_CORE
from plugins.rocketchat import env_scrub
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
# env scrub
# --------------------------------------------------------------------------- #
@pytest.fixture
def fake_env_modules(monkeypatch):
    policy = types.ModuleType("tools.environments.local_env_policy")
    policy._HERMES_PROVIDER_ENV_BLOCKLIST = frozenset({"OPENAI_API_KEY"})
    policy._ALWAYS_STRIP_KEYS = frozenset({"TELEGRAM_BOT_TOKEN"})
    local = types.ModuleType("tools.environments.local")
    local._HERMES_PROVIDER_ENV_BLOCKLIST = policy._HERMES_PROVIDER_ENV_BLOCKLIST
    local._ALWAYS_STRIP_KEYS = "not-a-set"  # unexpected shape: must be left alone
    monkeypatch.setitem(sys.modules, "tools.environments.local_env_policy", policy)
    monkeypatch.setitem(sys.modules, "tools.environments.local", local)
    return policy, local


def test_env_scrub_extends_hermes_sets(fake_env_modules):
    policy, local = fake_env_modules
    assert env_scrub.install() is True
    for s in (policy._HERMES_PROVIDER_ENV_BLOCKLIST, policy._ALWAYS_STRIP_KEYS, local._HERMES_PROVIDER_ENV_BLOCKLIST):
        assert env_scrub.SECRET_ENV_KEYS <= s
    assert "OPENAI_API_KEY" in policy._HERMES_PROVIDER_ENV_BLOCKLIST  # nothing lost
    assert local._ALWAYS_STRIP_KEYS == "not-a-set"


def test_env_scrub_can_be_disabled(fake_env_modules, monkeypatch):
    policy, _ = fake_env_modules
    monkeypatch.setenv("ROCKETCHAT_SCRUB_SHELL_ENV", "false")
    assert env_scrub.install() is False
    assert "ROCKETCHAT_AUTH_TOKEN" not in policy._HERMES_PROVIDER_ENV_BLOCKLIST


def test_env_scrub_no_op_without_hermes_internals(monkeypatch):
    monkeypatch.setitem(sys.modules, "tools.environments.local_env_policy", None)
    monkeypatch.setitem(sys.modules, "tools.environments.local", None)
    assert env_scrub.install() is False


@pytest.mark.skipif(STUBBED_CORE, reason="needs the real Hermes core")
def test_env_scrub_against_the_real_terminal_env(monkeypatch):
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "secret-value-1234567890")
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    env_scrub.install()
    import os

    import tools.environments.local as local

    child = local._sanitize_subprocess_env(dict(os.environ))
    assert "ROCKETCHAT_AUTH_TOKEN" not in child
    assert child.get("ROCKETCHAT_URL") == "https://chat.example.com"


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
@pytest.mark.parametrize("dirname", ["rocketchat", "rocketchat-platform"])
def test_loads_through_the_real_plugin_manager(tmp_path, monkeypatch, dirname):
    home = tmp_path / "hermes-home"
    shutil.copytree(
        PLUGIN_DIR,
        home / "plugins" / dirname,
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache", ".git", ".github"),
    )
    (home / "config.yaml").write_text("plugins:\n  enabled: [rocketchat-platform]\n")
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
        assert "rocketchat-platform" in loaded, sorted(loaded)
        assert loaded["rocketchat-platform"].get("error") in (None, ""), loaded["rocketchat-platform"]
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
