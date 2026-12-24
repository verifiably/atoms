"""Positions no sweep can observe: what each is, why it halts, and the pin that names both.

The pin below is a regression pin, not a certificate: the sweep it matches is
`inconclusive`, and it says only that exactly these positions halt, for exactly these causes.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from atoms.core.effects import CreateDirectory, CreateFileNoClobber, Effect, MoveNoClobber, ReplaceFile
from atoms.core.fingerprint import ABSENT, DirectoryState, FileState, SymlinkState
from atoms.core.recovery import (
    CommitDecision,
    DiagnosticEntry,
    DiagnosticIdentityRelation,
    EffectJournalState,
    FileBuildRelation,
    HaltDiagnostic,
    HaltReason,
    IdentityRelation,
    JournalState,
    ObservedContended,
    ObservedInaccessible,
    ObservedUnrecognized,
    OperatorAction,
    TransactionState,
)
from atoms.core.scratch import CHAIN_LEAF, scratch_leaf
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    Cell,
    CutRoot,
    Position,
    PositionIdentity,
    Recording,
    SweepReport,
    Unobserved,
    Workload,
    allocate_workspace,
    enumerate_cells,
    halt_cause,
    record,
)
from atoms.persistence_cut.pin import (
    EffectImage,
    EntryFacts,
    HaltFacts,
    LeafState,
    halt_facts,
)
from atoms.persistence_cut.sweep import in_place_roots, sweep_cells
from atoms.store.workspace import WORK_PARENT
from tests.persistence_cut import publisher
from tests.persistence_cut.test_sweep import (
    BOUNDARY,
    FILES,
    NEXT,
    module_volume,
    stage_position,
    swept,
    swept_cells,
)

STAGING = "staging-at-creation-mode"
EXCHANGE = "exchange-half-durable"
UNDO = "undo-half-durable"
UNRECOGNISED = "unrecognised"

# Historical identities remain an independent oracle for the newly observed positions.
FORMER_STAGING: tuple[tuple[PositionIdentity, str], ...] = (
    (
        PositionIdentity(
            stage="file-0-started",
            offset=2,
            survivors=(("data", "file-0", "staging"), ("entry", "file-0", "staging")),
            pending=(("data", "file-0", "staging"), ("entry", "file-0", "staging")),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="file-0-started",
            offset=3,
            survivors=(("data", "file-0", "staging"), ("entry", "file-0", "staging")),
            pending=(
                ("data", "file-0", "staging"),
                ("entry", "file-0", "staging"),
                ("meta", "file-0", "staging", "mode"),
            ),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="file-1-started",
            offset=2,
            survivors=(("data", "file-1", "staging"), ("entry", "file-1", "staging")),
            pending=(("data", "file-1", "staging"), ("entry", "file-1", "staging")),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="file-1-started",
            offset=3,
            survivors=(("data", "file-1", "staging"), ("entry", "file-1", "staging")),
            pending=(
                ("data", "file-1", "staging"),
                ("entry", "file-1", "staging"),
                ("meta", "file-1", "staging", "mode"),
            ),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="file-2-started",
            offset=2,
            survivors=(("data", "file-2", "staging"), ("entry", "file-2", "staging")),
            pending=(("data", "file-2", "staging"), ("entry", "file-2", "staging")),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="file-2-started",
            offset=3,
            survivors=(("data", "file-2", "staging"), ("entry", "file-2", "staging")),
            pending=(
                ("data", "file-2", "staging"),
                ("entry", "file-2", "staging"),
                ("meta", "file-2", "staging", "mode"),
            ),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="pointer-started",
            offset=2,
            survivors=(("data", "pointer", "staging"), ("entry", "pointer", "staging")),
            pending=(("data", "pointer", "staging"), ("entry", "pointer", "staging")),
        ),
        "staging-at-creation-mode",
    ),
    (
        PositionIdentity(
            stage="pointer-started",
            offset=3,
            survivors=(("data", "pointer", "staging"), ("entry", "pointer", "staging")),
            pending=(
                ("data", "pointer", "staging"),
                ("entry", "pointer", "staging"),
                ("meta", "pointer", "staging", "mode"),
            ),
        ),
        "staging-at-creation-mode",
    ),
)

# The sole split exchange still makes the independent sweep inconclusive.
KNOWN_HALTS: tuple[tuple[PositionIdentity, str], ...] = (
    (
        PositionIdentity(
            stage="pointer-started",
            offset=5,
            survivors=(("entry", "pointer", "live"),),
            pending=(("entry", "pointer", "live"), ("entry", "pointer", "staging")),
        ),
        "exchange-half-durable",
    ),
)

Pin = Sequence[tuple[PositionIdentity, str]]


def _owed(position: Position) -> str:
    """What a reader of the known-halts stand-in is owed: the prior pointer until the act
    is decided, and the new one after."""
    return NEXT if position.decided else publisher.SEED_POINTER


@dataclass(frozen=True)
class PinnedSweep:
    """One whole public sweep of the known-halts stand-in, and what its reader saw."""

    recording: Recording
    cells: tuple[Cell, ...]
    report: SweepReport
    observed: tuple[object, ...]
    judged: tuple[PositionIdentity, ...]

    def cell(self, identity: PositionIdentity) -> Cell:
        """The state that stands for the position `identity` names."""
        return next(
            cell for cell in self.cells if any(position.identity == identity for position in cell.positions)
        )

    def pinned_cells(self) -> tuple[Cell, ...]:
        """Every state a pinned position rebuilds to, each once."""
        found: list[Cell] = []
        for identity, _cause in KNOWN_HALTS:
            cell = self.cell(identity)
            if cell not in found:
                found.append(cell)
        return tuple(found)


@pytest.fixture(scope="module")
def pinned() -> Iterator[PinnedSweep]:
    with module_volume() as directory:
        workspace = allocate_workspace(directory)
        root, bystander = publisher.build_seed(workspace, variant="known-halts")
        recording = record(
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
        )
        cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
        observed: list[object] = []

        def observe(under_cut: CutRoot) -> str | None:
            value = publisher.read_pointer(under_cut)
            observed.append(value)
            return value

        judged: list[PositionIdentity] = []

        def expect(position: Position) -> str:
            assert position.identity is not None
            judged.append(position.identity)
            return _owed(position)

        report = swept(recording, observe=observe, expect=expect)
        yield PinnedSweep(recording, cells, report, tuple(observed), tuple(judged))


def _pin_of(cell: Cell) -> Pin:
    """The part of the pin that `cell`'s positions are."""
    identities = {position.identity for position in cell.positions}
    found = [entry for entry in (*FORMER_STAGING, *KNOWN_HALTS) if entry[0] in identities]
    assert len(found) == len(identities), "the state stands for a position that is not pinned"
    return found


