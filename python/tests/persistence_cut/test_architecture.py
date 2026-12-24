"""Import direction of `atoms.persistence_cut`: above every engine layer, below no test."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.architecture_support import resolved_imports

SOURCE_ROOT = Path(__file__).parents[2] / "src" / "atoms"
LOWER_LAYERS = ("core", "fs", "store", "chain", "coordinator")


def _importers(layer: str, *targets: str) -> list[str]:
    """The modules of `layer` that import any of `targets` or a name beneath one."""
    paths = sorted((SOURCE_ROOT / layer).rglob("*.py"))
    assert paths, f"no source under {layer}: the scan would assert nothing"
    offenders = []
    for path in paths:
        relative = path.relative_to(SOURCE_ROOT)
        package = ".".join(("atoms", *relative.parts[:-1]))
        imported = resolved_imports(ast.parse(path.read_text(encoding="utf-8")), package=package)
        if any(name == target or name.startswith(f"{target}.") for name in imported for target in targets):
            offenders.append(str(relative))
    return offenders


def test_no_lower_layer_imports_persistence_cut() -> None:
    assert [path for layer in LOWER_LAYERS for path in _importers(layer, "atoms.persistence_cut")] == []


def test_persistence_cut_imports_no_test_code() -> None:
    assert _importers("persistence_cut", "tests", "pytest", "_pytest") == []
