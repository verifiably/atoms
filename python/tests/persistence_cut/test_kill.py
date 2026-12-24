"""Kill points: a consumer's child killed on each side of each stage, and shown to be.

A kill is accepted on three things: the wait status, the pointer a fresh reader recovers,
and the placement, which the child's own observer reports without being told the point.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import dataclasses
import json
import os
import pickle
import signal
import subprocess
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

import atoms.persistence_cut.kill as kill_module
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    CutRoot,
    KillPoint,
    Recording,
    Workload,
    allocate_workspace,
    arm_kill,
    kill_points,
    record,
)
from atoms.persistence_cut.sabotage import Sabotage
from atoms.persistence_cut.stages import derive_stages
from atoms.persistence_cut.stream import Barrier, Commit
from tests.fixtures.persistence_cut.publisher_child import NOT_REACHED
from tests.persistence_cut import publisher
from tests.persistence_cut.test_stages import STAGES
from tests.persistence_cut.test_sweep import FILES, NEXT, module_volume

PACKAGE_ROOT = Path(__file__).parents[2]
# A child runs for about a second; the bound only turns a hang into a failure.
CHILD_SECONDS = 120

# Every point of the stand-in, written out: both sides of each stage but `lease-acquired`.
POINTS = [(stage, side) for stage in STAGES if stage != "lease-acquired" for side in ("before", "after")]


def _recorded(volume: Path, *, fail_effect: int | None = None, sabotage: Sabotage | None = None) -> Recording:
    """The known-halts stand-in, whose prior pointer makes the two values distinct."""
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant="known-halts")
    return record(
        Workload(
            name="stand-in-known-halts",
            workspace=workspace,
            root=root,
            bystanders=(bystander,),
            act=lambda backend: publisher.publish(
                backend, root, bystander, FILES, NEXT, variant="known-halts"
            ),
        ),
        backend=select_backend(),
        # Made for this one call: `record` undoes all of it before returning.
        patcher=pytest.MonkeyPatch(),
        fail_effect=fail_effect,
        sabotage=sabotage,
    )


@pytest.fixture(scope="module")
def recording() -> Iterator[Recording]:
    with module_volume() as directory:
        yield _recorded(directory)


def _point(recording: Recording, stage: str, side: str) -> KillPoint:
    """The recording's own point, with its placement."""
    [found] = [point for point in kill_points(recording) if (point.stage, point.side) == (stage, side)]
    return found


# --- the child ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    """What one child left: its wait status, the observer's lines, and the pointer a fresh
    reader then recovered."""

    status: int
    events: tuple[str, ...]
    value: str | None
    stderr: str


def _seeded(volume: Path) -> tuple[CutRoot, CutRoot]:
    return publisher.build_seed(allocate_workspace(volume), variant="known-halts")


def _attempt(
    seeded: tuple[CutRoot, CutRoot],
    home: Path,
    point: KillPoint | None,
    *,
    files: Mapping[str, bytes] = FILES,
    pointer: str = NEXT,
    extra_leases: int = 0,
    other_lock: Path | None = None,
    read: bool = True,
) -> Attempt:
    """One child's act over `seeded`, with `point` armed in it."""
    root, bystander = seeded
    home.mkdir(exist_ok=True)
    reader, writer = os.pipe()
    with contextlib.closing(os.fdopen(reader, encoding="utf-8")) as lines:
        try:
            config = {
                "root": [str(root.project_root), str(root.metadata_root)],
                "bystander": [str(bystander.project_root), str(bystander.metadata_root)],
                "variant": "known-halts",
                "files": {name: content.decode() for name, content in files.items()},
                "pointer": pointer,
                "point": None if point is None else base64.b64encode(pickle.dumps(point)).decode(),
                "report": writer,
                "extra_leases": extra_leases,
                "other_lock": None if other_lock is None else str(other_lock),
            }
            child = subprocess.run(
                [sys.executable, "-m", "tests.fixtures.persistence_cut.publisher_child", json.dumps(config)],
                cwd=PACKAGE_ROOT,
                env={"PATH": os.environ["PATH"], "HOME": str(home)},
                pass_fds=(writer,),
                capture_output=True,
                text=True,
                timeout=CHILD_SECONDS,
                check=False,  # a killed child is the expected end
            )
        finally:
            os.close(writer)
        # The child is gone and the parent's end is closed, so this reads to the end.
        events = tuple(lines.read().splitlines())
    value = publisher.read_pointer(root) if read else None
    return Attempt(child.returncode, events, value, child.stderr)


