"""Sweeping a recording in place: the verdict, what each position was owed, and what a
state that could not be observed does to it."""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import importlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from atoms.chain.errors import ChainStateInvalid
from atoms.core.effects import CreateDirectory, occurrences
from atoms.core.errors import TransactionHalted
from atoms.core.scratch import CHAIN_LEAF, scratch_leaf
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    Cell,
    CutPolicy,
    CutRoot,
    Position,
    Recording,
    SweepReport,
    Workload,
    allocate_workspace,
    enumerate_cells,
    record,
    sweep,
)
from atoms.persistence_cut.judge import CellResult, hook_outcome
from atoms.persistence_cut.sabotage import Sabotage
from atoms.persistence_cut.state import durable_state
from atoms.persistence_cut.sweep import (
    ConsumerDisagreement,
    check_recording,
    in_place_roots,
    sweep_cells,
)
from atoms.store.errors import MetadataStoreInvalid
from atoms.store.workspace import WORK_PARENT
from tests.fs_support import ext4_volume_or_skip_reason
from tests.persistence_cut import publisher

# The package exports the function under the module's own name, so the module is fetched
# by its path.
sweep_module = importlib.import_module("atoms.persistence_cut.sweep")

FILES = {"a.txt": b"alpha", "b.txt": b"beta", "c.txt": b"gamma"}
NEXT = "next"
BOUNDARY = CutPolicy(pre_record="boundary")

_SHARED = "the caller's own value"


def recorded(volume: Path, *, sabotage: Sabotage | None = None, bystanders: bool = True) -> Recording:
    """One recording of the clean stand-in in a fresh workspace under `volume`.

    With `bystanders=False` the workload declares none: the act enters the root's own
    lease where it would have entered the bystander's.
    """
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant="clean")
    entered = bystander if bystanders else root
    workload = Workload(
        name="stand-in-clean",
        workspace=workspace,
        root=root,
        bystanders=(bystander,) if bystanders else (),
        act=lambda backend: publisher.publish(backend, root, entered, FILES, NEXT, variant="clean"),
    )
    # A patcher made for this one call: `record` undoes all of it before returning.
    return record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch(), sabotage=sabotage)


def owed(position: Position) -> str | None:
    """What a reader of the clean stand-in is owed: the new pointer once the act is
    decided, and no pointer before."""
    return NEXT if position.decided else None


def swept(recording: Recording, *, observe=publisher.read_pointer, expect=owed, **options) -> SweepReport:
    """The public sweep of a stand-in recording, in place, under the boundary policy."""
    return sweep(
        recording,
        observe=observe,
        expect=expect,
        storage=publisher.STORAGE,
        allowlist=publisher.volume_allowlist(recording.workload.root),
        # A patcher made for this one call: `sweep` undoes all of it before returning.
        patcher=options.pop("patcher", None) or pytest.MonkeyPatch(),
        policy=options.pop("policy", BOUNDARY),
        **options,
    )


def swept_cells(
    recording: Recording,
    cells: tuple[Cell, ...],
    *,
    observe=publisher.read_pointer,
    expect=owed,
    earlier: bool = True,
    after_rebuild=None,
    on_result=None,
) -> SweepReport:
    """Some cells of a stand-in recording through the internal sweep, in place, as the
    public sweep runs them: the two fidelity checks first, their seed records passed on."""
    roots = in_place_roots(recording)
    allowlist = publisher.volume_allowlist(recording.workload.root)
    records = check_recording(recording, roots, storage=publisher.STORAGE, allowlist=allowlist)
    return sweep_cells(
        recording.stream,
        cells,
        txid=recording.txid,
        roots=roots,
        observe=observe,
        expect=expect,
        storage=publisher.STORAGE,
        allowlist=allowlist,
        patcher=pytest.MonkeyPatch(),
        earlier_records=records if earlier else None,
        after_rebuild=after_rebuild,
        on_result=on_result,
    )


def stage_position(recording: Recording, name: str) -> int:
    return next(stage.position for stage in recording.stages if stage.name == name)


def cells_at(recording: Recording, stage: str) -> tuple[Cell, ...]:
    """Every cell whose first position is labelled `stage`, under the boundary policy."""
    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
    found = tuple(cell for cell in cells if cell.positions[0].stage == stage)
    assert found, f"no cell begins at {stage}"
    return found


@pytest.fixture
def volume(ext4_volume) -> Path:
    return ext4_volume


