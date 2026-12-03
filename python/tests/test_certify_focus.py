"""The focused power-loss check rejects missing or partial installed bytes."""

from pathlib import Path

import pytest


def test_focus_prefix_requires_only_the_files_due_at_that_boundary(tmp_path: Path) -> None:
    from tools.certify.focus import _inspect_prefix

    assert _inspect_prefix(tmp_path, required=0) == []
    assert _inspect_prefix(tmp_path, required=1) == ["a/b/one is absent"]
    assert _inspect_prefix(tmp_path, required=2) == [
        "a/b/one is absent",
        "c/d/two is absent",
    ]
    first = tmp_path / "a/b/one"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"fir")
    assert _inspect_prefix(tmp_path, required=0) == ["a/b/one holds partial or wrong bytes"]
    first.write_bytes(b"first")
    assert _inspect_prefix(tmp_path, required=1) == []
    assert _inspect_prefix(tmp_path, required=2) == ["c/d/two is absent"]
    second = tmp_path / "c/d/two"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"second")
    assert _inspect_prefix(tmp_path, required=2) == []


def test_focus_mark_windows_include_the_exact_boundary_prefix() -> None:
    from tools.certify.focus import _mark_boundaries

    assert _mark_boundaries({"workload-begin": 2, "item-2-begin": 5, "returned": 8}, 10) == (5, 8)
    with pytest.raises(ValueError, match="marks"):
        _mark_boundaries({"workload-begin": 2, "returned": 8}, 10)
    with pytest.raises(ValueError, match="marks"):
        _mark_boundaries({"workload-begin": 2, "item-2-begin": 8, "returned": 8}, 10)
    with pytest.raises(ValueError, match="marks"):
        _mark_boundaries({"workload-begin": 2, "item-2-begin": 8, "returned": 11}, 10)
