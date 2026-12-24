"""An act whose effect fails: what its recording holds, and the sweep of its rollback.

The pin below is a regression pin, not a certificate: the sweep it matches is
`inconclusive`, and it says only that exactly these positions halt, for exactly this cause.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from atoms.core.errors import TransactionHalted
from atoms.core.recovery import RollbackResult, TransactionState
from atoms.fs.backend import Backend
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    Cell,
    CutRoot,
    Position,
    PositionIdentity,
    Recording,
    RecordingRefused,
    SweepReport,
    Workload,
    allocate_workspace,
    enumerate_cells,
    halt_cause,
    record,
)
from atoms.persistence_cut.judge import CellResult
from tests.persistence_cut import publisher
from tests.persistence_cut.test_sweep import (
    BOUNDARY,
    FILES,
    NEXT,
    cells_at,
    module_volume,
    stage_position,
    swept,
    swept_cells,
)
from tests.persistence_cut.test_sweep_falsifications import _rewrite_the_journal, _seed_txid

# The stand-in's effects in order: the run directory, the three files, the pointer.
EFFECTS = ("dir-0", "file-0", "file-1", "file-2", "pointer")
POINTER_EFFECT = EFFECTS.index("pointer")

# Every position of the rolled-back clean stand-in that recovery halts at: one for each
# create the rollback undoes. The undo moves the live file to its staging name, the model
# records that move as two entries, and where only the staging name survives, one file sits
# under both. It is the engine's own behaviour, tracked by atoms-7ab174, which removes
# entries from this pin with whatever it changes; nothing here fixes or works around it.
# The pin is never widened to make a test pass.
UNDONE_CREATES: tuple[tuple[PositionIdentity, str], ...] = (
    (
        PositionIdentity(
            stage="file-2-undo_started",
            offset=1,
            survivors=(("entry", "file-2", "staging"),),
            pending=(("entry", "file-2", "live"), ("entry", "file-2", "staging")),
        ),
        "undo-half-durable",
    ),
    (
        PositionIdentity(
            stage="file-1-undo_started",
            offset=1,
            survivors=(("entry", "file-1", "staging"),),
            pending=(("entry", "file-1", "live"), ("entry", "file-1", "staging")),
        ),
        "undo-half-durable",
    ),
    (
        PositionIdentity(
            stage="file-0-undo_started",
            offset=1,
            survivors=(("entry", "file-0", "staging"),),
            pending=(("entry", "file-0", "live"), ("entry", "file-0", "staging")),
        ),
        "undo-half-durable",
    ),
)


class PublicationFailed(Exception):
    """The stand-in's own error: what its caller sees when the engine's transaction fails."""


def _rolled_back(
    volume: Path,
    fail_effect: int,
    *,
    through: Callable[[Backend, CutRoot], Backend] = lambda backend, root: backend,
) -> Recording:
    """One recording of the clean stand-in whose effect at `fail_effect` fails. `through`
    may put a backend of its own between the act and the recorder."""
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant="clean")

    def act(backend: Backend) -> object:
        try:
            return publisher.publish(through(backend, root), root, bystander, FILES, NEXT, variant="clean")
        except Exception as caught:
            raise PublicationFailed("the stand-in could not publish") from caught

    return record(
        Workload(
            name="stand-in-rolled-back",
            workspace=workspace,
            root=root,
            bystanders=(bystander,),
            act=act,
        ),
        backend=select_backend(),
        # Made for this one call: `record` undoes all of it before returning.
        patcher=pytest.MonkeyPatch(),
        fail_effect=fail_effect,
    )


def _no_pointer(position: Position) -> str | None:
    """What a reader of a rolled-back act is owed at every position: no pointer."""
    return None


@dataclass(frozen=True)
class RolledBackSweep:
    """One whole public sweep of the rolled-back stand-in, and what its reader saw."""

    recording: Recording
    cells: tuple[Cell, ...]
    report: SweepReport
    observed: tuple[object, ...]


@pytest.fixture(scope="module")
def rolled_back() -> Iterator[RolledBackSweep]:
    with module_volume() as directory:
        recording = _rolled_back(directory, POINTER_EFFECT)
        cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
        observed: list[object] = []

        def observe(root: CutRoot) -> str | None:
            value = publisher.read_pointer(root)
            observed.append(value)
            return value

        report = swept(recording, observe=observe, expect=_no_pointer)
        yield RolledBackSweep(recording, cells, report, tuple(observed))


# --- the recording -------------------------------------------------------------------------


def test_a_failed_effect_is_recorded_through_settlement(rolled_back):
    recording = rolled_back.recording
    names = [stage.name for stage in recording.stages]

    assert type(recording.error) is PublicationFailed, "the act's own error is kept"
    assert isinstance(recording.error.__cause__, OSError)
    assert recording.result is None
    assert recording.decision_position is None
    assert "committed" not in names
    assert names[names.index("pointer-started") :] == [
        "pointer-started",
        "rolling_back",
        "pointer-undo_started",
        "pointer-undone",
        "file-2-undo_started",
        "file-2-undone",
        "file-1-undo_started",
        "file-1-undone",
        "file-0-undo_started",
        "file-0-undone",
        "dir-0-undo_started",
        "dir-0-undone",
        "rolled_back",
        "settlement-durable",
        "settlement-binding",
        "detach",
        "lease-released",
    ]
    assert [effect.effect_id for effect in recording.effects] == list(EFFECTS)


@pytest.mark.parametrize("ordinal", range(len(EFFECTS)))
def test_the_ordinal_names_the_effect_that_fails(ext4_volume, ordinal):
    recording = _rolled_back(ext4_volume, ordinal)
    names = [stage.name for stage in recording.stages]

    started = [effect for effect in EFFECTS if f"{effect}-started" in names]
    done = [effect for effect in EFFECTS if f"{effect}-done" in names]
    assert started == list(EFFECTS[: ordinal + 1])
    assert done == list(EFFECTS[:ordinal])
    assert "rolled_back" in names and "detach" in names


def test_a_failed_effect_that_never_comes_is_refused(ext4_volume):
    with pytest.raises(RecordingRefused, match=f"no effect {len(EFFECTS)}"):
        _rolled_back(ext4_volume, len(EFFECTS))


# --- the pinned sweep ----------------------------------------------------------------------


def test_the_undone_creates_match_their_pin(rolled_back):
    """The sweep certifies nothing: it is `inconclusive`, at one position of each undone
    create, and as strict as a clean sweep everywhere else."""
    report = rolled_back.report

    assert report.verdict == "inconclusive"
    assert report.check_pin(UNDONE_CREATES) == ()
    assert [(entry.identity, entry.kind, halt_cause(entry)) for entry in report.unobserved] == [
        (identity, "halt", cause) for identity, cause in UNDONE_CREATES
    ]
    undone = [
        effect.effect_id
        for effect in rolled_back.recording.effects
        if type(effect).__name__ == "CreateFileNoClobber" and effect.effect_id != "pointer"
    ]
    assert len(UNDONE_CREATES) == len(undone) == len(FILES)

    assert report.disagreements == ()
    assert report.second_pass_violations == ()
    assert report.side_assertion_failures == ()
    assert report.consumer_disagreements == ()
    assert (report.refused_cells, report.failed_cells, report.assembly_halted_cells) == (0, 0, 0)


def test_every_other_position_observes_no_pointer_on_both_entries(rolled_back):
    report = rolled_back.report

    # The reader answered twice for every state it did not halt at, and never otherwise.
    assert rolled_back.observed == (None,) * (2 * (report.unique_recoveries - report.halted_cells))
    assert report.halted_cells == len(UNDONE_CREATES)
    assert report.positions_covered > len(UNDONE_CREATES)
    assert not any(position.decided for cell in rolled_back.cells for position in cell.positions)

    # Every stage and mark is observed somewhere, the pinned positions left out.
    assert [stage.name for stage in report.stages] == [
        "seed",
        *(stage.name for stage in rolled_back.recording.stages),
    ]
    unobserved_in = [entry.identity.stage for entry in report.unobserved if entry.identity is not None]
    for stage in report.stages:
        assert stage.positions > unobserved_in.count(stage.name), stage
    prepared = stage_position(rolled_back.recording, "prepared")
    before = sum(
        1 for cell in rolled_back.cells for position in cell.positions if position.cut < prepared
    )
    assert report.no_record_positions == report.positions_before_record == before > 0


def test_a_rolled_back_act_leaves_no_residue(rolled_back):
    """The remainder set of the residue rule is empty: every path of the act is as the seed
    had it in every state without a record and every state rolled back."""
    assert rolled_back.report.residue == ()


def test_a_pin_missing_an_undone_create_does_not_match(rolled_back):
    for index, (identity, _cause) in enumerate(UNDONE_CREATES):
        mismatches = rolled_back.report.check_pin(UNDONE_CREATES[:index] + UNDONE_CREATES[index + 1 :])

        assert len(mismatches) == 1, mismatches
        assert repr(identity) in mismatches[0]
        assert "not pinned" in mismatches[0]


def test_the_rebuilt_undo_holds_one_file_under_both_names(rolled_back):
    """The facts the cause is read from, on states recovery really halted at."""
    for entry, (identity, _cause) in zip(rolled_back.report.unobserved, UNDONE_CREATES, strict=True):
        effect_id = identity.stage.removesuffix("-undo_started")
        assert entry.facts is not None and entry.facts.effect_id == effect_id
        [image] = entry.facts.images
        states = {found.slot: found.state for found in entry.facts.observed}
        assert states["live"] == states["staging"] == image.postimage
        assert image.preimage.kind == "absent"
        assert [
            relation.relation for relation in entry.facts.relations if relation.side == "observed"
        ] == ["same"]


def test_an_earlier_record_changed_at_a_rolled_back_acts_halt_is_a_violation(ext4_volume):
    """The public sweep compares the seed's records where recovery halts too: the reader
    rewrites the seed's settled transaction at the halts alone, then lets the halt out."""
    recording = _rolled_back(ext4_volume, POINTER_EFFECT)
    seed_txid = _seed_txid(recording)

    def rewrite_where_it_halts(root: CutRoot) -> str | None:
        try:
            return publisher.read_pointer(root)
        except TransactionHalted:
            _rewrite_the_journal(root, seed_txid)
            raise

    report = swept(recording, observe=rewrite_where_it_halts, expect=_no_pointer)

    assert report.check_pin(UNDONE_CREATES) == (), "the halts themselves are as they were"
    assert len(report.side_assertion_failures) == len(UNDONE_CREATES)
    assert all(f"the seed's record {seed_txid}" in found for found in report.side_assertion_failures)
    assert report.consumer_disagreements == ()
    assert report.verdict == "violation"