@dataclass
class CleanSweep:
    """One whole honest sweep of the clean stand-in, with what its hooks were given."""

    recording: Recording
    cells: tuple[Cell, ...]
    accounting: object
    report: SweepReport
    observed: list[object] = field(default_factory=list)
    expected: list[Position] = field(default_factory=list)
    shared_after: str = ""
    beside: bytes = b""
    inside: bytes = b""


@contextlib.contextmanager
def module_volume() -> Iterator[Path]:
    """A directory on the ext4 test volume for a module-scoped fixture, which cannot take
    the function-scoped `ext4_volume`."""
    base, reason = ext4_volume_or_skip_reason()
    if base is None:
        pytest.skip(reason)
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as directory:
        yield Path(directory)


@pytest.fixture(scope="module")
def clean_sweep() -> Iterator[CleanSweep]:
    """The stand-in's honest sweep, run once for the module: the hooks note what they
    were given, and a caller's patch on the patcher shows whether `sweep` undid it."""
    with module_volume() as directory:
        recording = recorded(directory)
        cells, accounting = enumerate_cells(recording, policy=BOUNDARY)
        beside = directory / "beside-the-workspace"
        beside.write_bytes(b"beside the workspace")
        inside = recording.workload.workspace.path / "inside-the-workspace"
        inside.write_bytes(b"inside the workspace")
        found = CleanSweep(recording, cells, accounting, report=None)  # type: ignore[arg-type]

        def observe(root: CutRoot) -> str | None:
            value = publisher.read_pointer(root)
            found.observed.append(value)
            return value

        def expect(position: Position) -> str | None:
            found.expected.append(position)
            return owed(position)

        patcher = pytest.MonkeyPatch()
        patcher.setattr(f"{__name__}._SHARED", "patched by the caller")
        found.report = swept(recording, observe=observe, expect=expect, patcher=patcher)
        found.shared_after = _SHARED
        found.beside = beside.read_bytes() if beside.exists() else b""
        found.inside = inside.read_bytes() if inside.exists() else b""
        yield found


# --- the honest sweep ------------------------------------------------------------------


def test_the_clean_stand_in_sweeps_to_zero_violation(clean_sweep):
    report = clean_sweep.report

    assert report.disagreements == ()
    assert report.second_pass_violations == ()
    assert report.side_assertion_failures == ()
    assert report.consumer_disagreements == ()
    assert report.unobserved == ()
    assert report.residue == ()
    assert report.verdict == "zero-violation"
    assert report.tier == "model"


def test_the_report_counts_positions_and_recoveries_apart(clean_sweep):
    report, accounting = clean_sweep.report, clean_sweep.accounting

    assert report.unique_recoveries == accounting.cells == len(clean_sweep.cells)
    assert report.positions_covered == accounting.positions_covered
    assert report.positions_covered > report.unique_recoveries
    assert (report.cells, report.deduped) == (accounting.cells, accounting.deduped)
    assert report.left_out == accounting.left_out
    assert sum(report.left_out.values()) > 0, "the boundary policy left nothing out"
    # Two calls of the hook per state, one evaluation of `expect` per position.
    assert len(clean_sweep.observed) == 2 * report.unique_recoveries
    assert len(clean_sweep.expected) == report.positions_covered


def test_every_stage_and_mark_is_covered(clean_sweep):
    recording, report = clean_sweep.recording, clean_sweep.report
    coverage = {stage.name: stage for stage in report.stages}

    assert list(coverage) == ["seed", *(stage.name for stage in recording.stages)]
    assert all(stage.positions > 0 for stage in report.stages), report.stages
    labelled = [position.stage for cell in clean_sweep.cells for position in cell.positions]
    assert coverage["prepared"].positions == labelled.count("prepared")
    assert {name for name, stage in coverage.items() if stage.ordering_only} == {
        "lease-acquired",
        "lease-released",
    }
    # No position is labelled `detach`: it shares its cuts with `lease-released`, whose
    # name they take, and is covered by them.
    assert {name for name, stage in coverage.items() if stage.co_located} == {"detach", "lease-released"}
    assert "detach" not in labelled
    assert coverage["detach"].positions == coverage["lease-released"].positions == labelled.count("lease-released")


def test_the_first_cell_is_the_seed_world_and_observes_no_pointer(clean_sweep):
    recording = clean_sweep.recording

    assert clean_sweep.expected[0].cut == recording.first_cut
    assert clean_sweep.expected[0].stage == "seed"
    assert clean_sweep.observed[:2] == [None, None]


