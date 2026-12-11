"""Where this profile's Rocket.Chat files live.

The standard place is the profile's plugin data folder,
``<profile>/plugin-data/rocketchat/``. Nothing is moved on upgrade: an explicit
``ROCKETCHAT_ALLOWLIST_FILE`` / ``ROCKETCHAT_AUDIT_LOG`` always wins, and a file
already at the older default (``<profile>/rocketchat/allowlist.json``) keeps
being used until the operator moves it.

These functions only say where a file is. They never switch the allow list
gate on: the adapter enforces it only when ``ROCKETCHAT_ALLOWLIST_FILE`` is set.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Tuple

from .profile_env import _hermes_home, resolve

DATA_NAME = "rocketchat"

__all__ = ["data_dir", "allowlist_file", "audit_file", "cli_prefix", "DATA_NAME"]


def data_dir(create: bool = False) -> Path:
    """``<profile>/plugin-data/rocketchat``. Created only when asked."""
    if create:
        try:
            from plugins.plugin_storage import plugin_data_dir

            return Path(plugin_data_dir(DATA_NAME))
        except Exception:
            pass
    home = _hermes_home() or (Path.home() / ".hermes")
    path = Path(home) / "plugin-data" / DATA_NAME
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def allowlist_file() -> Tuple[Path, str]:
    """``(path, source)`` for this profile's allow list.

    ``source`` is ``setting`` (``ROCKETCHAT_ALLOWLIST_FILE``, the only case in
    which the gate is active), ``legacy`` (a file at the older default) or
    ``default`` (the plugin data folder).
    """
    configured = (resolve("ROCKETCHAT_ALLOWLIST_FILE") or "").strip()
    if configured:
        return Path(os.path.expanduser(configured)), "setting"
    home = _hermes_home() or (Path.home() / ".hermes")
    legacy = Path(home) / "rocketchat" / "allowlist.json"
    standard = data_dir() / "allowlist.json"
    if legacy.exists() and not standard.exists():
        return legacy, "legacy"
    return standard, "default"


def audit_file(allow_path: Path) -> Path:
    """``ROCKETCHAT_AUDIT_LOG``, else next to the allow list (what the adapter does)."""
    configured = (resolve("ROCKETCHAT_AUDIT_LOG") or "").strip()
    if configured:
        return Path(os.path.expanduser(configured))
    return Path(os.path.splitext(str(allow_path))[0] + "-audit.log")


def cli_prefix() -> str:
    """``hermes rocketchat`` as the operator must type it for THIS profile."""
    home = _hermes_home()
    if home is not None and Path(home).parent.name == "profiles":
        return f"hermes -p {Path(home).name} rocketchat"
    return "hermes rocketchat"