def _at(cell: Cell, cells: Sequence[Cell], act: Callable[[Path, Path], None]) -> Callable[[Path, Path], None]:
    """`act` as an `after_rebuild` that runs at `cell` alone of a sweep over `cells`."""
    order = iter(cells)

    def after_rebuild(project_root: Path, metadata_root: Path) -> None:
        if next(order) is cell:
            act(project_root, metadata_root)

    return after_rebuild


# --- the pinned sweep ----------------------------------------------------------------------


def test_the_known_halts_match_their_pin(pinned):
    """The sweep certifies nothing: it is `inconclusive`, at exactly the pinned positions
    and for exactly the pinned causes, and as strict as a clean sweep everywhere else."""
    report = pinned.report

    assert report.verdict == "inconclusive"
    assert report.check_pin(KNOWN_HALTS) == ()
    assert len(FORMER_STAGING) == 8
    assert all(pinned.judged.count(identity) == 1 for identity, _ in FORMER_STAGING)
    assert len(pinned.observed) == 2 * (report.cells - report.halted_cells)
    assert [(entry.identity, entry.kind, halt_cause(entry)) for entry in report.unobserved] == [
        (identity, "halt", cause) for identity, cause in KNOWN_HALTS
    ]

    assert report.disagreements == ()
    assert report.second_pass_violations == ()
    # Holds every record the seed held to what it was, at the engine's own halts too.
    assert report.side_assertion_failures == ()
    assert report.consumer_disagreements == ()
    assert report.residue == ()
    assert (report.refused_cells, report.failed_cells, report.assembly_halted_cells) == (0, 0, 0)

    # The first cell is the seed world, and the first reader sees the prior pointer.
    assert pinned.cells[0].cut == pinned.recording.first_cut
    assert pinned.observed[:2] == (publisher.SEED_POINTER, publisher.SEED_POINTER)

    # Every stage and mark is observed somewhere, the pinned positions left out.
    assert [stage.name for stage in report.stages] == [
        "seed",
        *(stage.name for stage in pinned.recording.stages),
    ]
    unobserved_in = [entry.identity.stage for entry in report.unobserved if entry.identity is not None]
    for stage in report.stages:
        assert stage.positions > unobserved_in.count(stage.name), stage
    assert report.positions_covered > len(report.unobserved)
    prepared = stage_position(pinned.recording, "prepared")
    before = sum(1 for cell in pinned.cells for position in cell.positions if position.cut < prepared)
    assert report.no_record_positions == report.positions_before_record == before > 0


