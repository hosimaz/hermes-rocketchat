"""``hermes rocketchat …``: this profile's Rocket.Chat bot, from a terminal.

    hermes -p <profile> rocketchat status [--check]
    hermes -p <profile> rocketchat setup
    hermes -p <profile> rocketchat allowlist list|add|remove|pending|show-audit|path

Everything acts on the active Hermes profile: its credentials, its allow list
and its audit log. No secret value is ever printed.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional

from . import paths
from .profile_env import _hermes_home, ignored_env_credentials, resolve
from .settings import auth_token, base_url, bot_user_id, get_bool, get_str, verify_tls

_SCRIPT = Path(__file__).resolve().parent / "scripts" / "rc-allowlist.py"


def build_parser(parser: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    p = parser or argparse.ArgumentParser(prog="hermes rocketchat")
    sub = p.add_subparsers(dest="rocketchat_command")

    sp = sub.add_parser("status", help="is this profile's bot configured? (--check signs in)")
    sp.add_argument("--check", action="store_true", help="also sign in to Rocket.Chat and say who the bot is")

    sub.add_parser("setup", help="guided setup: URL, token and user id, saved in this profile")

    sp = sub.add_parser(
        "allowlist",
        help="manage who may talk to this profile's bot (list, add, remove, pending, show-audit, path)",
    )
    sp.add_argument("allowlist_args", nargs=argparse.REMAINDER,
                    help="list | add <user> --id <id> --reason <why> | remove <user-or-id> --reason <why> | "
                         "pending | show-audit | path")
    return p


def handle(args) -> int:
    command = getattr(args, "rocketchat_command", None)
    if command == "status":
        return _status(check=bool(getattr(args, "check", False)))
    if command == "setup":
        from .plugin import interactive_setup

        interactive_setup()
        return 0
    if command == "allowlist":
        return _allowlist(list(getattr(args, "allowlist_args", None) or []))
    print("usage: hermes rocketchat {status,setup,allowlist} …  (see `hermes rocketchat --help`)", file=sys.stderr)
    return 2


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
def _profile_label() -> str:
    home = _hermes_home()
    return str(home) if home else "(unknown)"


def _status(check: bool) -> int:
    url, token, user_id = base_url(), auth_token(), bot_user_id()
    username = get_str(None, None, "ROCKETCHAT_USERNAME")
    allow_path, source = paths.allowlist_file()
    gate = source == "setting"

    print(f"Rocket.Chat for the Hermes profile at {_profile_label()}")
    print(f"  server:      {url or 'not set (ROCKETCHAT_URL)'}")
    print(f"  token:       {'set' if token else 'not set (ROCKETCHAT_AUTH_TOKEN, in this profile)'}")
    print(f"  user id:     {'set' if user_id else 'not set (ROCKETCHAT_USER_ID, in this profile)'}")
    if username:
        print(f"  username:    {username}")
    if gate:
        print(f"  allow list:  on, {_allow_count(allow_path)} ({allow_path})")
    else:
        print(f"  allow list:  off (ROCKETCHAT_ALLOWLIST_FILE is not set); the file would be {allow_path}")
    print(f"  data folder: {paths.data_dir()}")
    print(f"  shell scrub: {'on' if get_bool(None, None, 'ROCKETCHAT_SCRUB_SHELL_ENV', True) else 'off'}")
    ignored = ignored_env_credentials()
    if ignored:
        print("  ignored:     " + ", ".join(ignored) + " set in the process environment but not in this "
              "profile. Credentials are read only from the profile: move them into its .env.")

    configured = bool(url and token and user_id)
    if not configured:
        print("Not configured. Run `hermes rocketchat setup` in this profile.")
        return 1
    if not check:
        print("Configured. Add --check to sign in and confirm.")
        return 0
    return _check(url, token, user_id)


def _allow_count(path: Path) -> str:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return f"{len(data.get('allow') or [])} people"
    except FileNotFoundError:
        return "file missing, so everyone is refused"
    except Exception:
        return "file unreadable, so everyone is refused"


def _check(url: str, token: str, user_id: str) -> int:
    request = urllib.request.Request(
        url.rstrip("/") + "/api/v1/me",
        headers={"X-Auth-Token": token, "X-User-Id": user_id, "Accept": "application/json"},
    )
    context = None
    if url.startswith("https://"):
        context = ssl.create_default_context()
        if not verify_tls():
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(request, timeout=15, context=context) as response:
            body = json.loads(response.read(1_000_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        reason = "the token or user id was refused" if exc.code in (401, 403) else f"HTTP {exc.code}"
        print(f"Sign-in failed: {reason}.")
        return 1
    except Exception as exc:
        print(f"Cannot reach {url}: {type(exc).__name__}: {getattr(exc, 'reason', exc)}")
        return 1
    name = body.get("username") or "?"
    roles = ", ".join(body.get("roles") or []) or "none"
    print(f"Signed in as @{name} (roles: {roles}).")
    return 0


# --------------------------------------------------------------------------- #
# allowlist: the same code as scripts/rc-allowlist.py, pointed at this profile
# --------------------------------------------------------------------------- #
def _load_script():
    spec = importlib.util.spec_from_file_location("rocketchat_rc_allowlist", _SCRIPT)
    if spec is None or spec.loader is None:  # pragma: no cover - broken install
        raise RuntimeError(f"cannot load {_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _allowlist(argv: List[str]) -> int:
    allow_path, source = paths.allowlist_file()
    audit_path = paths.audit_file(allow_path)
    if argv[:1] == ["path"]:
        print(f"allow list: {allow_path}")
        print(f"audit log:  {audit_path}")
        if source != "setting":
            print("The gate is off. To turn it on, add this line to the profile's .env, add at least "
                  "yourself with `hermes rocketchat allowlist add`, then restart the gateway:")
            print(f"  ROCKETCHAT_ALLOWLIST_FILE={allow_path}")
        return 0
    if not argv:
        argv = ["--help"]
    if argv[0] in ("add", "remove") and source == "default":
        paths.data_dir(create=True)
    if source != "setting" and argv[0] not in ("--help", "-h"):
        print(f"note: the allow list gate is off for this profile (see `hermes rocketchat allowlist path`); "
              f"working on {allow_path}", file=sys.stderr)
    module = _load_script()
    try:
        return int(module.main(["--file", str(allow_path), "--audit", str(audit_path), *argv]) or 0)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 2)
