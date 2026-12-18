"""Every relative import in a handler module names something that exists.

Handlers import their extractor inside the function body, so a missing name
is not caught when the module is registered: the runner advertises the facet,
the serve check counts it as served, and the task dead-letters on its first
run. `osm.Source.PBF.ExtractRoutes` was in that state from the initial import
until 2026-12 (`extract_routes` was never written), and 38 catalog workflows
reached it. This walks the AST of every handler module and checks each
relative `from .x import y` statically, wherever it appears.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
from pathlib import Path

import pytest

import osm_geocoder

ROOT = Path(osm_geocoder.__file__).parent


def _modules():
    for path in sorted((ROOT / "handlers").rglob("*.py")):
        if "tests" in path.parts or path.name.startswith("test_"):
            continue
        rel = path.relative_to(ROOT.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        yield path, ".".join(parts)


def _relative_imports():
    for path, modname in _modules():
        package = modname if path.name == "__init__.py" else modname.rpartition(".")[0]
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                target = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                for alias in node.names:
                    if alias.name != "*":
                        yield pytest.param(
                            target, alias.name, id=f"{modname}:{node.lineno}:{alias.name}"
                        )


@pytest.mark.parametrize("module,name", list(_relative_imports()))
def test_relative_import_resolves(module: str, name: str) -> None:
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as e:
        if e.name and not e.name.startswith("osm_geocoder"):
            pytest.skip(f"optional dependency {e.name} not installed")
        raise
    if hasattr(mod, name):
        return
    # `from .pkg import submodule`
    assert importlib.util.find_spec(f"{module}.{name}") is not None, (
        f"{module} has no attribute or submodule {name!r}"
    )