# --- the pinning rule ----------------------------------------------------------------------


def test_a_pin_missing_a_position_does_not_match(pinned):
    for index, (identity, _cause) in enumerate(KNOWN_HALTS):
        mismatches = pinned.report.check_pin(KNOWN_HALTS[:index] + KNOWN_HALTS[index + 1 :])

        assert len(mismatches) == 1, mismatches
        assert repr(identity) in mismatches[0]
        assert "not pinned" in mismatches[0]


def test_a_pin_with_a_position_too_many_does_not_match(pinned):
    prepared = stage_position(pinned.recording, "prepared")
    unobserved = {entry.identity for entry in pinned.report.unobserved}
    extra = next(
        position.identity
        for cell in pinned.cells
        for position in cell.positions
        if position.cut >= prepared and position.identity not in unobserved
    )
    assert extra is not None

    mismatches = pinned.report.check_pin((*KNOWN_HALTS, (extra, STAGING)))

    assert len(mismatches) == 1, mismatches
    assert repr(extra) in mismatches[0]
    assert "not unobserved" in mismatches[0]


def test_a_pin_naming_the_other_cause_does_not_match(pinned):
    for index, (identity, cause) in enumerate(KNOWN_HALTS):
        other = EXCHANGE if cause == STAGING else STAGING
        pin = (*KNOWN_HALTS[:index], (identity, other), *KNOWN_HALTS[index + 1 :])

        mismatches = pinned.report.check_pin(pin)

        assert len(mismatches) == 1, mismatches
        assert repr(identity) in mismatches[0]
        assert cause in mismatches[0] and other in mismatches[0]


def test_a_disagreement_elsewhere_fails_a_pinned_sweep(pinned):
    """A pin excuses its own positions only: the pin still matches, and the verdict is
    `violation`."""
    halting = pinned.pinned_cells()
    elsewhere = next(
        cell for cell in pinned.cells if cell.positions[0].stage == "pointer-done" and cell not in halting
    )
    wrong = elsewhere.positions[0].identity

    report = swept_cells(
        pinned.recording,
        (*halting, elsewhere),
        expect=lambda position: "something else" if position.identity == wrong else _owed(position),
    )

    assert [entry.position.identity for entry in report.consumer_disagreements] == [wrong]
    assert report.check_pin(KNOWN_HALTS) == ()
    assert report.verdict == "violation"


def test_a_same_stage_substitution_fails(pinned):
    """The two staging positions of a stage have one stage, one set of survivors and one
    cause. A match on those alone would let either stand for the other."""
    (first, cause), (second, partner_cause) = FORMER_STAGING[2:4]
    assert (first.stage, first.survivors, cause) == (second.stage, second.survivors, partner_cause)

    # A deliberately divergent file gives this same pair actual unobserved positions.
    cell = pinned.cell(first)
    report = _divergent_sweep(pinned, cell)
    swapped = dataclasses.replace(first, pending=second.pending)
    mismatches = report.check_pin(((swapped, cause), (second, cause)))
    assert any(repr(first) in mismatch and "not pinned" in mismatch for mismatch in mismatches)
    assert any(repr(swapped) in mismatch and "not unobserved" in mismatch for mismatch in mismatches)

    # A second copy of the partner in this one's place.
    with pytest.raises(ValueError, match="twice"):
        report.check_pin(((second, cause), (second, cause)))


def test_a_pin_naming_no_known_cause_is_refused(pinned):
    identity, _cause = KNOWN_HALTS[0]

    for cause in (UNRECOGNISED, "staging-at-creation"):
        with pytest.raises(ValueError, match=cause):
            pinned.report.check_pin(((identity, cause), *KNOWN_HALTS[1:]))


