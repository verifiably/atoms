"""Process interruption preserves whole ensured files and allows retry."""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

from atoms.coordinator.commands import EnsureRefused, append_intent, ensure_files
from atoms.fs.backend import Backend
from atoms.fs.linux import LinuxBackend
from tests.coordinator.test_ensure_files import RootArgs, _historical_id_without_workspace, _no_workspace, _root
from tests.fixtures.coordinator.ensure_child import FILES, ITEMS, PAYLOADS
from tests.fs_support import RecordingBackend

PYTHON_ROOT = Path(__file__).resolve().parents[2]
METHODS = (
    "mkdir_child",
    "create_exclusive",
    "write",
    "set_mode",
    "flush_file",
    "transfer_noclobber",
    "flush_directory",
)


class _CutRecording:
    def __init__(self, raw: Backend) -> None:
        self.backend = RecordingBackend(raw)
        self.failed: set[int] = set()

    def __getattr__(self, name: str):
        method = getattr(self.backend, name)
        if name not in METHODS:
            return method

        def call(*args, **kwargs):
            index = len(self.backend.events)
            try:
                return method(*args, **kwargs)
            except OSError:
                # KillingBackend cannot cut after a call that did not return.
                self.failed.add(index)
                raise

        return call


def _events(args: RootArgs) -> _CutRecording:
    raw, project, metadata, storage = args
    recorder = _CutRecording(raw)
    ensure_files(cast(Backend, recorder), project, metadata, storage, ITEMS, PAYLOADS)
    return recorder


def _kill(
    args: RootArgs, method: str, countdown: int, test_home: Path, *, ids: tuple[str, ...] = ()
) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "tests.fixtures.coordinator.ensure_child", args[1], args[2]],
        cwd=PYTHON_ROOT,
        env={
            "PATH": os.defpath,
            "HOME": str(test_home),
            "ATOMS_ENSURE_CONFIG": json.dumps(
                {"method": method, "countdown": countdown, "ids": ids or None}
            ),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == -signal.SIGKILL, (method, countdown, completed.stderr)


def _contents(project: str) -> tuple[bytes | None, ...]:
    targets = (Path(project) / path for path, _ in FILES)
    return tuple(target.read_bytes() if target.exists() else None for target in targets)


def _first_file_transfer(args: RootArgs) -> int:
    events = _events(args).backend.events
    first_publish = events.index("transfer_noclobber:0->one")
    return sum(event.startswith("transfer_noclobber:") for event in events[: first_publish + 1])


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("sign", [1, -1], ids=["before", "after"])
def test_a_kill_at_every_backend_call_leaves_whole_or_absent_and_a_second_call_completes(
    coordinator_on, monkeypatch, tmp_path, method, sign
):
    trace = _events(_root(coordinator_on, monkeypatch))
    indices = [i for i, event in enumerate(trace.backend.events) if event.split(":")[0] == method]
    assert indices
    expected = tuple(data for _, data in FILES)

    for occurrence, index in enumerate(indices, start=1):
        if sign < 0 and index in trace.failed:
            continue
        args = _root(coordinator_on, monkeypatch)
        raw, project, metadata, storage = args
        _kill(args, method, sign * occurrence, tmp_path)
        before = _contents(project)
        assert all(actual is None or actual == data for actual, data in zip(before, expected))
        installed = ensure_files(raw, project, metadata, storage, ITEMS, PAYLOADS)
        assert installed == tuple(path for (path, _), data in zip(FILES, before) if data is None)
        assert _contents(project) == expected
        _no_workspace(metadata)
        assert {child.name for child in Path(project).iterdir()} == {".#~chain", "a", "c"}
        assert sorted(
            str(path.relative_to(project))
            for path in Path(project).rglob("*")
            if ".#~" not in path.relative_to(project).parts[0]
        ) == ["a", "a/b", "a/b/one", "c", "c/d", "c/d/two"]


def test_a_kill_with_a_staged_file_does_not_break_the_next_lease_entry(coordinator_on, monkeypatch, tmp_path):
    occurrence = _first_file_transfer(_root(coordinator_on, monkeypatch))
    args = _root(coordinator_on, monkeypatch)
    _kill(args, "transfer_noclobber", occurrence, tmp_path)
    staged = tuple((Path(args[2]) / "staging").glob("*/*"))
    assert len(staged) == 1 and staged[0].read_bytes() == FILES[0][1]
    raw, project, metadata, storage = args
    assert append_intent(raw, project, metadata, storage, b"after interrupted placement")
    _no_workspace(metadata)


def test_interrupted_ensure_skips_a_retained_id_and_retry_reclaims_its_stage(
    coordinator_on, monkeypatch, tmp_path
):
    trace_args = _root(coordinator_on, monkeypatch)
    _historical_id_without_workspace(trace_args)
    occurrence = _first_file_transfer(trace_args)
    args = _root(coordinator_on, monkeypatch)
    raw, project, metadata, storage = args
    historical = _historical_id_without_workspace(args)
    # The first transfer runs only after the first file is staged and flushed.
    _kill(args, "transfer_noclobber", occurrence, tmp_path, ids=(historical, "fresh"))

    staged = tuple((Path(metadata) / "staging").glob("*/*"))
    assert len(staged) == 1 and staged[0].read_bytes() == FILES[0][1]
    assert staged[0].parent.name == "fresh"
    assert ensure_files(raw, project, metadata, storage, ITEMS, PAYLOADS) == tuple(
        path for path, _ in FILES
    )
    assert _contents(project) == tuple(data for _, data in FILES)
    _no_workspace(metadata)


def test_a_failure_after_publication_is_a_failure_and_a_second_call_completes(coordinator_on, monkeypatch):
    raw, project, metadata, storage = _root(coordinator_on, monkeypatch)
    path, content = FILES[0]
    live = Path(project) / path
    flush = LinuxBackend.flush_directory
    failed = False
    flushed_retry_parent = False

    def fail_after_publish(self, fd):
        nonlocal failed, flushed_retry_parent
        if live.exists() and os.fstat(fd).st_ino == live.parent.stat().st_ino:
            if not failed:
                failed = True
                raise OSError(errno.EIO, "cut at the published file's directory flush")
            flushed_retry_parent = True
        return flush(self, fd)

    monkeypatch.setattr(LinuxBackend, "flush_directory", fail_after_publish)
    with pytest.raises(OSError, match="published file's directory flush") as caught:
        ensure_files(raw, project, metadata, storage, ITEMS[:1], PAYLOADS)
    assert not isinstance(caught.value, EnsureRefused)
    assert live.read_bytes() == content
    assert ensure_files(raw, project, metadata, storage, ITEMS[:1], PAYLOADS) == ()
    assert flushed_retry_parent
    _no_workspace(metadata)
