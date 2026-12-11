"""Per-profile resolution of the environment rung (``profile_env`` + ``settings``).

Regression suite for the multiplexed-gateway identity bug. One gateway process
serves several Hermes profiles, each with its own ``HERMES_HOME/.env`` holding
its own Rocket.Chat bot. Settings read the environment with ``os.getenv``,
which is process-wide, so every profile resolved whichever token the gateway
process was launched with (a systemd ``EnvironmentFile=``) and the runtime
refused the duplicates:

    Profile 'default' and 'agent-4' both configure rocketchat with the same
    credential — refusing to start the duplicate.

Contract under test, in precedence order:

  1. an installed profile secret scope is AUTHORITATIVE (no ambient fallthrough);
  2. otherwise the active profile's own values (its ``.env``, and inside Hermes
     its secret sources);
  3. for ordinary settings only, the ambient process environment. A credential
     (token, password, user id) is NEVER read from the environment.

Plus the invariant that keeps ``env_scrub`` meaningful: resolution never writes
to ``os.environ``.
"""
from __future__ import annotations

import os
import sys
import types

import pytest

from plugins.rocketchat import plugin as rc_plugin
from plugins.rocketchat import profile_env, settings

TOKEN_DEFAULT = "pat_default_aaaaaaaaaaaaaaaaaaaaaaaa"
TOKEN_AGENT4 = "pat_agent4_bbbbbbbbbbbbbbbbbbbbbbbb"
TOKEN_AMBIENT = "pat_ambient_cccccccccccccccccccccccc"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def use_profile(monkeypatch, home, body=None):
    """Point the plugin at ``home`` as the active profile, optionally writing .env."""
    home.mkdir(parents=True, exist_ok=True)
    if body is not None:
        (home / ".env").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    profile_env.invalidate_cache()
    return home


@pytest.fixture
def fake_scope(monkeypatch):
    """Stub ``agent.secret_scope`` so rung 1 can be exercised.

    The real module ships with the Hermes runtime, not with this plugin.
    """

    class UnscopedSecretError(RuntimeError):
        pass

    state = {"scope": None, "multiplex": False, "routed": True}

    mod = types.ModuleType("agent.secret_scope")
    mod.UnscopedSecretError = UnscopedSecretError
    mod.current_secret_scope = lambda: state["scope"]
    mod.is_multiplex_active = lambda: state["multiplex"]

    def get_secret(name, default=None):
        scope = state["scope"]
        if scope is not None:
            val = scope.get(name)
            if val is not None:
                return val
            # A routed profile must NOT borrow another profile's ambient value.
            return default if state["routed"] else os.environ.get(name, default)
        if state["multiplex"]:
            raise UnscopedSecretError(name)
        return os.environ.get(name, default)

    mod.get_secret = get_secret

    agent_pkg = sys.modules.get("agent") or types.ModuleType("agent")
    agent_pkg.__path__ = getattr(agent_pkg, "__path__", [])
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", mod)
    # Force the primitive path (the runtime's own wrapper is absent here).
    monkeypatch.setitem(sys.modules, "gateway.platforms._shared", None)
    profile_env.invalidate_cache()
    yield state
    profile_env.invalidate_cache()


# --------------------------------------------------------------------------- #
# rung 2 vs rung 3 — the core of the bug
# --------------------------------------------------------------------------- #
def test_profile_dotenv_beats_ambient_env(monkeypatch, tmp_path):
    """THE BUG: a profile's own .env must win over the process environment."""
    use_profile(monkeypatch, tmp_path / "agent-4", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)

    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") == TOKEN_AGENT4
    assert settings.auth_token() == TOKEN_AGENT4


def test_ambient_credential_is_ignored_when_the_profile_has_none(monkeypatch, tmp_path, caplog):
    """A token that is only in the process environment is not this profile's.

    Since 3.0 a systemd ``Environment=`` line or an ``op run`` wrapper no longer
    signs the bot in; the value belongs in the profile. One warning names the
    variable, never its value.
    """
    use_profile(monkeypatch, tmp_path / "default", "SOMETHING_ELSE=1\n")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)

    with caplog.at_level("WARNING"):
        assert settings.auth_token() == ""
        assert settings.auth_token() == ""
    warnings = [r.getMessage() for r in caplog.records if "ROCKETCHAT_AUTH_TOKEN" in r.getMessage()]
    assert len(warnings) == 1
    assert TOKEN_AMBIENT not in warnings[0]
    assert profile_env.ignored_env_credentials() == ["ROCKETCHAT_AUTH_TOKEN"]