def _deny_the_chain(project_root: Path, metadata_root: Path) -> None:
    (project_root / CHAIN_LEAF).chmod(0)


def test_a_pin_before_prepared_is_refused(pinned):
    """Before `prepared` two recordings of one act need not list equal positions, so none
    there can be pinned, and an unobserved one matches no pin."""
    refused = next(cell for cell in pinned.cells if cell.positions[0].stage == "lease-acquired")
    [position] = refused.positions
    assert position.identity is not None

    with pytest.raises(ValueError, match="precedes prepared"):
        pinned.report.check_pin((*KNOWN_HALTS, (position.identity, STAGING)))
    with pytest.raises(ValueError, match="precedes prepared"):
        pinned.report.check_pin(((PositionIdentity("seed", 0, (), ()), STAGING),))

    cells = (*pinned.pinned_cells(), refused)
    report = swept_cells(
        pinned.recording, cells, expect=_owed, after_rebuild=_at(refused, cells, _deny_the_chain)
    )

    assert report.verdict == "inconclusive"
    found = [entry for entry in report.unobserved if entry.identity == position.identity]
    assert [(entry.kind, entry.facts, halt_cause(entry)) for entry in found] == [("refusal", None, UNRECOGNISED)]
    mismatches = report.check_pin(KNOWN_HALTS)
    assert len(mismatches) == 1, mismatches
    assert repr(position.identity) in mismatches[0]
    assert "precedes prepared" in mismatches[0]


# --- the facts of a halt -------------------------------------------------------------------


def _published(content: bytes, mode: int) -> LeafState:
    return LeafState(
        "file", byte_len=len(content), content_hash="sha256:" + hashlib.sha256(content).hexdigest(), mode=mode
    )


def test_an_unobserved_entry_carries_the_facts_of_its_halt(pinned):
    entries = {entry.identity: entry for entry in pinned.report.unobserved}
    absent = LeafState("absent")
    prior, new = _published(b"seed", 0o644), _published(NEXT.encode(), 0o644)
    exchange = entries[KNOWN_HALTS[0][0]].facts
    assert exchange is not None
    assert exchange.observed == (
        EntryFacts("pointer", "live", new, None),
        EntryFacts("pointer", "staging", absent, None),
    )
    assert exchange.relations == ()
    assert exchange.images == (EffectImage("live", preimage=prior, postimage=new),)


def test_historical_build_diagnostic_retains_entries_and_identity_relations():
    entry = _halted(REPLACES, OLD, STAGED, build=EXACT, related=IdentityRelation.DIFFERENT)
    staging = entry.facts
    assert staging is not None
    assert staging.staging_creation_mode == CREATED_AT
    assert staging.observed == (
        EntryFacts("op-1", "live", _published(b"old", PUBLISHED_AT), None),
        EntryFacts("op-1", "staging", _published(b"new", CREATED_AT), "exact"),
    )
    assert [(r.side, r.left, r.right, r.relation) for r in staging.relations] == [
        (side, ("op-1", "live"), ("op-1", "staging"), relation)
        for side, relation in [("expected", "same"), ("observed", "different")]
    ]
    assert halt_cause(entry) == STAGING


def test_the_facts_hold_no_run_data(pinned):
    created = next(effect.path for effect in pinned.recording.effects if isinstance(effect, CreateDirectory))

    identity = next(identity for identity, _ in FORMER_STAGING if identity.stage == "file-0-started")
    cell = pinned.cell(identity)

    def rewrite(project_root, metadata_root):
        (project_root / created / scratch_leaf(pinned.recording.txid, "file-0", "staging")).write_bytes(b"wrong")

    report = swept_cells(pinned.recording, (cell,), expect=_owed, after_rebuild=rewrite)
    for entry in (*report.unobserved, *pinned.report.unobserved):
        assert entry.facts is not None
        assert pinned.recording.txid not in repr(entry.facts)
        assert created not in repr(entry.facts)
    # The file in the directory made under a new name each run is among them, and the
    # engine's own text, kept beside the facts for diagnosis, does name it.
    assert created in report.unobserved[0].reason


