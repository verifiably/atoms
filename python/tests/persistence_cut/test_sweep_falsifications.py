"""The sweep's falsification arms: each plants one fault and names the field of the report,
or the refusal, that must show it. An arm that passed with its fault in place would mean
the instrument reads nothing there."""

from __future__ import annotations

import dataclasses
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from atoms.core.recovery import JournalState, TransactionState
from atoms.persistence_cut import Cell, CutRoot, Recording, RecordingRefused, enumerate_cells
from atoms.persistence_cut.judge import CellResult, world_digest
from atoms.persistence_cut.recorder import RecordingCutBackend
from atoms.persistence_cut.sabotage import Designated, Sabotage, designated_cell
from atoms.persistence_cut.stages import derive_stages
from atoms.persistence_cut.stream import Mutation
from atoms.persistence_cut.sweep import SweepReport, check_recording, in_place_roots
from tests.persistence_cut import publisher
from tests.persistence_cut.test_enumeration import _recorded
from tests.persistence_cut.test_sweep import (
    BOUNDARY,
    FILES,
    NEXT,
    cells_at,
    module_volume,
    recorded,
    stage_position,
    sweep_module,
    swept,
    swept_cells,
)

# --- a withheld decision -----------------------------------------------------------------


def _withheld_decision() -> Sabotage:
    """The stale-commit arm: the `committed` commit's own backup is withheld, so from the
    decision until the next store commit the durable store still says undecided."""
    return Sabotage(
        name="withheld-decision",
        scenario="stand-in",
        marker="stale-commit",
        cut_label="committed",
        check=lambda designated: False,
        stale_commit="committed",
    )


@dataclass(frozen=True)
class StaleSweep:
    recording: Recording
    cells: tuple[Cell, ...]
    report: SweepReport
    window: range


@pytest.fixture(scope="module")
def stale_sweep() -> Iterator[StaleSweep]:
    """One whole sweep of a recording whose decision was withheld, with its stale window:
    the cuts from the `committed` commit up to the next store commit."""
    with module_volume() as directory:
        recording = recorded(directory, sabotage=_withheld_decision())
        decision = recording.decision_position
        assert decision is not None
        next_commit = min(
            stage.position for stage in recording.stages if stage.kind == "commit" and stage.position > decision
        )
        cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
        yield StaleSweep(recording, cells, swept(recording), range(decision, next_commit))


def test_stale_commit_disagrees_inside_its_window_and_nowhere_else(stale_sweep):
    report, window = stale_sweep.report, stale_sweep.window
    disagreed = [entry.position.cut for entry in report.consumer_disagreements]

    assert disagreed, "the withheld decision produced no consumer disagreement"
    assert all(cut in window for cut in disagreed), (disagreed, window)
    assert all(
        (entry.expected, entry.observed, entry.position.decided) == (NEXT, None, True)
        for entry in report.consumer_disagreements
    )
    # Nothing else the sweep found lies outside the window either.
    assert all(entry.cut in window for entry in report.unobserved), report.unobserved
    assert report.residue == ()
    assert report.verdict == "violation"


def test_stale_commit_is_caught_at_the_first_post_decision_position(stale_sweep):
    """The first cut after the decision rebuilds to the world of the last cut before it:
    one state, recovered once, and judged at both positions. The earlier one is owed no
    pointer and the later one the new pointer, so only the later one disagrees."""
    decision = stale_sweep.window.start
    disagreements = stale_sweep.report.consumer_disagreements

    at_the_decision = [entry for entry in disagreements if entry.position.cut == decision]

    assert len(at_the_decision) == 1, "the withheld decision was missed at the first position after it"
    assert at_the_decision[0].position.decided
    assert not [entry for entry in disagreements if entry.position.cut == decision - 1]
    shared = [cell for cell in stale_sweep.cells if any(position.cut == decision for position in cell.positions)]
    assert [cell.cut for cell in shared] == [decision - 1], "the decision's first cut is not a shared state"


# --- a swallowed barrier ----------------------------------------------------------------


def _done_meets_an_unpublished_pointer(designated: Designated) -> bool:
    """The designated failure: recovery halted, by its own plan, over a journal row saying
    the pointer is published in a world where it is not."""
    result = designated.result
    assert result is not None and result.projection is not None
    assert result.counts["classified"] == 1, result.counts
    if not result.counts["plan_halted"]:
        return False
    diagnostic = result.projection[3]
    return diagnostic is not None and any(
        row.effect_id == "pointer" and row.state is JournalState.DONE for row in diagnostic.journals
    )