# --- what a kill must show --------------------------------------------------------------------


def _implied(recording: Recording) -> list[tuple[str, str | None]]:
    """Every event the observer reports of the recorded act, in order, each with the stage
    whose own event it is.

    A store commit is `entered` then `committed`; a chain mark's flush and each close of
    the root's lock are `arrived` then `returned`.
    """
    marks = {stage.name: stage.position for stage in recording.stages if stage.kind == "mark"}
    flushes = {marks[name]: name for name in ("registration-durable", "settlement-durable")}
    calls = recording.stream.lock_calls
    closes = [call for call in calls if call.call == "close_fd"]
    # The hold that encloses the transaction, by its descriptor: another hold's close can
    # share the mark's position when nothing is recorded between them.
    held = [call for call in calls if call.call == "lock_exclusive" and call.position <= marks["lease-acquired"]]
    [released] = [index for index, call in enumerate(closes) if call.descriptor == held[-1].descriptor]
    implied: list[tuple[str, str | None]] = []

    def closed_by(position: int) -> None:
        while pending and closes[pending[0]].position <= position:
            stage = "lease-released" if pending.pop(0) == released else None
            implied.extend([("arrived lock-close", stage), ("returned lock-close", stage)])

    pending = list(range(len(closes)))
    for index, event in enumerate(recording.stream.events):
        closed_by(index)
        if type(event) is Commit:
            implied.extend([("entered", event.label), ("committed", event.label)])
        elif index + 1 in flushes:
            assert type(event) is Barrier
            stage = flushes[index + 1]
            implied.extend([("arrived chain-flush", stage), ("returned chain-flush", stage)])
    closed_by(len(recording.stream.events))
    return implied


def _expected_events(recording: Recording, point: KillPoint) -> tuple[str, ...]:
    """The implied list cut at the point: through the stage's own first event for `before`,
    and through its second, and nothing later, for `after`."""
    implied = _implied(recording)
    first = next(index for index, (_event, stage) in enumerate(implied) if stage == point.stage)
    assert implied[first + 1][1] == point.stage
    end = first + (1 if point.side == "before" else 2)
    return tuple(event for event, _stage in implied[:end])


def _expected_value(recording: Recording, point: KillPoint) -> str:
    """The prior pointer up to and including `before committed`, and the new one after."""
    names = [stage.name for stage in recording.stages]
    decided = names.index("committed")
    at = names.index(point.stage)
    return NEXT if at > decided or (at == decided and point.side == "after") else publisher.SEED_POINTER


def _faults(recording: Recording, point: KillPoint, attempt: Attempt) -> tuple[str, ...]:
    """Every way `attempt` is not a kill at `point`."""
    faults = []
    if attempt.status != -signal.SIGKILL:
        faults.append(f"status: the child ended {attempt.status}, not by SIGKILL: {attempt.stderr}")
    value = _expected_value(recording, point)
    if attempt.value != value:
        faults.append(f"pointer: a fresh reader saw {attempt.value!r}, not {value!r}")
    expected = _expected_events(recording, point)
    if attempt.events != expected:
        shared = len(os.path.commonprefix([list(expected), list(attempt.events)]))
        faults.append(
            f"placement: after {shared} events, expected {list(expected[shared:])}, "
            f"saw {list(attempt.events[shared:])}"
        )
    return tuple(faults)