def test_the_facts_are_in_the_json_report(pinned):
    document = json.loads(json.dumps(pinned.report.to_json()))

    assert len(document["unobserved"]) == len(KNOWN_HALTS)
    entry = document["unobserved"][0]
    assert entry["identity"]["stage"] == "pointer-started"
    new = {**dataclasses.asdict(_published(NEXT.encode(), 0o644))}
    prior = {**dataclasses.asdict(_published(b"seed", 0o644))}
    absent = {"kind": "absent", "byte_len": None, "content_hash": None, "mode": None}
    observed = [
        {"effect_id": "pointer", "slot": "live", "state": new, "build_relation": None},
        {"effect_id": "pointer", "slot": "staging", "state": absent, "build_relation": None},
    ]
    assert entry["facts"] == {
        "effect_id": "pointer",
        "reason": "effect_tuple_unattributable",
        "expected": observed,
        "observed": observed,
        "relations": [],
        "staging_creation_mode": 0o600,
        "images": [{"slot": "live", "preimage": prior, "postimage": new}],
    }
    # Already plain: what `to_json` returns is what a reader of the JSON gets back.
    assert pinned.report.to_json()["unobserved"] == document["unobserved"]


def test_a_halt_with_no_diagnostic_has_no_facts(pinned):
    """An assembly halt is raised before recovery classifies anything: here the directory
    the store works in is not the one the act's record approved."""
    cell = pinned.cell(FORMER_STAGING[2][0])

    def replace_the_directory(project_root: Path, metadata_root: Path) -> None:
        approved, aside = metadata_root / WORK_PARENT, metadata_root / "aside"
        # The new directory is made while the old one still holds its inode.
        approved.rename(aside)
        approved.mkdir(mode=0o700)
        for held in aside.iterdir():
            held.rename(approved / held.name)
        aside.rmdir()

    report = swept_cells(pinned.recording, (cell,), expect=_owed, after_rebuild=replace_the_directory)

    assert report.assembly_halted_cells == 1, report
    assert [(entry.kind, entry.facts, halt_cause(entry)) for entry in report.unobserved] == [
        ("halt", None, UNRECOGNISED)
    ] * 2
    assert len(report.check_pin(_pin_of(cell))) == 2


def test_a_bare_streams_halt_has_no_facts_and_takes_no_pin(pinned):
    """With no act named, whose record is read is not known, so no facts are given; and
    the report has no stages to place a pinned position by."""
    recording = pinned.recording
    cell = dataclasses.replace(pinned.cell(KNOWN_HALTS[0][0]), positions=())

    report = sweep_cells(
        recording.stream,
        (cell,),
        txid=None,
        roots=in_place_roots(recording),
        observe=publisher.read_pointer,
        expect=_owed,
        storage=publisher.STORAGE,
        allowlist=publisher.volume_allowlist(recording.workload.root),
        patcher=pytest.MonkeyPatch(),
    )

    assert [(entry.identity, entry.kind, entry.facts) for entry in report.unobserved] == [(None, "halt", None)]
    with pytest.raises(ValueError, match="no prepared stage"):
        report.check_pin(())


def test_a_state_with_no_position_carries_its_facts_and_matches_no_pin(pinned):
    """A cell a caller designated by hand stands for no enumerated position."""
    cell = dataclasses.replace(pinned.cell(KNOWN_HALTS[0][0]), positions=())

    report = swept_cells(pinned.recording, (cell,), expect=_owed)

    [entry] = report.unobserved
    assert (entry.identity, halt_cause(entry)) == (None, EXCHANGE)
    [mismatch] = report.check_pin(())
    assert "no identity" in mismatch


# --- the cause -----------------------------------------------------------------------------


def _engine_reasons(report: SweepReport) -> set[str]:
    return {entry.facts.reason for entry in report.unobserved if entry.facts is not None}


def _divergent_sweep(pinned, cell):
    recording = pinned.recording
    def rewrite(project_root: Path, metadata_root: Path) -> None:
        staged = project_root / scratch_leaf(recording.txid, "file-1", "staging")
        mode, held = staged.stat().st_mode, staged.read_bytes()
        assert held == FILES["b.txt"]
        staged.write_bytes(held.swapcase())
        assert staged.stat().st_mode == mode
        assert staged.stat().st_size == len(held)

    return swept_cells(recording, (cell,), expect=_owed, after_rebuild=rewrite)