def test_expect_is_evaluated_at_the_ordering_only_lease_released_position(clean_sweep):
    recording = clean_sweep.recording
    released = next(stage for stage in recording.stages if stage.name == "lease-released")
    assert released.ordering_only

    at_release = [position for position in clean_sweep.expected if position.stage == "lease-released"]

    assert at_release, "no position at lease-released reached expect"
    assert all(position.decided for position in at_release)
    assert min(position.cut for position in at_release) == released.position


def test_the_no_record_positions_are_the_positions_before_prepared(clean_sweep):
    report = clean_sweep.report
    prepared = stage_position(clean_sweep.recording, "prepared")
    before = sum(1 for cell in clean_sweep.cells for position in cell.positions if position.cut < prepared)

    assert before > 0
    assert report.positions_before_record == before
    assert report.no_record_positions == before


def test_sweep_undoes_every_patch_on_the_patcher_it_was_given(clean_sweep):
    assert clean_sweep.shared_after == "the caller's own value"


def test_a_completed_sweep_touches_nothing_beside_its_roots(clean_sweep):
    assert clean_sweep.beside == b"beside the workspace"
    assert clean_sweep.inside == b"inside the workspace"


def test_the_report_serialises_to_json(clean_sweep):
    document = json.loads(json.dumps(clean_sweep.report.to_json()))

    assert document["verdict"] == "zero-violation"
    assert document["tier"] == "model"
    assert document["positions_covered"] == clean_sweep.report.positions_covered
    assert [stage["name"] for stage in document["stages"]][:2] == ["seed", "lease-acquired"]
    assert document["unobserved"] == []


def test_a_report_of_values_that_cannot_be_copied_serialises(clean_sweep):
    """A consumer's values are its own: one that holds a lock is written by its `repr`."""
    position = Position(cut=3, survivors=frozenset(), stage="prepared", decided=False, identity=None)
    held = threading.Lock()
    report = dataclasses.replace(
        clean_sweep.report, consumer_disagreements=(ConsumerDisagreement(position, held, None),)
    )

    document = json.loads(json.dumps(report.to_json()))

    assert [(entry["expected"], entry["observed"]) for entry in document["consumer_disagreements"]] == [
        (repr(held), "None")
    ]
    assert document["cells"] == report.cells


# --- what a no-record state owes ---------------------------------------------------------


def test_a_no_record_state_leaves_every_effect_path_as_the_seed_had_it(volume):
    """The remainder set of the residue rule is empty: where the act has no record, every
    path its effects name is exactly as the seed had it."""
    recording = recorded(volume)
    cells = cells_at(recording, "lease-acquired")[:3]
    seed = durable_state(recording.stream, recording.first_cut).tree
    paths = [f"project/{occurrence.path}" for effect in recording.effects for occurrence in occurrences(effect)]
    results: list[CellResult] = []

    report = swept_cells(recording, cells, on_result=lambda cell, result: results.append(result))

    assert len(paths) == len(FILES) + 2
    assert len(results) == len(cells)
    assert report.no_record_positions == report.positions_covered
    for result in results:
        assert result.projection is None
        assert [result.world.get(path) for path in paths] == [seed.get(path) for path in paths]
        assert [result.world.get(path) for path in paths] == [None] * len(paths)
    assert report.residue == ()
    assert report.verdict == "zero-violation"


# --- states that could not be observed ---------------------------------------------------


def _deny_the_chain(project_root: Path, metadata_root: Path) -> None:
    os.chmod(project_root / CHAIN_LEAF, 0)


def test_an_explained_refusal_makes_the_verdict_inconclusive(volume):
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-done")[0]

    report = swept_cells(recording, (cell,), after_rebuild=_deny_the_chain)

    assert report.refused_cells == 1
    assert [(entry.identity, entry.cut, entry.kind) for entry in report.unobserved] == [
        (position.identity, position.cut, "refusal") for position in cell.positions
    ]
    assert all(entry.reason for entry in report.unobserved)
    assert report.side_assertion_failures == ()
    assert report.second_pass_violations == ()
    assert report.consumer_disagreements == ()
    assert report.verdict == "inconclusive"


def test_an_unexplained_refusal_is_a_violation(volume):
    """A refusal no inaccessible leaf of the rebuilt world explains is a failure, not an
    accepted outcome."""
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-done")[0]

    def refusing(root: CutRoot) -> str | None:
        raise PermissionError(errno.EACCES, "denied for no reason the world shows")

    report = swept_cells(recording, (cell,), observe=refusing)

    assert len(report.side_assertion_failures) == 1
    assert "unexplained refusal" in report.side_assertion_failures[0]
    assert report.verdict == "violation"