@pytest.mark.parametrize("name", sorted(profile_env.CREDENTIALS))
def test_no_credential_is_read_from_the_environment(monkeypatch, tmp_path, name):
    use_profile(monkeypatch, tmp_path / "no-dotenv")
    monkeypatch.setenv(name, "ambient-value")

    assert profile_env.resolve(name) is None


def test_ordinary_settings_still_fall_back_to_the_environment(monkeypatch, tmp_path):
    """The URL and policy settings are not credentials: config.yaml values are
    bridged into the environment for the agent tools, so that rung stays."""
    use_profile(monkeypatch, tmp_path / "p", "")
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    monkeypatch.setenv("ROCKETCHAT_AGENT_TOOLS", "read")

    assert settings.base_url() == "https://chat.example.com"
    assert profile_env.resolve("ROCKETCHAT_AGENT_TOOLS") == "read"


def test_nothing_set_resolves_to_none(monkeypatch, tmp_path):
    use_profile(monkeypatch, tmp_path / "empty", "")

    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") is None
    assert settings.auth_token() == ""


def test_two_profiles_resolve_to_different_credentials(monkeypatch, tmp_path):
    """One process, two profiles, two distinct bot identities."""
    default_home = tmp_path / "hermes"
    agent4_home = tmp_path / "hermes" / "profiles" / "agent-4"
    # The gateway process was launched with the default profile's credential.
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_DEFAULT)
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "uid_default")

    use_profile(
        monkeypatch,
        default_home,
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\nROCKETCHAT_USER_ID=uid_default\n",
    )
    seen_default = (settings.auth_token(), settings.bot_user_id())

    use_profile(
        monkeypatch,
        agent4_home,
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\nROCKETCHAT_USER_ID=uid_agent4\n",
    )
    seen_agent4 = (settings.auth_token(), settings.bot_user_id())

    assert seen_default == (TOKEN_DEFAULT, "uid_default")
    assert seen_agent4 == (TOKEN_AGENT4, "uid_agent4")
    assert seen_default != seen_agent4


def test_extra_still_beats_the_profile_env(monkeypatch, tmp_path):
    """``extra`` remains the top rung — this fix only changes what "env" means."""
    use_profile(monkeypatch, tmp_path / "p", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n")

    assert settings.auth_token({"token": "from_extra"}) == "from_extra"


# --------------------------------------------------------------------------- #
# .env parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "line,expected",
    [
        ("ROCKETCHAT_AUTH_TOKEN=plain", "plain"),
        ('ROCKETCHAT_AUTH_TOKEN="double"', "double"),
        ("ROCKETCHAT_AUTH_TOKEN='single'", "single"),
        ("export ROCKETCHAT_AUTH_TOKEN=exported", "exported"),
        ("ROCKETCHAT_AUTH_TOKEN=  spaced  ", "spaced"),
        # '#' is legal inside a PAT and must NOT start a comment.
        ("ROCKETCHAT_AUTH_TOKEN=tok#notacomment", "tok#notacomment"),
    ],
)
def test_dotenv_parsing_shapes(monkeypatch, tmp_path, line, expected):
    use_profile(monkeypatch, tmp_path / "p", f"# a comment\n\n{line}\n")

    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") == expected


def test_dotenv_cache_refreshes_on_rotation(monkeypatch, tmp_path):
    home = use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_AUTH_TOKEN=old\n")
    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") == "old"

    (home / ".env").write_text("ROCKETCHAT_AUTH_TOKEN=rotated\n", encoding="utf-8")
    os.utime(home / ".env", (0, 0))  # force a distinct mtime

    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") == "rotated"


# --------------------------------------------------------------------------- #
# rung 1 — the runtime's profile secret scope
# --------------------------------------------------------------------------- #
def test_installed_scope_wins_over_dotenv_and_ambient(monkeypatch, tmp_path, fake_scope):
    use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_AUTH_TOKEN=from_file\n")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = {"ROCKETCHAT_AUTH_TOKEN": TOKEN_AGENT4}

    assert settings.auth_token() == TOKEN_AGENT4


