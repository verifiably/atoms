"""Import direction of `atoms.persistence_cut`: above every engine layer, below no test."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.architecture_support import resolved_imports
from tests.test_fs_architecture import _MUTATING_OS, _os_attribute_references

TESTS_ROOT = Path(__file__).parents[1]
SOURCE_ROOT = TESTS_ROOT.parent / "src" / "atoms"
SUBPACKAGE = SOURCE_ROOT / "persistence_cut"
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


def test_only_rebuild_mutates_the_filesystem_directly() -> None:
    mutating = {
        path.name
        for path in SUBPACKAGE.rglob("*.py")
        for node in _os_attribute_references(path)
        if node.attr in _MUTATING_OS
    }
    assert mutating == {"rebuild.py"}


def test_only_projection_binds_a_volume() -> None:
    def naming(text: str) -> set[str]:
        return {
            path.name
            for path in SUBPACKAGE.rglob("*.py")
            if text in path.read_text(encoding="utf-8")
        }

    assert naming("AuditedBackend(") == {"projection.py"}
    assert naming("bind_project_volume") == {"projection.py"}
    assert naming("CERTIFIED_ALLOWLIST") == set()


def test_no_model_code_remains_in_tests() -> None:
    assert not (TESTS_ROOT / "persistence_model.py").exists()
    synthetic = ast.parse((TESTS_ROOT / "persistence_cut" / "synthetic.py").read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in ast.walk(synthetic)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
    }
    assert defined.isdisjoint({"Stream", "enumerate_cells", "reconstruct", "run_cell"})