def _halting_cell(recording: Recording) -> tuple[Cell, Callable[[Path, Path], None]]:
    """A state in which one of the act's files is published and the next is staged whole,
    with the callable that forces recovery to halt there: it gives the staged file other
    bytes of the same length, which recovery can attribute to nothing."""
    staging = f"project/{scratch_leaf(recording.txid, 'file-1', 'staging')}"
    cell = next(
        cell
        for cell in cells_at(recording, "file-1-started")
        if cell.state.tree.get(staging, (None, None))[1] == FILES["b.txt"]
    )
    run = next(effect.path for effect in recording.effects if isinstance(effect, CreateDirectory))
    assert cell.state.tree[f"project/{run}/a.txt"][1] == FILES["a.txt"], "the act's content is not at its path"

    def corrupt(project_root: Path, metadata_root: Path) -> None:
        (project_root / scratch_leaf(recording.txid, "file-1", "staging")).write_bytes(b"BETA")

    return cell, corrupt


def test_a_halted_state_is_not_residue(volume):
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)

    report = swept_cells(recording, (cell,), after_rebuild=corrupt)

    assert report.halted_cells == report.plan_halted_cells == 1
    assert [(entry.identity, entry.cut, entry.kind) for entry in report.unobserved] == [
        (position.identity, position.cut, "halt") for position in cell.positions
    ]
    assert report.residue == ()
    assert report.disagreements == ()
    assert report.side_assertion_failures == ()
    assert report.consumer_disagreements == ()
    assert report.verdict == "inconclusive"


def test_a_halted_act_leaves_an_earlier_record_unchanged(volume):
    """The seed's settled transaction compares equal in a state where the act halted and
    so stays active: the comparison is of each record, not of the store's activity."""
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)
    roots = in_place_roots(recording)
    allowlist = publisher.volume_allowlist(recording.workload.root)
    earlier = check_recording(recording, roots, storage=publisher.STORAGE, allowlist=allowlist)
    assert len(earlier) == 1 and recording.txid not in earlier
    results: list[CellResult] = []

    report = sweep_cells(
        recording.stream,
        (cell,),
        txid=recording.txid,
        roots=roots,
        observe=publisher.read_pointer,
        expect=owed,
        storage=publisher.STORAGE,
        allowlist=allowlist,
        patcher=pytest.MonkeyPatch(),
        earlier_records=earlier,
        after_rebuild=corrupt,
        on_result=lambda cell, result: results.append(result),
    )

    assert report.halted_cells == 1
    assert results[0].projection is not None and results[0].projection[5] is True, "the act is not active"
    assert report.side_assertion_failures == ()
    assert report.verdict == "inconclusive"


# --- the hook ----------------------------------------------------------------------------


def test_the_public_sweep_always_projects_the_acts_txid(volume, monkeypatch):
    recording = recorded(volume)
    passed: dict[str, object] = {}

    def noting(stream, cells, **options) -> SweepReport:
        passed.update(options, stream=stream, cells=cells)
        return SweepReport(cells=len(cells), positions_covered=sum(len(c.positions) for c in cells))

    monkeypatch.setattr(sweep_module, "sweep_cells", noting)

    report = swept(recording)

    cells, accounting = enumerate_cells(recording, policy=BOUNDARY)
    assert passed["txid"] == recording.txid
    assert passed["txid"] is not None
    assert passed["stream"] is recording.stream
    assert len(passed["cells"]) == len(cells)  # type: ignore[arg-type]
    assert passed.get("after_rebuild") is None
    assert isinstance(passed["earlier_records"], dict) and len(passed["earlier_records"]) == 1
    assert (report.deduped, report.left_out) == (accounting.deduped, accounting.left_out)


def test_a_hook_exception_that_is_neither_a_halt_nor_a_refusal_fails_the_cell(volume):
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-done")[0]

    def broken(root: CutRoot) -> str | None:
        raise RuntimeError("the consumer's own fault")

    report = swept_cells(recording, (cell,), observe=broken)

    assert report.failed_cells == 1
    assert report.unobserved == ()
    assert len(report.side_assertion_failures) == 1
    assert "RuntimeError: the consumer's own fault" in report.side_assertion_failures[0]
    assert report.verdict == "violation"