def _unflushed_pointer_publication() -> Sabotage:
    """Swallow the flush that makes the pointer's publication durable: at the pointer's
    `done` commit the rename into place is still pending."""
    return Sabotage(
        name="unflushed-pointer-publication",
        scenario="stand-in",
        marker="done-meets-an-unpublished-pointer",
        cut_label="pointer-done",
        check=_done_meets_an_unpublished_pointer,
        barrier=lambda stream, kind, covered: kind == "directory"
        and any(key[0] == "entry" and key[2] == publisher.POINTER for key in covered),
        swallows=1,
    )


def _designated(recording: Recording, arm: Sabotage) -> tuple[bool, SweepReport]:
    """Run `arm`'s designated cell of `recording` through the sweep; returns whether its
    designated check failed, and the report."""
    cell = designated_cell(recording.stream, arm)
    results: list[CellResult] = []
    report = swept_cells(recording, (cell,), on_result=lambda cell, result: results.append(result))
    root = recording.workload.root
    failed = arm.check(Designated(recording.stream, cell, root.project_root, root.metadata_root, results[0]))
    return failed, report


def test_a_swallowed_barrier_on_the_pointers_publication_fails_its_designated_check(ext4_volume):
    arm = _unflushed_pointer_publication()
    (ext4_volume / "sabotaged").mkdir()
    (ext4_volume / "honest").mkdir()

    failed, report = _designated(recorded(ext4_volume / "sabotaged", sabotage=arm), arm)
    honest_failed, honest = _designated(recorded(ext4_volume / "honest"), arm)

    assert failed, "the designated check passed with the pointer's publication unflushed"
    assert [(entry.kind, entry.identity) for entry in report.unobserved] == [("halt", None)]
    assert report.verdict == "inconclusive"
    assert not honest_failed
    assert honest.verdict == "zero-violation"


# --- a reader that skips recovery -------------------------------------------------------


def _read_without_recovering(root: CutRoot) -> str | None:
    try:
        return (root.project_root / publisher.POINTER).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def test_a_reader_that_skips_recovery_disagrees_before_the_decision(ext4_volume):
    recording = recorded(ext4_volume)
    published = stage_position(recording, "pointer-started")
    decision = recording.decision_position
    assert decision is not None
    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
    between = tuple(
        cell for cell in cells if any(published <= position.cut < decision for position in cell.positions)
    )

    report = swept_cells(recording, between, observe=_read_without_recovering)
    honest = swept_cells(recording, between)

    early = [
        entry
        for entry in report.consumer_disagreements
        if published <= entry.position.cut < decision
    ]
    assert early, "a reader that never recovers saw nothing it was not owed"
    assert all((entry.expected, entry.observed) == (None, NEXT) for entry in early)
    assert report.verdict == "violation"
    assert honest.consumer_disagreements == ()
    assert honest.verdict == "zero-violation"


# --- the act's own transaction ----------------------------------------------------------


def test_projection_follows_the_acts_txid(ext4_volume):
    """Before the act's `prepared` commit the store's last row is the seed's settled
    transaction. Projected by the act's txid such a state holds no record; projected by the
    last row it would be filed as settled, on the wrong side of the cross-check."""
    recording = recorded(ext4_volume)
    before = cells_at(recording, "lease-acquired")[:1]
    after = cells_at(recording, "lease-released")[:1]
    results: list[CellResult] = []

    report = swept_cells(recording, before + after, on_result=lambda cell, result: results.append(result))

    assert results[0].projection is None, "a state before prepared was given another transaction's record"
    assert results[1].projection is not None
    assert results[1].projection[0] is TransactionState.COMMITTED
    assert (report.no_record_cells, report.settled_cells) == (1, 1)
    assert report.no_record_positions == report.positions_before_record == len(before[0].positions)
    assert report.side_assertion_failures == ()
    assert report.verdict == "zero-violation"


# --- residue ----------------------------------------------------------------------------

STRAY = "b.txt"


def _recover_and_leave_a_stray(root: CutRoot) -> str | None:
    """A reader whose recovery leaves a member behind at one of the act's paths wherever
    the act is undecided."""
    value = publisher.read_pointer(root)
    stray = root.project_root / STRAY
    if value is None and not stray.exists():
        stray.write_bytes(b"left behind")
    return value


