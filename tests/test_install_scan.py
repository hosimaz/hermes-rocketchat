"""Hermes' own install scan must call this plugin safe.

Hermes scans a plugin before every install and update. One HIGH finding makes the verdict "caution":
an update then waits for a person to approve it, so agents stop updating on their own.

Needs a Hermes checkout: ``HERMES_AGENT_DIR``, else ``~/.hermes/hermes-agent``. Skipped without one
that runs, unless ``HERMES_AGENT_DIR`` is set, as it is in CI.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HERMES = Path(os.environ.get("HERMES_AGENT_DIR") or Path.home() / ".hermes" / "hermes-agent").resolve()
# Its own process: the other tests put stand-ins for Hermes' modules in this one.
SCAN = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hermes_cli.plugins_install_scan import scan_plugin
result = scan_plugin(Path(sys.argv[2]))
print(json.dumps({"verdict": result.verdict, "blocking": [
    f"{f.severity} {f.pattern_id} {f.file}:{f.line} {f.match}"
    for f in result.findings if f.severity in ("high", "critical")]}))
"""


def test_hermes_scan_verdict_is_safe(tmp_path):
    if not (HERMES / "hermes_cli" / "plugins_install_scan.py").is_file():
        if os.environ.get("HERMES_AGENT_DIR"):
            pytest.fail(f"no Hermes install scan in {HERMES}")
        pytest.skip("no Hermes checkout")
    # What an install would get: the repository's files, without caches or virtual environments.
    listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            cwd=ROOT, capture_output=True, text=True, check=True).stdout
    tree = tmp_path / "plugin"
    for name in filter(None, listed.split("\0")):
        if (ROOT / name).is_file():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, tree / name, follow_symlinks=False)
    assert (tree / "plugin.yaml").is_file()

    own_python = HERMES / "venv" / "bin" / "python"
    out = subprocess.run([str(own_python if own_python.exists() else sys.executable), "-c", SCAN, str(HERMES), str(tree)],
                         cwd=tmp_path, env={**os.environ, "HERMES_HOME": str(tmp_path / "home")},
                         capture_output=True, text=True)
    if out.returncode and not os.environ.get("HERMES_AGENT_DIR"):
        pytest.skip(f"the Hermes checkout does not run here: {out.stderr.strip().splitlines()[-1:]}")
    assert out.returncode == 0, out.stderr
    report = json.loads(out.stdout.splitlines()[-1])
    assert report["verdict"] == "safe", "\n".join(report["blocking"])