def test_scoped_miss_does_not_fall_through_to_ambient(monkeypatch, tmp_path, fake_scope):
    """A routed profile with no value of its own must get NOTHING.

    Falling through to ``os.environ`` is exactly the leak being fixed: that
    value belongs to whichever profile launched the process.
    """
    use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_AUTH_TOKEN=from_file\n")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    fake_scope["multiplex"] = True
    fake_scope["routed"] = True
    fake_scope["scope"] = {"ROCKETCHAT_URL": "https://chat.example.com"}

    assert profile_env.resolve("ROCKETCHAT_AUTH_TOKEN") is None
    assert settings.auth_token() == ""


def test_unscoped_multiplex_gets_no_credential(monkeypatch, tmp_path, fake_scope):
    """A context a multiplexed gateway bound to no profile borrows nothing:
    not the environment, and not the process home's file either."""
    use_profile(monkeypatch, tmp_path / "p", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\n")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = None

    assert settings.auth_token() == ""


def test_unscoped_multiplex_reads_the_home_hermes_named(monkeypatch, tmp_path, fake_scope):
    """With no scope bound but a home named for this context, that profile's own file answers."""
    use_profile(monkeypatch, tmp_path / "launch", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\n")
    served = tmp_path / "agent-4"
    served.mkdir()
    (served / ".env").write_text(f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n", encoding="utf-8")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home_override = lambda: str(served)
    constants.get_hermes_home = lambda: served
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = None

    assert settings.auth_token() == TOKEN_AGENT4


def _constants(monkeypatch, process_home, override=None):
    constants = types.ModuleType("hermes_constants")
    constants.get_process_hermes_home = lambda: process_home
    constants.get_hermes_home = lambda: override or process_home
    constants.get_hermes_home_override = lambda: str(override) if override else None
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)


def test_launch_profile_body_reads_the_launch_profiles_files(monkeypatch, tmp_path, fake_scope):
    """In a body Hermes marks as the launch profile's, the launch profile's own
    file answers. What Hermes would hand back (it includes the launch
    environment) is not used."""
    home = use_profile(monkeypatch, tmp_path / "launch", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\n")
    _constants(monkeypatch, home)
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = None
    monkeypatch.setattr(
        sys.modules["agent.secret_scope"], "get_secret",
        lambda name, default=None: os.environ.get(name, default),  # a marked launch body
    )

    assert settings.auth_token() == TOKEN_DEFAULT


def test_launch_profile_scope_env_values_are_not_used(monkeypatch, tmp_path, fake_scope):
    """Hermes binds the launch profile a scope that carries the launch
    environment. For a credential the profile's files are read instead."""
    home = use_profile(monkeypatch, tmp_path / "launch", "")
    _constants(monkeypatch, home, override=home)
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = {"ROCKETCHAT_AUTH_TOKEN": TOKEN_AMBIENT}  # as Hermes builds it
    monkeypatch.setattr(sys.modules["agent.secret_scope"], "current_secret_scope_home", lambda: None, raising=False)

    assert settings.auth_token() == ""

    (home / ".env").write_text(f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\n", encoding="utf-8")
    profile_env.invalidate_cache()
    assert settings.auth_token() == TOKEN_DEFAULT


def test_routed_profile_scope_is_the_answer(monkeypatch, tmp_path, fake_scope):
    """A scope stamped with another profile's home is that profile's own files, as Hermes built them."""
    launch = use_profile(monkeypatch, tmp_path / "launch", f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\n")
    served = tmp_path / "agent-4"
    served.mkdir()
    _constants(monkeypatch, launch, override=served)
    fake_scope["multiplex"] = True
    fake_scope["scope"] = {"ROCKETCHAT_AUTH_TOKEN": TOKEN_AGENT4}
    monkeypatch.setattr(sys.modules["agent.secret_scope"], "current_secret_scope_home", lambda: str(served), raising=False)

    assert settings.auth_token() == TOKEN_AGENT4


def test_hermes_profile_scope_is_built_when_none_is_bound(monkeypatch, tmp_path, fake_scope):
    """Inside Hermes with no scope bound (a CLI process), the profile's own
    scope is built: it covers secret sources, not only the ``.env`` file."""
    home = use_profile(monkeypatch, tmp_path / "p", "")
    built = []

    def build(path):
        built.append(str(path))
        return {"ROCKETCHAT_AUTH_TOKEN": TOKEN_AGENT4}

    monkeypatch.setattr(sys.modules["agent.secret_scope"], "build_profile_secret_scope", build, raising=False)
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)

    assert settings.auth_token() == TOKEN_AGENT4
    assert settings.auth_token() == TOKEN_AGENT4
    assert built == [str(home)]  # cached, not rebuilt on every read


def test_no_scope_machinery_reads_the_profile_file_only(monkeypatch, tmp_path):
    """Outside Hermes (standalone, older runtimes) the profile's ``.env`` still
    answers; an ambient credential still does not."""
    use_profile(
        monkeypatch, tmp_path / "p",
        f"ROCKETCHAT_URL=https://a\nROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n",
    )
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)

    assert settings.base_url() == "https://a"
    assert settings.auth_token() == TOKEN_AGENT4


# --------------------------------------------------------------------------- #
# subprocess safety — env_scrub must not be defeated
# --------------------------------------------------------------------------- #
def test_resolution_never_writes_os_environ(monkeypatch, tmp_path):
    """A profile's token must never be promoted into ``os.environ``.

    ``env_scrub`` strips ROCKETCHAT_AUTH_TOKEN from spawned children, but a
    token written into the process env would also be inherited by every OTHER
    profile's in-process readers. Resolution therefore only ever reads.
    """
    use_profile(
        monkeypatch,
        tmp_path / "agent-4",
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n"
        f"ROCKETCHAT_USER_ID=uid_agent4\n"
        f"ROCKETCHAT_PASSWORD=hunter2\n",
    )
    before = dict(os.environ)

    assert settings.auth_token() == TOKEN_AGENT4
    assert settings.bot_user_id() == "uid_agent4"

    assert dict(os.environ) == before
    assert TOKEN_AGENT4 not in os.environ.values()
    assert "hunter2" not in os.environ.values()


def test_env_scrub_still_covers_the_secret_names(monkeypatch, tmp_path):
    """The scrub set is name-based, so per-profile resolution does not shrink it."""
    from plugins.rocketchat import env_scrub

    assert "ROCKETCHAT_AUTH_TOKEN" in env_scrub.SECRET_ENV_KEYS
    assert "ROCKETCHAT_TOKEN" in env_scrub.SECRET_ENV_KEYS
    assert "ROCKETCHAT_PASSWORD" in env_scrub.SECRET_ENV_KEYS


def test_env_scrub_optout_is_per_profile(monkeypatch, tmp_path):
    use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_SCRUB_SHELL_ENV=false\n")

    assert settings.get_bool(None, None, "ROCKETCHAT_SCRUB_SHELL_ENV", True) is False


# --------------------------------------------------------------------------- #
# typed readers all route through the profile rung
# --------------------------------------------------------------------------- #
def test_typed_readers_use_the_profile_env(monkeypatch, tmp_path):
    use_profile(
        monkeypatch,
        tmp_path / "p",
        "ROCKETCHAT_STRICT_MENTION=true\n"
        "ROCKETCHAT_ALLOWED_CHANNELS=a,b\n"
        "ROCKETCHAT_THREAD_CONTEXT_LIMIT=7\n"
        "ROCKETCHAT_REPLY_MODE=channel\n",
    )
    # Ambient says the opposite of every one of them.
    monkeypatch.setenv("ROCKETCHAT_STRICT_MENTION", "false")
    monkeypatch.setenv("ROCKETCHAT_ALLOWED_CHANNELS", "zzz")
    monkeypatch.setenv("ROCKETCHAT_THREAD_CONTEXT_LIMIT", "99")
    monkeypatch.setenv("ROCKETCHAT_REPLY_MODE", "thread")

    assert settings.get_bool(None, None, "ROCKETCHAT_STRICT_MENTION", False) is True
    assert settings.get_csv(None, None, "ROCKETCHAT_ALLOWED_CHANNELS") == frozenset({"a", "b"})
    assert settings.get_int(
        None, None, "ROCKETCHAT_THREAD_CONTEXT_LIMIT", 20, minimum=0, maximum=100
    ) == 7
    assert settings.get_choice(
        None, None, "ROCKETCHAT_REPLY_MODE", "thread", frozenset({"thread", "channel"})
    ) == "channel"


# --------------------------------------------------------------------------- #
# plugin entry points
# --------------------------------------------------------------------------- #
def test_env_enablement_seeds_the_active_profile_credential(monkeypatch, tmp_path):
    """``_env_enablement`` feeds the seed whose token the duplicate guard compares."""
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_DEFAULT)
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "uid_default")
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    use_profile(
        monkeypatch,
        tmp_path / "agent-4",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n"
        f"ROCKETCHAT_USER_ID=uid_agent4\n"
        f"ROCKETCHAT_HOME_CHANNEL=room_agent4\n",
    )

    seed = rc_plugin._env_enablement()

    assert seed is not None
    assert seed["token"] == TOKEN_AGENT4
    assert seed["user_id"] == "uid_agent4"
    assert seed["home_channel"]["chat_id"] == "room_agent4"
    assert seed["home_channel"]["name"] == "room_agent4"


def test_env_enablement_ignores_ambient_credentials(monkeypatch, tmp_path):
    """No seed from the environment alone: the gateway would otherwise start a
    bot with an identity that is not this profile's."""
    use_profile(monkeypatch, tmp_path / "p", "")
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_AMBIENT)
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "uid_ambient")

    assert rc_plugin._env_enablement() is None
    assert rc_plugin.check_requirements() is False


