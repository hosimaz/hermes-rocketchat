"""pytest plugin (loaded by pytest.ini) — Hermes never loads this file.

The plugin lives at the repository root, so the root holds an ``__init__.py``
and pytest would treat the checkout as a Python package and import that
``__init__.py`` on its own, where its relative imports cannot resolve. Collect
the root as a plain directory instead; ``tests/conftest.py`` binds the plugin
as ``plugins.rocketchat``.
"""
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def pytest_collect_directory(path, parent):
    if Path(path).resolve() == _ROOT:
        return pytest.Dir.from_parent(parent, path=path)
    return None
