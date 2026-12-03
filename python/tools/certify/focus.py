"""Replay every power-loss prefix of the two-file ensure workload."""

from __future__ import annotations

import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import cast

import pytest

from atoms.coordinator.commands import ensure_files
from atoms.fs.backend import Backend
from atoms.fs.linux import LinuxBackend
from atoms.fs.volume import FeatureMasks, StorageProfile
from tests.capture_support import DictPayloads, digest_of, state_of
from tests.exerciser import scenario, setup_clean

from .guest_init import _emit, _log_entries, _mark, _record_workload, _replayed_volume

__all__ = ("WORKLOADS", "run_guest")

WORKLOADS = ("fresh", "retry-after-bucket", "reuse-unflushed")
_FILES = (("a/b/one", b"first"), ("c/d/two", b"second"))
_MARKS = ("workload-begin", "item-2-begin", "returned")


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


def run_guest(
    work: Path,
    data_device: Path,
    log_device: Path,
    workload: str,
    masks: FeatureMasks,
    mount_options: str,
) -> dict[str, object]:
    if workload not in WORKLOADS:
        raise ValueError(f"unknown focus workload {workload!r}")
    raw = LinuxBackend()
    storage = StorageProfile(profile_id="flush-honoring-disk.v1")

    with pytest.MonkeyPatch.context() as monkeypatch:

        def setup(volume: Path) -> None:
            project = volume / "project"
            project.mkdir()
            setup_clean(
                scenario("minimal-create"),
                (raw, str(project), str(volume / "metadata"), storage),
                monkeypatch,
            )

        def ensure(volume: Path) -> None:
            project = volume / "project"
            _prepare_fixture(project, workload)
            _mark("workload-begin")
            marked = MarkingBackend(raw, name="c", mark="item-2-begin")
            ensure_files(
                cast(Backend, marked),
                str(project),
                str(volume / "metadata"),
                storage,
                tuple((path, state_of(data)) for path, data in _FILES),
                DictPayloads({digest_of(data): data for _, data in _FILES}),
            )
            if not marked.marked:
                raise RuntimeError("item two was never marked")
            _mark("returned")

        trace = _record_workload(work, data_device, log_device, masks, mount_options, setup, ensure)

    marks: dict[str, int] = {}
    entries = _log_entries(log_device, marks=marks)
    item_two, returned = _mark_boundaries(marks, len(entries))
    windows = {"before_item_2": 0, "item_2_to_return": 0, "after_return": 0}
    violations: list[str] = []
    names: set[Path] = set()
    prefixes = len(entries) + 1
    for prefix in range(prefixes):
        if prefix >= returned:
            name, required = "after_return", 2
        elif prefix >= item_two:
            name, required = "item_2_to_return", 1
        else:
            name, required = "before_item_2", 0
        with _replayed_volume(trace, log_device, prefix, names) as volume:
            found = _inspect_prefix(volume / "project", required=required)
        violations.extend(f"prefix {prefix}: {text}" for text in found)
        windows[name] += 1
        _emit({"progress": {"workload": workload, "prefix": prefix, "prefixes": prefixes}})
    return {
        "workload": workload,
        "configuration": asdict(trace.configuration),
        "storage": storage.profile_id,
        "marks": {key: marks[key] for key in _MARKS},
        "windows": windows,
        "prefixes": prefixes,
        "violations": len(violations),
        "violation_details": violations,
        **trace.harness,
    }