def test_a_stray_member_at_an_act_path_is_listed_as_residue(ext4_volume):
    assert STRAY in FILES
    recording = recorded(ext4_volume)
    no_record = cells_at(recording, "lease-acquired")[0]
    rolled_back = cells_at(recording, "file-1-started")[0]
    results: list[CellResult] = []

    report = swept_cells(
        recording,
        (no_record, rolled_back),
        observe=_recover_and_leave_a_stray,
        on_result=lambda cell, result: results.append(result),
    )
    honest = swept_cells(recording, (no_record, rolled_back))

    assert results[0].projection is None
    assert results[1].projection is not None and results[1].projection[0] is TransactionState.ROLLED_BACK
    assert [(entry.position, entry.path) for entry in report.residue] == [
        (position, f"project/{STRAY}") for cell in (no_record, rolled_back) for position in cell.positions
    ]
    assert all("where the seed had nothing" in entry.detail for entry in report.residue)
    assert report.consumer_disagreements == ()
    assert report.verdict == "violation"
    assert honest.residue == ()
    assert honest.verdict == "zero-violation"


# --- a recording that is not the worlds it claims ---------------------------------------


def _never_called(root: CutRoot) -> str | None:
    raise AssertionError("a refused recording was swept")


def test_a_recording_that_missed_a_write_is_refused(ext4_volume):
    """The stream lacks the bytes of a file the reader never reads. Every pointer
    observation matches what is owed; only the final world shows the recording is not the
    act."""
    recording = recorded(ext4_volume)
    events = recording.stream.events
    missed = [
        index
        for index, event in enumerate(events)
        if type(event) is Mutation and any(unit.change == "image" and unit.payload == FILES["b.txt"] for unit in event.units)
    ]
    # Written twice: into the blob the act stages before `prepared`, and into the file it
    # publishes. The second is the one dropped.
    assert len(missed) == 2 and missed[0] < stage_position(recording, "prepared") < missed[1]
    events[missed[1]] = Mutation(
        tuple(unit for unit in events[missed[1]].units if unit.change != "image")  # type: ignore[union-attr]
    )

    with pytest.raises(RecordingRefused, match="final world"):
        swept(recording, observe=_never_called)

    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
    unchecked = swept_cells_unchecked(recording, cells)
    assert unchecked.consumer_disagreements == ()


def swept_cells_unchecked(recording: Recording, cells: tuple[Cell, ...]) -> SweepReport:
    """The cells of a recording through the internal sweep with the fidelity checks left
    out: what the sweep would say of a recording nothing had checked."""
    from atoms.persistence_cut.sweep import sweep_cells
    from tests.persistence_cut.test_sweep import owed

    return sweep_cells(
        recording.stream,
        cells,
        txid=recording.txid,
        roots=in_place_roots(recording),
        observe=publisher.read_pointer,
        expect=owed,
        storage=publisher.STORAGE,
        allowlist=publisher.volume_allowlist(recording.workload.root),
        patcher=pytest.MonkeyPatch(),
    )


def test_a_wrong_seed_snapshot_is_refused(ext4_volume):
    recording = recorded(ext4_volume)
    stream = recording.stream
    seed_file = stream.seed_entries[(stream.roots["project"], publisher.SEED_FILE)]
    stream.seed_images[seed_file] = b"another seed"

    with pytest.raises(RecordingRefused, match="seed world"):
        swept(recording, observe=_never_called)


def _seed_txid(recording: Recording) -> str:
    earlier = check_recording(
        recording,
        in_place_roots(recording),
        storage=publisher.STORAGE,
        allowlist=publisher.volume_allowlist(recording.workload.root),
    )
    (txid,) = earlier
    return txid


def test_a_recording_whose_txid_the_seed_already_holds_is_refused(ext4_volume):
    recording = recorded(ext4_volume)
    claimed = dataclasses.replace(recording, txid=_seed_txid(recording))

    with pytest.raises(RecordingRefused, match="already holds a record"):
        swept(claimed, observe=_never_called)


# --- a record the act had no business touching ------------------------------------------


def _rewrite_the_journal(root: CutRoot, txid: str) -> None:
    connection = sqlite3.connect(root.metadata_root / "atoms.db")
    try:
        with connection:
            connection.execute("UPDATE effect SET journal_state = 'started' WHERE txid = ?", (txid,))
    finally:
        connection.close()


