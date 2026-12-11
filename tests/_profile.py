"""Test helpers: put a credential where the plugin reads it, the profile's own ``.env``.

The bot's credentials are never read from the process environment, so a test
that needs a configured bot writes them into ``$HERMES_HOME/.env`` (the autouse
fixture in ``conftest.py`` points ``HERMES_HOME`` at a per-test directory).
"""
from __future__ import annotations

import os
from pathlib import Path


def _env_file() -> Path:
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    return home / ".env"


def _read() -> dict:
    path = _env_file()
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                out[key] = value
    return out


def _write(values: dict) -> None:
    from plugins.rocketchat import profile_env

    _env_file().write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    profile_env.invalidate_cache()


def set_secret(monkeypatch, name: str, value: str) -> None:
    """The profile's own ``name``; also clears any ambient value so only the profile answers."""
    monkeypatch.delenv(name, raising=False)
    values = _read()
    values[name] = value
    _write(values)


def del_secret(monkeypatch, name: str, raising: bool = False) -> None:
    monkeypatch.delenv(name, raising=False)
    values = _read()
    values.pop(name, None)
    _write(values)