# --- a rollback that preserves another writer's entry --------------------------------------

FOREIGN = b"another writer's"


class _ForeignPointer:
    """A backend above the recorder through which another writer takes the pointer's path
    the moment the act's last file is published, before the pointer's effect is reached."""

    def __init__(self, inner: Backend) -> None:
        self._inner = inner
        self.wrote = 0

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def transfer_noclobber(self, src_fd: int, src: str, dst_fd: int, dst: str) -> None:
        self._inner.transfer_noclobber(src_fd, src, dst_fd, dst)
        if dst == max(FILES):
            fd = self._inner.create_exclusive(dst_fd, publisher.POINTER, 0o600)
            self._inner.write(fd, FOREIGN)
            self._inner.flush_file(fd)
            self._inner.close_fd(fd)
            self._inner.flush_directory(dst_fd)
            self.wrote += 1


def _preserving(volume: Path) -> Recording:
    writers: list[_ForeignPointer] = []

    def through(backend: Backend, root: CutRoot) -> Backend:
        writers.append(_ForeignPointer(backend))
        return writers[0]  # type: ignore[return-value]

    recording = _rolled_back(volume, POINTER_EFFECT, through=through)
    assert [writer.wrote for writer in writers] == [1]
    return recording


def test_a_preserved_entry_is_listed_as_residue(ext4_volume):
    """The act settles `external_drift_preserved`: the entry it kept is another writer's,
    and it is residue at the preserved path."""
    recording = _preserving(ext4_volume)
    settled = cells_at(recording, "settlement-binding")
    results: list[CellResult] = []

    report = swept_cells(
        recording,
        settled,
        expect=lambda position: FOREIGN.decode(),
        on_result=lambda cell, result: results.append(result),
    )

    for result in results:
        assert result.record is not None
        assert result.record.state is TransactionState.ROLLED_BACK
        assert result.record.rollback_result is RollbackResult.EXTERNAL_DRIFT_PRESERVED
    assert [(entry.position, entry.path) for entry in report.residue] == [
        (position, f"project/{publisher.POINTER}") for cell in settled for position in cell.positions
    ]
    assert all(entry.detail.endswith("preserved as external drift") for entry in report.residue)
    assert report.unobserved == () and report.consumer_disagreements == ()
    assert report.side_assertion_failures == ()
    assert report.verdict == "violation"


def test_a_preserved_entry_gone_by_the_check_is_still_residue(ext4_volume):
    """Every effect path is as the seed had it, and the record still says the rollback kept
    something of another writer's: that alone is listed, with no path to give."""
    recording = _preserving(ext4_volume)
    settled = cells_at(recording, "settlement-binding")

    def recover_and_remove(root: CutRoot) -> str | None:
        value = publisher.read_pointer(root)
        (root.project_root / publisher.POINTER).unlink(missing_ok=True)
        return None if value == FOREIGN.decode() else value

    report = swept_cells(recording, settled, observe=recover_and_remove, expect=_no_pointer)

    assert [(entry.position, entry.path) for entry in report.residue] == [
        (position, "") for cell in settled for position in cell.positions
    ]
    assert all("external_drift_preserved" in entry.detail for entry in report.residue)
    assert report.consumer_disagreements == ()
    assert report.verdict == "violation"