def test_a_changed_earlier_record_is_a_violation(ext4_volume):
    """The reader recovers, then rewrites the journal of the seed's settled transaction.
    The act's own record is as an honest reader leaves it, and the world digest leaves the
    database out, so only the comparison of each earlier record can show it."""
    recording = recorded(ext4_volume)
    seed_txid = _seed_txid(recording)
    cell = cells_at(recording, "file-1-done")[0]

    def recover_and_rewrite(root: CutRoot) -> str | None:
        value = publisher.read_pointer(root)
        _rewrite_the_journal(root, seed_txid)
        return value

    honest_results: list[CellResult] = []
    results: list[CellResult] = []
    honest = swept_cells(recording, (cell,), on_result=lambda cell, result: honest_results.append(result))
    report = swept_cells(
        recording, (cell,), observe=recover_and_rewrite, on_result=lambda cell, result: results.append(result)
    )

    assert honest.verdict == "zero-violation"
    assert results[0].projection == honest_results[0].projection, "the act's own projection moved"
    assert len(report.side_assertion_failures) == 1
    assert f"the seed's record {seed_txid}" in report.side_assertion_failures[0]
    assert "after recovery" in report.side_assertion_failures[0]
    assert report.consumer_disagreements == ()
    assert report.second_pass_violations == ()
    assert report.verdict == "violation"


def test_an_earlier_record_changed_by_the_second_entry_is_a_second_pass_violation(ext4_volume):
    recording = recorded(ext4_volume)
    seed_txid = _seed_txid(recording)
    cell = cells_at(recording, "file-1-done")[0]
    calls: list[int] = []

    def rewrite_on_the_second_entry(root: CutRoot) -> str | None:
        value = publisher.read_pointer(root)
        calls.append(len(calls))
        if len(calls) == 2:
            _rewrite_the_journal(root, seed_txid)
        return value

    report = swept_cells(recording, (cell,), observe=rewrite_on_the_second_entry)

    assert report.side_assertion_failures == ()
    assert len(report.second_pass_violations) == 1
    assert seed_txid in report.second_pass_violations[0]
    assert report.verdict == "violation"


@pytest.mark.parametrize(("operation", "variant", "prior"), [
    ("exchange", "known-halts", publisher.SEED_POINTER),
    ("transfer_noclobber", "clean", None),
])
def test_terminal_pending_rename_checks_live_digest(ext4_volume, monkeypatch, operation, variant, prior):
    snapshots = []
    roots = []
    original = getattr(RecordingCutBackend, operation)

    def capture(backend, *args):
        original(backend, *args)
        if publisher.POINTER in args:
            root, = roots
            snapshots.append((len(backend._stream.events), world_digest(root.project_root, root.metadata_root)))

    with monkeypatch.context() as patch:
        patch.setattr(RecordingCutBackend, operation, capture)
        rec = _recorded(ext4_volume, variant, files={}, before=lambda root, _: roots.append(root))
    (end, digest), = snapshots
    del rec.stream.events[end:]
    prefix = dataclasses.replace(rec, final_digest=digest, decision_position=None,
                                 stages=derive_stages(rec.stream, rec.txid))
    if operation == "exchange":
        with pytest.raises(RecordingRefused, match="final world"):
            swept(prefix)
    policy = dataclasses.replace(BOUNDARY, rename_model="ext4-jbd2")
    with pytest.raises(RecordingRefused, match="final world"):
        swept(dataclasses.replace(prefix, final_digest="bad"), policy=policy)
    report = swept(prefix, policy=policy, expect=lambda _: prior)
    assert report.verdict == "zero-violation"
    assert report.rename_cuts[-1].stage == "pointer-started"


@pytest.mark.parametrize("duplicate", [False, True])
def test_incomplete_rename_enumeration_cannot_claim_a_model(ext4_volume, monkeypatch, duplicate):
    rec = _recorded(ext4_volume, "known-halts", files={})
    policy = dataclasses.replace(BOUNDARY, rename_model="ext4-jbd2")
    cells, counts = enumerate_cells(rec, policy=policy)
    first, *rest = cells
    wrong = (rest[0].positions[0],) if duplicate else ()
    bad = dataclasses.replace(first, positions=wrong + first.positions[1:])
    monkeypatch.setattr(sweep_module, "enumerate_cells", lambda *a, **kw: ((bad, *rest), counts))
    with pytest.raises(ValueError, match="position"):
        swept(rec, policy=policy)