def test_two_profiles_produce_two_distinct_seeds(monkeypatch, tmp_path):
    """What the gateway's duplicate-credential guard actually compares."""
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_DEFAULT)
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "uid_default")

    use_profile(
        monkeypatch,
        tmp_path / "hermes",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\nROCKETCHAT_USER_ID=uid_default\n",
    )
    seed_default = rc_plugin._env_enablement()

    use_profile(
        monkeypatch,
        tmp_path / "hermes" / "profiles" / "agent-4",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\nROCKETCHAT_USER_ID=uid_agent4\n",
    )
    seed_agent4 = rc_plugin._env_enablement()

    assert seed_default["token"] != seed_agent4["token"]
    assert seed_default["user_id"] != seed_agent4["user_id"]


def test_check_requirements_reads_the_profile_credential(monkeypatch, tmp_path):
    pytest.importorskip("aiohttp")
    use_profile(
        monkeypatch,
        tmp_path / "sweep",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\n"
        f"ROCKETCHAT_USER_ID=uid_sweep\n",
    )
    # Nothing in the ambient environment at all.
    assert rc_plugin.check_requirements() is True


def test_adapter_identity_is_per_profile(monkeypatch, tmp_path, make_config):
    """Two adapters built in one process must carry two distinct identities.

    This is the assertion that would have caught the original bug.
    """
    from plugins.rocketchat.adapter import RocketChatAdapter

    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", TOKEN_DEFAULT)
    monkeypatch.setenv("ROCKETCHAT_USER_ID", "uid_default")

    use_profile(
        monkeypatch,
        tmp_path / "hermes",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_DEFAULT}\nROCKETCHAT_USER_ID=uid_default\n",
    )
    a_default = RocketChatAdapter(make_config())

    use_profile(
        monkeypatch,
        tmp_path / "hermes" / "profiles" / "agent-4",
        f"ROCKETCHAT_URL=https://chat.example.com\n"
        f"ROCKETCHAT_AUTH_TOKEN={TOKEN_AGENT4}\nROCKETCHAT_USER_ID=uid_agent4\n",
    )
    a_agent4 = RocketChatAdapter(make_config())

    assert a_default._token == TOKEN_DEFAULT
    assert a_agent4._token == TOKEN_AGENT4
    assert a_default._token != a_agent4._token
    assert a_default._user_id != a_agent4._user_id


