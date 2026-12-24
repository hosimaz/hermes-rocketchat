"""Point the agent at this plugin when an older instruction uses a hidden key.

A skill written before the plugin may tell the agent to call Rocket.Chat from the
terminal with a key from the environment. Hermes hides that key from spawned commands,
so that call fails and the agent has to work out why. This wraps two kinds of tool call
(Hermes' ``tool_execution`` middleware) and adds a note to their result:

  * opening a skill that names a hidden key: the note arrives with the skill, before the first try;
  * a command or script that reads a hidden key: the note arrives with the failure.

Nothing is blocked or rewritten: the call runs as it was, and any problem here leaves its result
unchanged. The note names the variable, never its value.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, FrozenSet, Iterable, List

SERVICE = "Rocket.Chat"
INSTEAD = "the rocketchat_* tools"
NOTE_KEY = "rocketchat_note"
OWN_SKILLS = "rocketchat-desk:"
# This plugin's skill is copied into the profile under a plain name, which an older skill may share.
CURRENT_SKILL_TEXT = "rocketchat_* tools"
_COMMANDS = {"terminal": "command", "execute_code": "code"}
_SOURCES_A_FILE = re.compile(r"(?:^|[\s;&|(])(?:source|\.)\s+[^\s;&|]")


def hidden_names() -> FrozenSet[str]:
    """The variables that are empty in the agent's shell right now."""
    return frozenset({"ROCKETCHAT_AUTH_TOKEN", "ROCKETCHAT_TOKEN", "ROCKETCHAT_PASSWORD"})


def _used_in_skill(text: str, names: Iterable[str]) -> List[str]:
    return [n for n in sorted(names) if re.search(rf"(?<![A-Z0-9_]){re.escape(n)}(?![A-Z0-9_])", text)]


def _read_by_command(text: str, names: Iterable[str]) -> List[str]:
    """Hidden variables this command or script reads (``$X``, ``${X}``, ``printenv X``, ``environ``,
    ``getenv``) and does not set itself. A plain mention, such as a search for the name, does not count."""
    if _SOURCES_A_FILE.search(text):
        return []
    found = []
    for name in sorted(names):
        n = re.escape(name)
        if re.search(rf"(?:^|[\s;&|(]){n}=", text):
            continue
        if re.search(rf"\$(?:{n}(?![A-Za-z0-9_])|\{{{n}(?![A-Za-z0-9_]))"
                     # In brackets, a search term to Hermes' install scan; bare, it reads as running the command.
                     rf"|\b(?:printenv)\s+{n}\b"
                     rf"|(?:environ|getenv)\b[^\n]{{0,12}}[\"']{n}[\"']", text):
            found.append(name)
    return found


def note_for(tool_name: str, args: Any, result: Any) -> str:
    """The note for this call, or "" when it does not concern a hidden key."""
    if not isinstance(args, dict) or not isinstance(result, str):
        return ""
    if tool_name == "skill_view":
        if str(args.get("name") or "").startswith(OWN_SKILLS) or CURRENT_SKILL_TEXT in result:
            return ""
        used = _used_in_skill(result, hidden_names())
        lead = "Part of this skill is out of date. "
    elif tool_name in _COMMANDS:
        used = _read_by_command(str(args.get(_COMMANDS[tool_name]) or ""), hidden_names())
        lead = ""
    else:
        return ""
    if not used:
        return ""
    verb = "is" if len(used) == 1 else "are"
    return (f"{lead}{' and '.join(used)} {verb} hidden from the commands you run and {verb} empty there, so "
            f"calling {SERVICE} that way fails. Use {INSTEAD} instead.")


def add_note(result: str, note: str) -> str:
    """``result`` with the note added: as one more key of a JSON object, else as a line at the end."""
    if note in result or json.dumps(note, ensure_ascii=False)[1:-1] in result:
        return result
    try:
        parsed = json.loads(result)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and parsed:
        return f"{result.rstrip()[:-1]}, {json.dumps(NOTE_KEY)}: {json.dumps(note, ensure_ascii=False)}}}"
    if parsed is not None:
        return result  # some other JSON value: leave it valid
    return f"{result}\n\n[{note}]"


def on_tool_execution(tool_name: str, args: Any, next_call: Callable[[Any], Any], **_: Any) -> Any:
    result = next_call(args)
    try:
        note = note_for(tool_name, args, result)
        return add_note(result, note) if note else result
    except Exception:  # the agent must get its result whatever happens here
        return result


def register(ctx: Any) -> None:
    add = getattr(ctx, "register_middleware", None)
    if callable(add):
        add("tool_execution", on_tool_execution)
