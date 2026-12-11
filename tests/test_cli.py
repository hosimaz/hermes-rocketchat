"""``hermes rocketchat …`` and the profile's file locations."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from _profile import set_secret
from plugins.rocketchat import cli, paths, profile_env


def _run(*argv):
    args = cli.build_parser(argparse.ArgumentParser()).parse_args(list(argv))
    return cli.handle(args)


def _home() -> Path:
    return Path(os.environ["HERMES_HOME"])


def test_status_reports_missing_credentials_without_printing_any(monkeypatch, capsys):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    monkeypatch.setenv("ROCKETCHAT_AUTH_TOKEN", "ambient-secret-value")

    assert _run("status") == 1
    out = capsys.readouterr().out
    assert "token:       not set" in out
    assert "ROCKETCHAT_AUTH_TOKEN set in the process environment" in out
    assert "ambient-secret-value" not in out


def test_status_configured_never_prints_the_token(monkeypatch, capsys):
    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_secret_value")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid1")

    assert _run("status") == 0
    out = capsys.readouterr().out
    assert "token:       set" in out and "pat_secret_value" not in out
    assert "allow list:  off" in out


def test_default_files_live_in_the_plugin_data_folder():
    path, source = paths.allowlist_file()
    assert source == "default"
    assert path == _home() / "plugin-data" / "rocketchat" / "allowlist.json"
    assert paths.audit_file(path) == _home() / "plugin-data" / "rocketchat" / "allowlist-audit.log"
    assert not path.parent.exists()  # asking where a file is creates nothing


def test_an_explicit_setting_always_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("ROCKETCHAT_ALLOWLIST_FILE", str(tmp_path / "mine.json"))
    monkeypatch.setenv("ROCKETCHAT_AUDIT_LOG", str(tmp_path / "mine.log"))
    path, source = paths.allowlist_file()
    assert (path, source) == (tmp_path / "mine.json", "setting")
    assert paths.audit_file(path) == tmp_path / "mine.log"


def test_a_file_at_the_older_default_is_kept_not_moved():
    legacy = _home() / "rocketchat" / "allowlist.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"version": 1, "allow": []}', encoding="utf-8")
    path, source = paths.allowlist_file()
    assert (path, source) == (legacy, "legacy")
    assert legacy.exists()


def test_upgrading_never_switches_the_gate_on(make_config):
    """The gate fails closed, so a default location must not enable it:
    only ROCKETCHAT_ALLOWLIST_FILE does."""
    from plugins.rocketchat.adapter import RocketChatAdapter

    data = _home() / "plugin-data" / "rocketchat"
    data.mkdir(parents=True)
    (data / "allowlist.json").write_text('{"version": 1, "allow": []}', encoding="utf-8")
    adapter = RocketChatAdapter(make_config())
    assert adapter._allowlist is None


def test_allowlist_add_and_list_use_this_profiles_file(capsys):
    assert _run("allowlist", "add", "alice", "--id", "abc123", "--reason", "design team") == 0
    path = _home() / "plugin-data" / "rocketchat" / "allowlist.json"
    entries = json.loads(path.read_text(encoding="utf-8"))["allow"]
    assert [(e["user"], e["id"]) for e in entries] == [("alice", "abc123")]
    audit = (path.parent / "allowlist-audit.log").read_text(encoding="utf-8")
    assert '"event": "add"' in audit or '"event":"add"' in audit

    capsys.readouterr()
    assert _run("allowlist", "list") == 0
    assert "alice" in capsys.readouterr().out


def test_allowlist_follows_the_profiles_setting(monkeypatch, tmp_path, capsys):
    """The profile's own ROCKETCHAT_ALLOWLIST_FILE (in its .env) is honoured,
    which the standalone script could not see on a multi-profile host."""
    target = tmp_path / "team" / "allow.json"
    target.parent.mkdir()
    (_home()).mkdir(parents=True, exist_ok=True)
    (_home() / ".env").write_text(f"ROCKETCHAT_ALLOWLIST_FILE={target}\n", encoding="utf-8")
    profile_env.invalidate_cache()

    assert _run("allowlist", "add", "bob", "--id", "b1", "--reason", "ops") == 0
    assert json.loads(target.read_text(encoding="utf-8"))["allow"][0]["id"] == "b1"


def test_allowlist_path_says_how_to_turn_the_gate_on(capsys):
    assert _run("allowlist", "path") == 0
    out = capsys.readouterr().out
    assert "The gate is off" in out and "ROCKETCHAT_ALLOWLIST_FILE=" in out


def test_bad_allowlist_arguments_return_an_error_code(capsys):
    assert _run("allowlist", "add", "alice", "--reason", "no id given") != 0


def test_cli_is_registered_with_the_platform():
    from plugins.rocketchat.plugin import register

    seen = {}

    class Ctx:
        def register_tool(self, **kw): pass
        def register_platform(self, **kw): seen["platform"] = kw["name"]
        def register_cli_command(self, **kw): seen["cli"] = kw["name"]

    register(Ctx())
    assert seen == {"platform": "rocketchat", "cli": "rocketchat"}


def test_status_check_fails_when_the_server_cannot_be_reached(monkeypatch, capsys):
    monkeypatch.setenv("ROCKETCHAT_URL", "http://127.0.0.1:9")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_secret_value")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid1")

    assert _run("status", "--check") == 1
    out = capsys.readouterr().out
    assert "Cannot reach http://127.0.0.1:9" in out and "pat_secret_value" not in out


def test_status_check_reports_a_refused_token(monkeypatch, capsys):
    import io
    import urllib.error

    monkeypatch.setenv("ROCKETCHAT_URL", "https://chat.example.com")
    set_secret(monkeypatch, "ROCKETCHAT_AUTH_TOKEN", "pat_secret_value")
    set_secret(monkeypatch, "ROCKETCHAT_USER_ID", "uid1")

    def refuse(request, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(cli.urllib.request, "urlopen", refuse)
    assert _run("status", "--check") == 1
    assert "refused" in capsys.readouterr().out


def test_the_owner_is_told_the_command_for_this_profile(monkeypatch, tmp_path):
    assert paths.cli_prefix() == "hermes rocketchat"
    named = tmp_path / "profiles" / "agent-4"
    named.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(named))
    assert paths.cli_prefix() == "hermes -p agent-4 rocketchat"