def test_a_second_pass_change_is_reported(volume):
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-done")[0]
    calls: list[int] = []

    def unstable(root: CutRoot) -> str | None:
        calls.append(len(calls))
        publisher.read_pointer(root)
        return None if len(calls) == 1 else "changed"

    report = swept_cells(recording, (cell,), observe=unstable)

    assert len(calls) == 2
    assert len(report.second_pass_violations) == 1
    assert "'changed'" in report.second_pass_violations[0]
    assert report.consumer_disagreements == ()
    assert report.verdict == "violation"


def test_a_second_entry_that_halts_for_another_reason_is_a_second_pass_violation(volume):
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)
    calls: list[int] = []

    def another_reason(root: CutRoot) -> str | None:
        calls.append(len(calls))
        try:
            return publisher.read_pointer(root)
        except TransactionHalted as halted:
            if len(calls) == 1:
                raise
            raise TransactionHalted("another reason") from halted

    report = swept_cells(recording, (cell,), observe=another_reason, after_rebuild=corrupt)

    assert len(calls) == 2
    assert len(report.second_pass_violations) == 1
    assert "another reason" in report.second_pass_violations[0]
    assert report.verdict == "violation"


def test_a_second_entry_that_moves_the_world_is_a_second_pass_violation(volume):
    """The second entry observes the first one's value and leaves the store as it was; only
    the world shows what it did."""
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-done")[0]
    calls: list[int] = []

    def leaving_a_file(root: CutRoot) -> str | None:
        calls.append(len(calls))
        value = publisher.read_pointer(root)
        if len(calls) == 2:
            (root.project_root / "left-by-the-second-entry").write_bytes(b"")
        return value

    report = swept_cells(recording, (cell,), observe=leaving_a_file)

    assert len(calls) == 2
    assert len(report.second_pass_violations) == 1
    assert "moved the world" in report.second_pass_violations[0]
    assert report.verdict == "violation"


def test_a_state_without_a_record_filed_after_prepared_is_a_side_failure(volume):
    recording = recorded(volume)
    prepared = stage_position(recording, "prepared")
    cell = cells_at(recording, "lease-acquired")[0]
    misfiled = dataclasses.replace(
        cell, positions=(dataclasses.replace(cell.positions[0], cut=prepared),)
    )

    report = swept_cells(recording, (misfiled,))

    assert len(report.side_assertion_failures) == 1
    assert "holds no record of the act" in report.side_assertion_failures[0]
    assert "at or after" in report.side_assertion_failures[0]
    assert report.verdict == "violation"


def _over_a_halt(root: CutRoot) -> str | None:
    """A reader that answers with the pointer it can still see where recovery halted."""
    try:
        return publisher.read_pointer(root)
    except TransactionHalted:
        return None


def test_a_reader_that_answers_over_a_halt_is_a_violation(volume):
    """The answer is what the position is owed, and recovery halted: the value is no
    observation, and the halt stays listed with its facts."""
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)

    honest = swept_cells(recording, (cell,), after_rebuild=corrupt)
    report = swept_cells(recording, (cell,), observe=_over_a_halt, after_rebuild=corrupt)

    assert honest.verdict == "inconclusive"
    assert report.halted_cells == report.plan_halted_cells == 1
    assert [(entry.identity, entry.cut, entry.kind, entry.facts) for entry in report.unobserved] == [
        (entry.identity, entry.cut, entry.kind, entry.facts) for entry in honest.unobserved
    ]
    assert len(report.side_assertion_failures) == 1
    assert "recovery halted" in report.side_assertion_failures[0]
    assert report.verdict == "violation"


def test_a_reader_that_answers_over_a_halt_only_on_its_second_entry_is_a_violation(volume):
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)
    entries: list[None] = []

    def second_only(root: CutRoot) -> str | None:
        entries.append(None)
        return publisher.read_pointer(root) if len(entries) == 1 else _over_a_halt(root)

    report = swept_cells(recording, (cell,), observe=second_only, after_rebuild=corrupt)

    assert len(entries) == 2 and report.halted_cells == 1
    assert len(report.second_pass_violations) == 1
    assert "the second pass observed None where the first ended halt" in report.second_pass_violations[0]
    assert report.verdict == "violation"


