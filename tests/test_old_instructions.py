"""An older skill or command that uses a hidden key gets a note pointing at the plugin."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from plugins.rocketchat import old_instructions as old

KEY = "ROCKETCHAT_AUTH_TOKEN"


@pytest.fixture(autouse=True)
def hidden(monkeypatch):
    monkeypatch.setattr(old, "hidden_names", lambda: frozenset({KEY}))


def run(tool, args, result):
    return old.on_tool_execution(tool_name=tool, args=args, next_call=lambda a: result, session_id="s")


def test_opening_an_old_skill_adds_the_note():
    out = json.loads(run("skill_view", {"name": "old-skill"},
                         json.dumps({"success": True, "content": f'curl -H "Bearer ${KEY}"'})))
    assert KEY in out[old.NOTE_KEY] and old.INSTEAD in out[old.NOTE_KEY] and out["success"] is True


def test_the_plugins_own_skill_and_unrelated_skills_get_none():
    body = json.dumps({"content": f"{KEY} is empty in the terminal"})
    assert run("skill_view", {"name": old.OWN_SKILLS + "x"}, body) == body
    other = json.dumps({"content": f"{KEY}_OTHER and MY_{KEY}"})
    assert run("skill_view", {"name": "other"}, other) == other


@pytest.mark.parametrize("tool,arg,text", [
    ("terminal", "command", f'curl -H "Authorization: Bearer ${KEY}" https://x'),
    ("terminal", "command", f'echo "${{{KEY}:-none}}"'),
    ("terminal", "command", f"printenv {KEY}"),
    ("execute_code", "code", f'import os; k = os.environ["{KEY}"]'),
    ("execute_code", "code", f"import os; k = os.getenv('{KEY}')"),
    ("execute_code", "code", f"import os; k = os.environ.get('{KEY}')"),
])
def test_reading_the_key_adds_the_note(tool, arg, text):
    out = json.loads(run(tool, {arg: text}, '{"output": "401", "exit_code": 0}'))
    assert KEY in out[old.NOTE_KEY] and out["output"] == "401" and out["exit_code"] == 0


@pytest.mark.parametrize("command", [
    "ls", f"grep -rn {KEY} src/", f"{KEY}=test; echo ${KEY}", f"export {KEY}=test && run ${KEY}",
    f"set -a; . ./.env; curl ${KEY}", f"source .env && curl ${KEY}", f"echo ${KEY}_OTHER",
])
def test_other_commands_are_left_alone(command):
    assert run("terminal", {"command": command}, '{"output": "ok"}') == '{"output": "ok"}'


def test_results_stay_usable():
    args = {"command": f"echo ${KEY}"}
    note = old.note_for("terminal", args, "x")
    assert run("terminal", args, "plain") == f"plain\n\n[{note}]"
    once = run("terminal", args, '{"output": "a"}')
    assert run("terminal", args, once) == once  # not twice
    assert run("terminal", args, "[1]") == "[1]"
    image = {"_multimodal": True}
    assert run("terminal", args, image) is image


def test_a_failure_here_never_costs_the_result(monkeypatch):
    monkeypatch.setattr(old, "note_for", lambda *a: 1 / 0)
    assert run("terminal", {"command": "x"}, "result") == "result"


def test_a_failing_tool_call_still_fails():
    def boom(args):
        raise RuntimeError("tool failed")
    with pytest.raises(RuntimeError, match="tool failed"):
        old.on_tool_execution(tool_name="terminal", args={}, next_call=boom)


def test_registers_where_hermes_supports_it():
    calls = []

    class Ctx:
        def register_middleware(self, kind, callback):
            calls.append((kind, callback))
    old.register(Ctx())
    old.register(object())
    assert calls == [("tool_execution", old.on_tool_execution)]
    manifest = yaml.safe_load((Path(__file__).resolve().parent.parent / "plugin.yaml").read_text())
    assert manifest["provides_middleware"] == [kind for kind, _ in calls]


def test_the_copied_skill_of_this_plugin_gets_none_but_an_older_namesake_does():
    text = (Path(__file__).resolve().parent.parent / "skills" / "rocketchat" / "SKILL.md").read_text(encoding="utf-8")
    assert KEY in text
    body = json.dumps({"content": text})
    assert run("skill_view", {"name": "rocketchat"}, body) == body
    older = json.dumps({"content": f"curl -H 'X-Auth-Token: ${KEY}'"})
    assert old.NOTE_KEY in json.loads(run("skill_view", {"name": "rocketchat"}, older))