def test_divergent_staging_bytes_are_unrecognised(pinned):
    """Different bytes of the same length and mode still halt at these positions."""
    cell = pinned.cell(FORMER_STAGING[2][0])
    pin = _pin_of(cell)
    honest = swept_cells(pinned.recording, (cell,), expect=_owed)
    assert honest.verdict == "zero-violation"
    report = _divergent_sweep(pinned, cell)

    assert report.plan_halted_cells == 1
    assert report.verdict == "inconclusive"
    assert _engine_reasons(report) == {"effect_tuple_unattributable"}
    assert [entry.identity for entry in report.unobserved] == [identity for identity, _cause in pin]
    assert [halt_cause(entry) for entry in report.unobserved] == [UNRECOGNISED] * 2
    mismatches = report.check_pin(pin)
    assert len(mismatches) == 2, mismatches
    assert all(UNRECOGNISED in mismatch and STAGING in mismatch for mismatch in mismatches)


def test_a_foreign_staging_entry_is_unrecognised(pinned):
    """A half-durable exchange whose staging name holds something that is neither image.
    Recovery preserves a foreign file it can read and settles, so the planted one cannot
    be read: then it halts for the engine reason the known cause has."""
    recording = pinned.recording
    cell = pinned.cell(KNOWN_HALTS[0][0])
    pin = _pin_of(cell)
    honest = swept_cells(recording, (cell,), expect=_owed)
    assert honest.check_pin(pin) == ()

    def plant(project_root: Path, metadata_root: Path) -> None:
        staged = project_root / scratch_leaf(recording.txid, "pointer", "staging")
        assert not staged.exists()
        staged.write_bytes(b"neither image")
        staged.chmod(0)

    report = swept_cells(recording, (cell,), expect=_owed, after_rebuild=plant)

    assert report.plan_halted_cells == 1, report
    assert _engine_reasons(report) == _engine_reasons(honest) == {"effect_tuple_unattributable"}
    [entry] = report.unobserved
    assert entry.facts is not None
    assert entry.facts.observed[1] == EntryFacts("pointer", "staging", LeafState("inaccessible"), None)
    assert halt_cause(entry) == UNRECOGNISED
    [mismatch] = report.check_pin(pin)
    assert UNRECOGNISED in mismatch and EXCHANGE in mismatch


# Modes no engine or stand-in file has: a cause compares modes and knows none.
CREATED_AT, PUBLISHED_AT = 0o640, 0o444


def _file(content: bytes, mode: int) -> FileState:
    return FileState(
        content_hash="sha256:" + hashlib.sha256(content).hexdigest(), mode=mode, byte_len=len(content)
    )


OLD, NEW = _file(b"old", PUBLISHED_AT), _file(b"new", PUBLISHED_AT)
# A later effect at the same path, which has no part in the halt.
SUPERSEDES = ReplaceFile(effect_id="op-9", path="leaf", pre=NEW, post=_file(b"later", PUBLISHED_AT))
STAGED = _file(b"new", CREATED_AT)
REPLACES = ReplaceFile(effect_id="op-1", path="leaf", pre=OLD, post=NEW)
CREATES = CreateFileNoClobber(effect_id="op-1", path="leaf", post=NEW)
EXACT = FileBuildRelation.EXACT


def _halted(
    effect: Effect,
    live,
    staging,
    *,
    build: FileBuildRelation | None = None,
    related: IdentityRelation | None = None,
    reason: HaltReason = HaltReason.EFFECT_TUPLE_UNATTRIBUTABLE,
    stage: str = "op-1-started",
    created_at: int = CREATED_AT,
) -> Unobserved:
    """A halt on `effect` with these two observed entries. Everything the engine says of
    how far the transaction had come, and of what it expected to find, is the same in
    every one."""

    def entries(at_live, at_staging, relation: FileBuildRelation | None) -> tuple[DiagnosticEntry, ...]:
        return (
            DiagnosticEntry("persistent:leaf", at_live, None, None),
            DiagnosticEntry("scratch:op-1:staging", at_staging, None, relation),
        )

    def relations(side: str, relation: IdentityRelation) -> tuple[DiagnosticIdentityRelation, ...]:
        return (
            DiagnosticIdentityRelation(f"{side}:persistent:leaf", f"{side}:scratch:op-1:staging", relation),
        )

    journals = (EffectJournalState("op-1", JournalState.STARTED),)
    diagnostic = HaltDiagnostic(
        pre_halt_state=TransactionState.APPLYING,
        commit_decision=CommitDecision.UNCOMMITTED,
        journals=journals,
        projected_transaction_state=TransactionState.ROLLING_BACK,
        projected_journals=journals,
        effect_id="op-1",
        paths=("leaf",),
        expected=entries(NEW, NEW, None),
        observed=entries(live, staging, build),
        identity_relations=(
            *relations("expected", IdentityRelation.SAME),
            *(() if related is None else relations("observed", related)),
        ),
        reason=reason,
        operator_action=OperatorAction.INSPECT_PRESERVED_EVIDENCE,
    )
    return Unobserved(
        identity=PositionIdentity(stage=stage, offset=1, survivors=(), pending=()),
        cut=1,
        kind="halt",
        reason=f"TransactionHalted: {diagnostic!r}",
        facts=halt_facts(diagnostic, (effect, SUPERSEDES), created_at),
    )


