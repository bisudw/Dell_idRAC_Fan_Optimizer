"""Packaging guard: every third-party import must be a *runtime* dependency.

The test venv also has the dev extras, so a package listed only under `dev` passes
every other test but crashes the installed service at import (httpx, Dec 2026).
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def _runtime_deps() -> set[str]:
    data = tomllib.loads((BACKEND / "pyproject.toml").read_text(encoding="utf-8"))
    # "uvicorn[standard]>=0.27" -> "uvicorn"
    return {re.split(r"[\[<>=!~ ;]", d, maxsplit=1)[0].lower().replace("-", "_")
            for d in data["project"]["dependencies"]}


def _imported_top_level() -> set[str]:
    names: set[str] = set()
    for path in (BACKEND / "fancontrol").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def test_all_third_party_imports_are_runtime_dependencies():
    third_party = {n for n in _imported_top_level()
                   if n not in sys.stdlib_module_names and n != "fancontrol"}
    missing = sorted(third_party - _runtime_deps())
    assert not missing, f"imported but not in [project].dependencies: {missing}"