def test_allowlist_file_is_resolved_per_profile(monkeypatch, tmp_path):
    """The security hard gate must read THIS profile's allowlist."""
    allow = tmp_path / "agent-4-allow.txt"
    allow.write_text("alice\n", encoding="utf-8")
    use_profile(monkeypatch, tmp_path / "agent-4", f"ROCKETCHAT_ALLOWLIST_FILE={allow}\n")
    monkeypatch.setenv("ROCKETCHAT_ALLOWLIST_FILE", str(tmp_path / "someone-elses.txt"))

    assert settings.get_str(None, None, "ROCKETCHAT_ALLOWLIST_FILE") == str(allow)


def test_home_channel_is_resolved_per_profile(monkeypatch, tmp_path):
    use_profile(
        monkeypatch,
        tmp_path / "agent-4",
        "ROCKETCHAT_HOME_CHANNEL=agent4_room\n",
    )
    monkeypatch.setenv("ROCKETCHAT_HOME_CHANNEL", "agent1_room")

    assert settings.get_str(None, None, "ROCKETCHAT_HOME_CHANNEL") == "agent4_room"


# --------------------------------------------------------------------------- #
# process-global writes: export_to_env + the YAML bridge
# --------------------------------------------------------------------------- #
def test_export_to_env_writes_when_unscoped(monkeypatch, tmp_path):
    """Single-profile behaviour is unchanged: the tools bridge still runs."""
    use_profile(monkeypatch, tmp_path / "p", "")

    settings.export_to_env({"agent_tools": "read"}, settings.TOOL_SETTINGS)

    assert os.environ["ROCKETCHAT_AGENT_TOOLS"] == "read"