def test_a_halt_of_another_root_the_reader_enters_is_not_this_ones(volume):
    """The reader also enters a root that halted long ago, handles that, and reads the root
    under cut honestly: nothing of the root under cut halted."""
    (volume / "neighbour").mkdir()
    neighbour = recorded(volume / "neighbour")
    cell, corrupt = _halting_cell(neighbour)
    assert swept_cells(neighbour, (cell,), after_rebuild=corrupt).verdict == "inconclusive"
    met: list[None] = []

    def tolerant(root: CutRoot) -> str | None:
        try:
            publisher.read_pointer(neighbour.workload.root)
        except TransactionHalted:
            met.append(None)
        return publisher.read_pointer(root)

    recording = recorded(volume)
    report = swept_cells(recording, cells_at(recording, "file-1-started"), observe=tolerant)

    assert len(met) == 2 * report.cells > 0
    assert (report.halted_cells, report.side_assertion_failures) == (0, ())
    assert report.verdict == "zero-violation"


def _replace_the_work_directory(project_root: Path, metadata_root: Path) -> None:
    """Another directory where the store works, holding what the first did: recovery halts
    on the approved topology, before it classifies anything."""
    approved, aside = metadata_root / WORK_PARENT, metadata_root / "aside"
    # The new directory is made while the old one still holds its inode.
    approved.rename(aside)
    approved.mkdir(mode=0o700)
    for held in aside.iterdir():
        held.rename(approved / held.name)
    aside.rmdir()


def test_a_reader_that_answers_over_a_halt_before_classification_is_a_violation(volume):
    recording = recorded(volume)
    cell = cells_at(recording, "file-1-started")[0]

    honest = swept_cells(recording, (cell,), after_rebuild=_replace_the_work_directory)
    report = swept_cells(
        recording, (cell,), observe=_over_a_halt, after_rebuild=_replace_the_work_directory
    )

    assert (honest.verdict, honest.assembly_halted_cells) == ("inconclusive", 1)
    assert report.assembly_halted_cells == 1
    assert [(entry.identity, entry.kind) for entry in report.unobserved] == [
        (entry.identity, entry.kind) for entry in honest.unobserved
    ]
    assert any("recovery halted" in failure for failure in report.side_assertion_failures)
    assert report.verdict == "violation"


def test_a_reader_that_reports_a_halt_as_a_refusal_is_a_violation(volume):
    """The world does hold a leaf the reader is denied, so the refusal looks explained."""
    recording = recorded(volume)
    cell, corrupt = _halting_cell(recording)

    def deny_and_corrupt(project_root: Path, metadata_root: Path) -> None:
        corrupt(project_root, metadata_root)
        (project_root / "unrelated").write_bytes(b"")
        os.chmod(project_root / "unrelated", 0)

    def refusing(root: CutRoot) -> str | None:
        try:
            return publisher.read_pointer(root)
        except TransactionHalted:
            raise PermissionError(errno.EACCES, "denied") from None

    report = swept_cells(recording, (cell,), observe=refusing, after_rebuild=deny_and_corrupt)

    assert (report.halted_cells, report.refused_cells) == (1, 0)
    assert any("recovery halted" in failure for failure in report.side_assertion_failures)
    assert report.verdict == "violation"


class _ConsumerError(Exception):
    """A consumer's own error type, as it would wrap what its engine call raised."""


def _wrapped(cause: BaseException) -> _ConsumerError:
    wrapper = _ConsumerError("the consumer's own words")
    wrapper.__cause__ = cause
    return wrapper


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        (TransactionHalted("halted"), "halt"),
        (_wrapped(TransactionHalted("halted")), "halt"),
        (_wrapped(_wrapped(TransactionHalted("halted"))), "halt"),
        (PermissionError(errno.EACCES, "denied"), "refusal"),
        (OSError(errno.EPERM, "not permitted"), "refusal"),
        (_wrapped(ChainStateInvalid("unreadable")), "refusal"),
        (_wrapped(MetadataStoreInvalid("unreadable")), "refusal"),
        (OSError(errno.ENOENT, "missing"), "failed"),
        (_ConsumerError("nothing beneath"), "failed"),
        (RuntimeError("no cause"), "failed"),
    ],
)
def test_a_hook_exception_is_classified_by_its_cause_chain(raised, kind):
    assert hook_outcome(raised).kind == kind


def test_an_exception_raised_while_handling_a_halt_is_not_a_halt():
    """Only an explicit cause is followed: an error the consumer raised while it was
    handling a halt says nothing about the halt."""
    try:
        try:
            raise TransactionHalted("halted")
        except TransactionHalted:
            raise RuntimeError("the consumer's handler failed")
    except RuntimeError as raised:
        assert raised.__context__ is not None
        assert hook_outcome(raised).kind == "failed"