# --- the points ---------------------------------------------------------------------------------


def test_kill_points_are_both_sides_of_every_commit_and_killable_mark(recording):
    points = kill_points(recording)

    # The literal list is what `test_a_kill_at_every_point` runs, one test for each, so
    # this is also what shows that every point is asked for and none twice.
    assert [(point.stage, point.side) for point in points] == POINTS
    assert len(set(POINTS)) == len(POINTS) == 2 * (len(recording.stages) - 1)
    assert "lease-acquired" in [stage.name for stage in recording.stages]


@pytest.mark.parametrize(("stage", "side"), POINTS, ids=lambda part: part)
def test_a_kill_at_every_point(ext4_volume, tmp_path, recording, stage, side):
    point = _point(recording, stage, side)

    attempt = _attempt(_seeded(ext4_volume), tmp_path / "home", point)

    assert _faults(recording, point, attempt) == ()


def test_an_unarmed_child_reports_the_recordings_event_order(ext4_volume, tmp_path, recording):
    attempt = _attempt(_seeded(ext4_volume), tmp_path / "home", None)

    assert attempt.status == 0, attempt.stderr
    assert attempt.events == tuple(event for event, _stage in _implied(recording))
    assert attempt.value == NEXT


@pytest.mark.parametrize(
    ("stage", "side"),
    [
        ("prepared", "before"),
        ("file-1-done", "after"),
        ("registration-durable", "before"),
        ("settlement-durable", "after"),
        ("lease-released", "before"),
    ],
    ids=lambda part: part,
)
def test_a_point_holds_in_a_cold_child(ext4_volume, tmp_path, recording, stage, side):
    """The child enters both roots' leases several times before the act, through the armed
    backend, so its call counts are not the parent's."""
    point = _point(recording, stage, side)

    attempt = _attempt(_seeded(ext4_volume), tmp_path / "home", point, extra_leases=3)

    assert _faults(recording, point, attempt) == ()


@pytest.mark.parametrize("side", ["before", "after"])
def test_another_lock_held_through_the_act_is_not_the_leases(ext4_volume, tmp_path, recording, side):
    point = _point(recording, "lease-released", side)

    attempt = _attempt(_seeded(ext4_volume), tmp_path / "home", point, other_lock=ext4_volume / "other")

    assert _faults(recording, point, attempt) == ()


@pytest.mark.parametrize("side", ["before", "after"])
def test_an_earlier_transactions_recovery_does_not_trigger_a_point(ext4_volume, tmp_path, recording, side):
    """The child first recovers a transaction another child left decided and unsettled,
    which commits `settlement-binding` too. The point is the act's own."""
    seeded = _seeded(ext4_volume)
    left = _attempt(
        seeded,
        tmp_path / "home",
        _point(recording, "committed", "after"),
        files={"earlier.txt": b"earlier"},
        pointer="earlier",
        read=False,
    )
    assert left.status == -signal.SIGKILL
    point = _point(recording, "settlement-binding", side)

    attempt = _attempt(seeded, tmp_path / "home", point, extra_leases=1)

    assert _faults(recording, point, attempt) == ()


def test_a_point_whose_stage_never_comes_is_no_kill(ext4_volume, tmp_path):
    attempt = _attempt(_seeded(ext4_volume), tmp_path / "home", KillPoint("rolling_back", "before"))

    assert attempt.status == NOT_REACHED, attempt.stderr
    assert attempt.value == NEXT


# --- a kill in the wrong place --------------------------------------------------------------------
#
# Each child is armed with one point and its evidence checked against another: what a
# misplacing `arm_kill` would leave.