def test_export_to_env_skips_under_a_profile_scope(monkeypatch, tmp_path):
    """Exporting under a secondary profile's scope would pin it process-wide."""
    use_profile(monkeypatch, tmp_path / "p", "")
    monkeypatch.setattr(settings, "profile_scoped", lambda: True)

    settings.export_to_env({"agent_tools": "read"}, settings.TOOL_SETTINGS)

    assert "ROCKETCHAT_AGENT_TOOLS" not in os.environ


def test_export_to_env_does_not_override_the_profile_value(monkeypatch, tmp_path):
    """A value already set for this profile wins over the config.yaml export."""
    use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_AGENT_TOOLS=off\n")

    settings.export_to_env({"agent_tools": "all"}, settings.TOOL_SETTINGS)

    assert os.environ.get("ROCKETCHAT_AGENT_TOOLS") != "all"


def test_yaml_bridge_writes_env_when_unscoped(monkeypatch, tmp_path):
    use_profile(monkeypatch, tmp_path / "p", "")

    seeded = rc_plugin._apply_yaml_config({}, {"allowed_channels": ["a", "b"]})

    assert os.environ["ROCKETCHAT_ALLOWED_CHANNELS"] == "a,b"
    assert seeded == {"allowed_channels": ["a", "b"]}


def test_yaml_bridge_skips_env_write_under_a_profile_scope(monkeypatch, tmp_path):
    """Seeds ``extra`` only — ``extra`` is per-profile and settings read it first."""
    use_profile(monkeypatch, tmp_path / "p", "")
    monkeypatch.setattr(rc_plugin, "profile_scoped", lambda: True)

    seeded = rc_plugin._apply_yaml_config(
        {}, {"allowed_channels": ["x"], "require_mention": False}
    )

    assert "ROCKETCHAT_ALLOWED_CHANNELS" not in os.environ
    assert "ROCKETCHAT_REQUIRE_MENTION" not in os.environ
    assert seeded == {"allowed_channels": ["x"], "require_mention": False}


def test_yaml_bridge_never_overrides_an_explicit_env_var(monkeypatch, tmp_path):
    """Documented precedence: an explicit env var beats YAML."""
    use_profile(monkeypatch, tmp_path / "p", "")
    monkeypatch.setenv("ROCKETCHAT_ALLOWED_CHANNELS", "explicit")

    rc_plugin._apply_yaml_config({}, {"allowed_channels": ["yaml"]})

    assert os.environ["ROCKETCHAT_ALLOWED_CHANNELS"] == "explicit"


def test_yaml_bridge_respects_a_profile_dotenv_value(monkeypatch, tmp_path):
    """A profile's own .env counts as "already set" — YAML must not overwrite it."""
    use_profile(monkeypatch, tmp_path / "p", "ROCKETCHAT_ALLOWED_CHANNELS=from_dotenv\n")

    rc_plugin._apply_yaml_config({}, {"allowed_channels": ["yaml"]})

    assert "ROCKETCHAT_ALLOWED_CHANNELS" not in os.environ
    assert settings.get_csv(None, None, "ROCKETCHAT_ALLOWED_CHANNELS") == frozenset(
        {"from_dotenv"}
    )