def _undo(**changed) -> Unobserved:
    arguments = {"related": IdentityRelation.SAME, "stage": "op-1-undo_started", **changed}
    return _halted(CREATES, NEW, NEW, **arguments)


def test_progress_fields_do_not_decide_the_cause():
    staging = _halted(REPLACES, OLD, STAGED, build=EXACT)
    exchange = _halted(REPLACES, NEW, ABSENT)
    foreign = _halted(REPLACES, OLD, _file(b"xyz", CREATED_AT), build=FileBuildRelation.DIVERGED)

    # One position, one effect, one progress and one engine reason: the entries differ.
    assert staging.identity == exchange.identity == foreign.identity
    assert staging.facts is not None and exchange.facts is not None and foreign.facts is not None
    assert staging.facts.reason == exchange.facts.reason == foreign.facts.reason
    assert [halt_cause(entry) for entry in (staging, exchange, foreign)] == [STAGING, EXCHANGE, UNRECOGNISED]


OTHER_REASON = HaltReason.PLAN_PRECONDITION_CHANGED


@pytest.mark.parametrize(
    ("entry", "cause"),
    [
        # What each cause is, for either kind of publication.
        pytest.param(_halted(CREATES, ABSENT, STAGED, build=EXACT), STAGING, id="staging-create"),
        pytest.param(_halted(REPLACES, OLD, STAGED, build=EXACT), STAGING, id="staging-replace"),
        pytest.param(_halted(REPLACES, NEW, ABSENT), EXCHANGE, id="exchange"),
        pytest.param(_undo(), UNDO, id="undo"),
        # The same facts under another engine reason.
        pytest.param(
            _halted(REPLACES, OLD, STAGED, build=EXACT, reason=OTHER_REASON), UNRECOGNISED, id="staging-reason"
        ),
        pytest.param(_halted(REPLACES, NEW, ABSENT, reason=OTHER_REASON), UNRECOGNISED, id="exchange-reason"),
        pytest.param(_undo(reason=OTHER_REASON), UNRECOGNISED, id="undo-reason"),
        # Staging: one fact short each.
        pytest.param(
            _halted(REPLACES, OLD, STAGED, build=EXACT, stage="op-2-started"), UNRECOGNISED, id="staging-stage"
        ),
        pytest.param(_halted(REPLACES, OLD, STAGED), UNRECOGNISED, id="staging-no-build-relation"),
        pytest.param(
            _halted(REPLACES, OLD, _file(b"xyz", CREATED_AT), build=EXACT), UNRECOGNISED, id="staging-other-bytes"
        ),
        pytest.param(
            _halted(REPLACES, OLD, _file(b"new", 0o600), build=EXACT), UNRECOGNISED, id="staging-another-mode"
        ),
        pytest.param(_halted(REPLACES, OLD, NEW, build=EXACT), UNRECOGNISED, id="staging-at-the-final-mode"),
        pytest.param(
            _halted(REPLACES, OLD, NEW, build=EXACT, created_at=PUBLISHED_AT),
            UNRECOGNISED,
            id="staging-created-at-the-final-mode",
        ),
        pytest.param(
            dataclasses.replace(_halted(REPLACES, OLD, STAGED, build=EXACT), identity=None),
            UNRECOGNISED,
            id="staging-at-no-known-stage",
        ),
        pytest.param(_halted(REPLACES, ABSENT, STAGED, build=EXACT), UNRECOGNISED, id="staging-live-is-gone"),
        pytest.param(
            _halted(REPLACES, _file(b"old", CREATED_AT), STAGED, build=EXACT),
            UNRECOGNISED,
            id="staging-live-at-another-mode",
        ),
        # Exchange: a creation displaces nothing, and the live entry must be the postimage.
        pytest.param(_halted(CREATES, NEW, ABSENT), UNRECOGNISED, id="exchange-of-a-create"),
        pytest.param(_halted(REPLACES, OLD, ABSENT), UNRECOGNISED, id="exchange-live-is-the-preimage"),
        pytest.param(_halted(REPLACES, NEW, OLD), UNRECOGNISED, id="exchange-both-present"),
        # Undo: the two names must be stated to be one file, of a creation, whole.
        pytest.param(_undo(related=IdentityRelation.DIFFERENT), UNRECOGNISED, id="undo-two-files"),
        pytest.param(_undo(related=None), UNRECOGNISED, id="undo-not-related"),
        pytest.param(
            _halted(REPLACES, NEW, NEW, related=IdentityRelation.SAME), UNRECOGNISED, id="undo-of-a-replacement"
        ),
        pytest.param(
            _halted(CREATES, STAGED, STAGED, related=IdentityRelation.SAME), UNRECOGNISED, id="undo-another-mode"
        ),
        pytest.param(
            _halted(CREATES, NEW, STAGED, related=IdentityRelation.SAME), UNRECOGNISED, id="undo-staging-differs"
        ),
        # An entry that is not a file where a cause needs one.
        pytest.param(
            _halted(REPLACES, OLD, DirectoryState(mode=CREATED_AT)), UNRECOGNISED, id="staging-is-a-directory"
        ),
        pytest.param(_halted(REPLACES, OLD, ObservedInaccessible()), UNRECOGNISED, id="staging-is-unreadable"),
        pytest.param(_halted(REPLACES, ObservedInaccessible(), ABSENT), UNRECOGNISED, id="live-is-unreadable"),
        pytest.param(
            _halted(CREATES, SymlinkState(target="leaf", mode=0o777), NEW), UNRECOGNISED, id="live-is-a-symlink"
        ),
        # Effects that publish no file at one path.
        pytest.param(
            _halted(
                CreateDirectory(effect_id="op-1", path="leaf", post=DirectoryState(mode=PUBLISHED_AT)),
                DirectoryState(mode=PUBLISHED_AT),
                DirectoryState(mode=PUBLISHED_AT),
                related=IdentityRelation.SAME,
            ),
            UNRECOGNISED,
            id="a-created-directory",
        ),
        pytest.param(
            _halted(
                MoveNoClobber(effect_id="op-1", source="other", destination="leaf", source_pre=NEW), NEW, ABSENT
            ),
            UNRECOGNISED,
            id="a-move",
        ),
        # A halt that carried no diagnostic.
        pytest.param(dataclasses.replace(_undo(), facts=None), UNRECOGNISED, id="no-facts"),
    ],
)
def test_hand_built_facts(entry: Unobserved, cause: str):
    assert halt_cause(entry) == cause


def test_an_entry_that_is_not_a_file_carries_its_kind_alone():
    facts = _halted(
        REPLACES, SymlinkState(target="run-data", mode=0o777), DirectoryState(mode=CREATED_AT), build=EXACT
    ).facts

    assert isinstance(facts, HaltFacts)
    assert [(entry.slot, entry.state, entry.build_relation) for entry in facts.observed] == [
        ("live", LeafState("symlink"), None),
        ("staging", LeafState("directory"), None),
    ]


@pytest.mark.parametrize(
    ("state", "kind"),
    [
        pytest.param(ObservedUnrecognized(st_mode=0o010600), "unrecognized", id="unrecognized"),
        pytest.param(ObservedContended(), "contended", id="contended"),
        pytest.param(ObservedInaccessible(), "inaccessible", id="inaccessible"),
    ],
)
def test_an_entry_the_engine_could_not_model_carries_its_kind_alone(state, kind):
    facts = _halted(REPLACES, OLD, state, build=EXACT).facts

    assert isinstance(facts, HaltFacts)
    [staging] = [entry for entry in facts.observed if entry.slot == "staging"]
    assert (staging.state, staging.build_relation) == (LeafState(kind), None)
