"""Replay every power-loss prefix of the two-file ensure workload."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from atoms.fs.backend import Backend

__all__ = ("WORKLOADS",)

WORKLOADS = ("fresh", "retry-after-bucket", "reuse-unflushed")
_FILES = (("a/b/one", b"first"), ("c/d/two", b"second"))
_MARKS = ("workload-begin", "item-2-begin", "returned")


def _mark(label: str) -> None:
    subprocess.run(
        ["dmsetup", "message", "certify", "0", "mark", label],
        check=True,
        capture_output=True,
        text=True,
    )


class MarkingBackend:
    """Mark the first action on item two before dispatching it."""

    def __init__(self, inner: Backend, *, name: str, mark: str) -> None:
        self._inner = inner
        self._name = name
        self._mark = mark
        self.marked = False

    def __getattr__(self, operation: str):
        target = getattr(self._inner, operation)
        if not callable(target):
            return target

        def call(*args, **kwargs):
            if not self.marked and self._name in args:
                _mark(self._mark)
                self.marked = True
            return target(*args, **kwargs)

        return call


def _flush_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _prepare_fixture(project: Path, workload: str) -> None:
    if workload == "fresh":
        return
    bucket = project / "a" / "b"
    bucket.mkdir(parents=True)
    if workload == "retry-after-bucket":
        return

    for directory in (bucket, bucket.parent, project):
        _flush_directory(directory)
    temporary = project / "tmp-one"
    path, content = _FILES[0]
    with temporary.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    _flush_directory(project)
    temporary.rename(project / path)


def _mark_boundaries(marks: dict[str, int], log_entries: int) -> tuple[int, int]:
    if any(mark not in marks for mark in _MARKS):
        raise ValueError(f"focus marks are incomplete: {marks}")
    begin, item_two, returned = (marks[mark] for mark in _MARKS)
    if not 0 < begin < item_two < returned <= log_entries:
        raise ValueError(f"focus marks are out of order or outside the log: {marks}")
    return item_two, returned


def _inspect_prefix(project: Path, *, required: int) -> list[str]:
    violations: list[str] = []
    for index, (path, expected) in enumerate(_FILES):
        file = project / path
        try:
            mode = file.lstat().st_mode
        except FileNotFoundError:
            if index < required:
                violations.append(f"{path} is absent")
        except NotADirectoryError:
            violations.append(f"{path} has a non-directory ancestor")
        else:
            if not stat.S_ISREG(mode):
                violations.append(f"{path} is not a regular file")
            elif file.read_bytes() != expected:
                violations.append(f"{path} holds partial or wrong bytes")
    return violations