def _misplaced(volume: Path, home: Path, recording: Recording, armed: KillPoint, checked: KillPoint):
    """The faults of a kill at `armed` checked as one at `checked`, with the attempt. The
    status and the pointer are what `checked` expects, so neither can give it away."""
    attempt = _attempt(_seeded(volume), home, armed)
    assert attempt.status == -signal.SIGKILL, attempt.stderr
    assert attempt.value == _expected_value(recording, checked)
    return _faults(recording, checked, attempt), attempt


@pytest.mark.parametrize(("armed", "checked"), [("before", "after"), ("after", "before")])
def test_a_kill_on_the_wrong_side_of_a_commit_is_caught(ext4_volume, tmp_path, recording, armed, checked):
    faults, _attempted = _misplaced(
        ext4_volume,
        tmp_path / "home",
        recording,
        _point(recording, "file-1-done", armed),
        _point(recording, "file-1-done", checked),
    )

    assert len(faults) == 1, faults
    assert faults[0].startswith("placement: ") and "committed" in faults[0]


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize(
    ("armed", "checked"),
    [("settlement-durable", "lease-released"), ("lease-released", "settlement-durable")],
)
def test_a_kill_at_the_wrong_flush_or_close_is_caught(ext4_volume, tmp_path, recording, armed, checked, side):
    faults, _attempted = _misplaced(
        ext4_volume,
        tmp_path / "home",
        recording,
        _point(recording, armed, side),
        _point(recording, checked, side),
    )

    assert len(faults) == 1, faults
    assert faults[0].startswith("placement: ") and "lock-close" in faults[0]


def _completions(events: tuple[str, ...]) -> list[str]:
    return [event for event in events if event.startswith(("committed", "returned"))]


def test_a_kill_before_the_effect_write_is_not_taken_for_one_after_it(ext4_volume, tmp_path, recording):
    """After `pointer-started` and before `pointer-done` the same transactions are
    committed and the same pointer is recovered, with the effect's write between them."""
    checked = _point(recording, "pointer-done", "before")

    faults, attempt = _misplaced(
        ext4_volume, tmp_path / "home", recording, _point(recording, "pointer-started", "after"), checked
    )

    expected = _expected_events(recording, checked)
    assert _completions(attempt.events) == _completions(expected)
    assert expected == (*attempt.events, "entered")
    assert len(faults) == 1, faults
    assert faults[0].endswith("expected ['entered'], saw []")


def test_a_kill_before_the_chain_write_is_not_taken_for_one_after_it(ext4_volume, tmp_path, recording):
    """After `prepared` and before `registration-durable` the same events are complete,
    with the chain entry's write between them."""
    checked = _point(recording, "registration-durable", "before")

    faults, attempt = _misplaced(
        ext4_volume, tmp_path / "home", recording, _point(recording, "prepared", "after"), checked
    )

    expected = _expected_events(recording, checked)
    assert _completions(attempt.events) == _completions(expected)
    assert expected == (*attempt.events, "arrived chain-flush")
    assert len(faults) == 1, faults
    assert faults[0].endswith("expected ['arrived chain-flush'], saw []")


# --- what can be armed ------------------------------------------------------------------------------


class _Untouched:
    """A patcher nothing may be installed through."""

    def setattr(self, target: object, name: str, value: object) -> None:
        raise AssertionError(f"a refused point patched {name}")

    def undo(self) -> None:
        raise AssertionError("a refused point undid the patcher")


@pytest.mark.parametrize("stage", ["registration-durable", "settlement-durable", "lease-released"])
def test_a_mark_point_without_its_placement_is_refused(recording, stage):
    point = KillPoint(stage, "before")
    assert point == _point(recording, stage, "before"), "a placement takes no part in equality"

    with pytest.raises(ValueError, match="placement"):
        arm_kill(point, backend=select_backend(), patcher=_Untouched())


def test_a_kill_at_the_leases_acquisition_is_refused():
    with pytest.raises(ValueError, match="lease-acquired"):
        arm_kill(KillPoint("lease-acquired", "after"), backend=select_backend(), patcher=_Untouched())


def test_a_side_other_than_before_or_after_is_refused():
    with pytest.raises(ValueError, match="during"):
        KillPoint("committed", "during")  # type: ignore[arg-type]


def test_a_rolled_back_recordings_points_count_from_its_own_commits(ext4_volume):
    """The settlement flush follows `rolled_back` there, and `committed` never comes."""
    recording = _recorded(ext4_volume, fail_effect=0)
    committed = _recorded(ext4_volume)

    def settlement(found: Recording) -> object:
        return dataclasses.asdict(_point(found, "settlement-durable", "before"))["_placement"]

    assert settlement(recording) == {"after": "rolled_back", "method": "flush_directory", "ordinal": 1}
    assert settlement(committed) == {"after": "committed", "method": "flush_directory", "ordinal": 1}
    assert not any(point.stage == "committed" for point in kill_points(recording))


def _with_barrier(recording: Recording, covered: frozenset) -> Recording:
    """`recording` with one more barrier between its `prepared` commit and the
    registration's flush."""
    stream = copy.copy(recording.stream)
    after = stream.commit_index("prepared") + 1
    stream.events = [*stream.events[:after], Barrier(covered), *stream.events[after:]]
    return dataclasses.replace(recording, stream=stream, stages=derive_stages(stream, recording.txid))


def test_only_directory_flushes_are_counted_and_an_unknown_one_is_refused(recording):
    stream = recording.stream
    chain = next(key for event in stream.events if type(event) is Barrier for key in event.covered if key[0] == "entry")
    directory = _with_barrier(recording, frozenset({("meta", chain[1], "mode")}))
    file = _with_barrier(recording, frozenset({("data", 0)}))
    unknown = _with_barrier(recording, frozenset())

    def ordinal(found: Recording) -> int:
        return dataclasses.asdict(_point(found, "registration-durable", "after"))["_placement"]["ordinal"]

    assert (ordinal(recording), ordinal(file), ordinal(directory)) == (1, 1, 2)
    with pytest.raises(ValueError, match="covered nothing"):
        kill_points(unknown)


class _Died(BaseException):
    pass


class _Flushes:
    """A backend that only counts its directory flushes."""

    def __init__(self) -> None:
        self.made = 0

    def flush_directory(self, fd: int) -> None:
        self.made += 1


@pytest.mark.parametrize(("side", "made"), [("before", 1), ("after", 2)])
def test_a_later_call_is_reached_by_its_ordinal(monkeypatch, side, made):
    """No recording of the stand-in holds two directory flushes before a chain mark, so the
    count is driven by hand here, with the kill an exception."""

    def kill(process: int, number: int) -> None:
        assert (process, number) == (os.getpid(), signal.SIGKILL)
        raise _Died

    monkeypatch.setattr(kill_module.os, "kill", kill)
    flushes = _Flushes()
    placement = kill_module._CountedCall("prepared", "flush_directory", 2)
    armed = kill_module._ArmedBackend(
        flushes,  # type: ignore[arg-type]
        KillPoint("registration-durable", side, placement),
    )
    armed.flush_directory(0)  # before the act: not counted
    flushes.made = 0
    armed.committing(None, "prepared")  # type: ignore[arg-type]
    armed.committed("prepared")
    armed.flush_directory(0)

    with pytest.raises(_Died):
        armed.flush_directory(0)

    assert flushes.made == made


def test_a_recording_with_a_swallowed_barrier_gives_no_points(ext4_volume):
    """Its stream lacks a flush the child will make, so a count from it is wrong."""
    arm = Sabotage(
        name="swallowed",
        scenario="stand-in",
        marker="swallowed",
        cut_label="committed",
        check=lambda designated: False,
        barrier=lambda stream, kind, covered: kind == "file",
        swallows=1,
    )

    with pytest.raises(ValueError, match="swallowed"):
        kill_points(_recorded(ext4_volume, sabotage=arm))
