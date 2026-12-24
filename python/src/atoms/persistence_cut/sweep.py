"""Sweeping a recording: the cut policy, the enumeration of its positions, and the sweep
that recovers every state once and judges every position against what it was owed."""

from __future__ import annotations

import dataclasses
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal, Protocol

from atoms.core.effects import occurrences
from atoms.persistence_cut.cells import Cell, SweepAccounting, final_rename_state, survivor_product
from atoms.persistence_cut.judge import Act, CellResult, RecoverySpy, run_cell, world_digest
from atoms.persistence_cut.pin import HaltFacts, Unobserved, halt_facts, pin_mismatches, staging_creation_mode
from atoms.persistence_cut.projection import inspect
from atoms.persistence_cut.rebuild import reconstruct
from atoms.persistence_cut.renames import RenameCut, pending_renames
from atoms.persistence_cut.stages import (
    PREPARED,
    SEED,
    Position,
    PositionIdentity,
    PositionLabels,
    derive_stages,
)
from atoms.persistence_cut.state import Skip, apply_survivors, durable_state, maximal_survivors
from atoms.persistence_cut.stream import Stream
from atoms.persistence_cut.workload import (
    FIRST_CUT,
    CutRoot,
    Patcher,
    Recording,
    RecordingRefused,
    recorded_effects,
)
from atoms.persistence_cut.workspace import (
    FreshDirectory,
    Workspace,
    check_held_roots,
    let_go,
    recreate_directories,
    remove_fresh_directories,
    take_fresh_directories,
)

ZERO_VIOLATION = "zero-violation"
INCONCLUSIVE = "inconclusive"
VIOLATION = "violation"

_PRE_RECORD = ("full", "boundary")


@dataclass(frozen=True)
class CutPolicy:
    """Which survivor subsets are swept at each cut.

    `pending_cap` bounds the pending keys of a cut whose full powerset is swept; a wider
    cut raises `PendingCapExceeded`, never a sample. `pre_record` chooses what runs at
    the cuts before the act's `prepared` commit, where the act has no durable record and
    recovery has nothing of it to decide: `full` is the full powerset there too, and
    `boundary` is the subsets with no survivor, every survivor, each key alone and each
    key absent, whatever the width, with the number left out counted. From `prepared` on
    the selected rename model runs under the original key cap in both.
    """

    pending_cap: int = 12
    pre_record: Literal["full", "boundary"] = "full"
    rename_model: Literal["independent", "ext4-jbd2"] = "independent"

    def __post_init__(self) -> None:
        if self.rename_model not in ("independent", "ext4-jbd2"):
            raise ValueError(f"unknown rename_model: {self.rename_model!r}")
        if self.pre_record not in _PRE_RECORD:
            raise ValueError(f"pre_record is one of {_PRE_RECORD}, not {self.pre_record!r}")


# The policy of a sweep that names none: the full powerset at every cut, under the cap.
DEFAULT_POLICY = CutPolicy()


def enumerate_cells(
    source: Recording | Stream, *, policy: CutPolicy = DEFAULT_POLICY
) -> tuple[tuple[Cell, ...], SweepAccounting]:
    """Every reconstructible cell of a recording, with every position that reaches it.

    A recording is enumerated from its first cut, the seed world, and each position
    carries the last durable stage, whether the act is decided, and its identity. A bare
    stream, which has no stages, is enumerated from cut 0 with unlabelled positions; it
    has no `prepared` commit to bound a boundary policy, so one is refused with
    `ValueError`. Raises `PendingCapExceeded` when a cut whose full powerset the policy
    asks for holds more pending keys than `policy.pending_cap`.
    """
    boundary = policy.pre_record == "boundary"
    if isinstance(source, Stream):
        if policy.rename_model != "independent":
            raise ValueError("the ext4-jbd2 model requires a labelled recording")
        return survivor_product(source, pending_cap=policy.pending_cap, boundary=boundary)
    labels = PositionLabels(
        source.stream,
        source.txid,
        source.effects,
        source.stages,
        source.decision_position,
        source.first_cut,
        match_parent=policy.rename_model == "ext4-jbd2",
    )
    renames = None
    if policy.rename_model == "ext4-jbd2":
        renames = pending_renames(source.stream, source.txid, source.effects, labels.record_cut)
    return survivor_product(source.stream, pending_cap=policy.pending_cap, labels=labels,
                            boundary=boundary, renames=renames)


# --- where a cell is rebuilt -----------------------------------------------------------------


class CellRoots(Protocol):
    """Where each cell of a sweep is rebuilt."""

    def prepare(self) -> CutRoot:
        """The root for the next rebuild: its two directories exist and are empty."""
        ...

    def release(self, root: CutRoot) -> None:
        """The rebuild in `root` has been judged and is no longer needed."""
        ...


@dataclass(frozen=True)
class _InPlace:
    """The recorded root's own paths, emptied before every rebuild under the workspace's
    checks. Nothing is removed afterwards: the next rebuild, or `Workspace.discard`, does it."""

    workspace: Workspace
    root: CutRoot

    def prepare(self) -> CutRoot:
        recreate_directories(self.workspace, self.root.project_root, self.root.metadata_root)
        return self.root

    def release(self, root: CutRoot) -> None:
        return None


@dataclass(frozen=True)
class _Fresh:
    """Roots a callable names for each cell: written only where absent or empty, and
    removed once the cell is judged, provided they are still the directories written."""

    give: Callable[[], CutRoot]
    workspace: Workspace | None
    taken: dict[CutRoot, tuple[FreshDirectory, ...]] = field(default_factory=dict)

    def prepare(self) -> CutRoot:
        root = self.give()
        self._check(root)
        self.taken[root] = take_fresh_directories((root.project_root, root.metadata_root))
        return root

    def release(self, root: CutRoot) -> None:
        taken = self.taken.pop(root)
        try:
            self._check(root)
        except BaseException:
            let_go(taken)
            raise
        remove_fresh_directories(taken)

    def _check(self, root: CutRoot) -> None:
        """What the recording's workspace holds is all in place, and none of it here."""
        if self.workspace is not None:
            check_held_roots(self.workspace, rebuilt=(root.project_root, root.metadata_root))


def in_place_roots(recording: Recording) -> CellRoots:
    """The roots of an in-place sweep: the recording's own root, inside its workspace."""
    return _InPlace(recording.workload.workspace, recording.workload.root)


def fresh_roots(give: Callable[[], CutRoot], *, workspace: Workspace | None = None) -> CellRoots:
    """The roots of a sweep that rebuilds each cell where `give` says. Each directory it
    names must be absent or empty; `prepare` raises `WorkspaceRefused` otherwise. `release`
    raises it, and removes nothing, when either is no longer the directory rebuilt in.

    With the `workspace` of the recording swept, both also run `check_held_roots` on it, so
    that no root or bystander it holds is removed with a rebuild it was moved into."""
    return _Fresh(give, workspace)


# --- the report -------------------------------------------------------------------------------


@dataclass(frozen=True)
class StageCoverage:
    """One stage of the recording and the positions that cover it.

    `positions` counts the swept positions at which the stage was the last one durable.
    Stages that share a position (`co_located`) share their cuts, which carry the name of
    the last of them, so each of the group is covered by those positions and reports
    their count. `ordering_only` says the stage's own event left the durable state as it
    was. The first entry of a report is the `seed` label: the positions before any stage.
    """

    name: str
    positions: int
    co_located: bool
    ordering_only: bool


@dataclass(frozen=True)
class ConsumerDisagreement:
    """A position at which the consumer observed something other than it was owed."""

    position: Position
    expected: object
    observed: object


@dataclass(frozen=True)
class Residue:
    """A path of the act left unlike the seed in a state where the act was undecided."""

    position: Position
    path: str
    detail: str


@dataclass(frozen=True)
class SweepReport:
    """One sweep.

    `cells` is the number of states recovered, and `unique_recoveries` says the same under
    the name a consumer reads beside `positions_covered`, the positions those states stand
    for. `deduped`, `skips`, `probe_folded` and `left_out` are the enumeration's
    accounting: the sweep of some given cells cannot know them, and the caller that
    enumerated carries them over (`with_accounting`).

    The failure tuples are empty on a healthy sweep and name the cell and the fault when
    they are not: `disagreements` between the durable projection and the recovery model,
    `second_pass_violations`, `side_assertion_failures`, and, by position,
    `consumer_disagreements` (the consumer observed something other than it was owed) and
    `residue` (a path of the act left unlike the seed where the act was undecided).
    `unobserved` lists, by position, every state whose recovery ended in a halt or an
    explained refusal, where the consumer's assertion was not consulted, each halt with its
    facts; `check_pin` matches them against the positions a pin names.

    `stages` gives each stage its covered positions and whether it is co-located or
    ordering-only. `no_record_positions` counts the positions whose state held no record
    of the act, and `positions_before_record` the positions cut before the act's
    `prepared` commit, both over the states whose store could be read; the two are equal
    on a sweep whose every state was filed on the right side of that commit.

    `subprocess_cells`, `subprocess_disagreements`, `subprocess_halt_cells`,
    `named_tuple_cells_ran` and `designated_failures` belong to the synthetic scenarios'
    placement axis, named tuples and falsification arms, and are filled by their sweeper.
    A falsification run enumerates no cells at all: only `designated_failures` and
    `seconds` describe it, `cells` counts the designated cells that ran, and every other
    field is a structural zero meaning "not measured here".

    `tier` is always `model`: a sweep rebuilds modelled crash states on a live filesystem
    and says nothing of what a device does at a power cut.
    """

    cells: int
    deduped: int = 0
    skips: dict[str, int] = field(default_factory=dict)  # a copy: never the accounting's own dict
    disagreements: tuple[str, ...] = ()
    second_pass_violations: tuple[str, ...] = ()
    side_assertion_failures: tuple[str, ...] = ()
    named_tuple_cells_ran: int = 0
    preserved_drift_cells: int = 0
    subprocess_cells: int = 0
    subprocess_disagreements: tuple[str, ...] = ()
    designated_failures: tuple[str, ...] = ()
    # How many of `subprocess_cells` halted. The placement arm's sharpest assertion is
    # that the persisted halt diagnostic compares byte-exactly across processes, and a
    # scenario whose cells never halt asserts that vacuously -- so the count is reported
    # and a directed test requires it to be nonzero where halts are expected.
    subprocess_halt_cells: int = 0
    classified_cells: int = 0
    halted_cells: int = 0
    plan_halted_cells: int = 0
    assembly_halted_cells: int = 0
    settled_cells: int = 0
    refused_cells: int = 0
    failed_cells: int = 0
    no_record_cells: int = 0
    # `SweepAccounting.probe_folded`, carried through so the whole accounting of a sweep
    # can be compared across a change to the model.
    probe_folded: int = 0
    seconds: float = 0.0
    positions_covered: int = 0
    unique_recoveries: int = 0
    stages: tuple[StageCoverage, ...] = ()
    left_out: dict[str, int] = field(default_factory=dict)
    no_record_positions: int = 0
    positions_before_record: int = 0
    consumer_disagreements: tuple[ConsumerDisagreement, ...] = ()
    unobserved: tuple[Unobserved, ...] = ()
    residue: tuple[Residue, ...] = ()
    tier: str = "model"
    rename_model: str | None = None
    rename_cuts: tuple[RenameCut, ...] = ()

    @property
    def verdict(self) -> str:
        """`zero-violation`, `inconclusive` or `violation`.

        `zero-violation` only when every covered position has a matching observation on
        both entries and nothing failed. `inconclusive` when the only shortfall is
        positions whose state ended in a halt consistent with the recovery model or in an
        explained refusal: it certifies nothing, whatever the counts. `violation`
        otherwise.
        """
        if (
            self.disagreements
            or self.second_pass_violations
            or self.side_assertion_failures
            or self.consumer_disagreements
            or self.residue
            or self.subprocess_disagreements
            or self.designated_failures
        ):
            return VIOLATION
        return INCONCLUSIVE if self.unobserved else ZERO_VIOLATION

    def check_pin(self, pin: Sequence[tuple[PositionIdentity, str]]) -> tuple[str, ...]:
        """Every way the unobserved positions and `pin` fail to match one to one, as
        text; empty when they match.

        `pin` holds one `(identity, cause)` pair for each position known to be unobserved
        and tracked in an open task: the identity as `unobserved` lists it, and the cause
        `halt_cause` gives. A pinned test asserts that this is empty and that `verdict` is
        `inconclusive`, and keeps every other assertion of a clean sweep; it certifies
        nothing.

        Raises `ValueError` for a pin that could not be exact: one that holds an identity
        twice, names anything but one of `halt_cause`'s named causes, or names a position
        before the act's `prepared` commit, where two recordings of one act need not list
        equal positions. An unobserved position there is a mismatch whatever the pin
        holds. Also raises it for the report of a bare stream, which has no stages.
        """
        names = [stage.name for stage in self.stages]
        if PREPARED not in names:
            raise ValueError("the report has no prepared stage, so no position of it can be pinned")
        return pin_mismatches(self.unobserved, pin, before_record=names[: names.index(PREPARED)])

    def to_json(self) -> dict[str, object]:
        """The report as plain JSON values. An observation or an owed value is given by
        its `repr`, since a consumer's values are its own."""

        def identity(found: PositionIdentity | None) -> dict[str, object] | None:
            if found is None:
                return None
            return {
                "stage": found.stage,
                "offset": found.offset,
                "survivors": [list(key) for key in found.survivors],
                "pending": [list(key) for key in found.pending],
                "predecessors": [list(key) for key in found.predecessors],
            }

        def position(found: Position) -> dict[str, object]:
            return {
                "cut": found.cut,
                "stage": found.stage,
                "decided": found.decided,
                "identity": identity(found.identity),
            }

        # `asdict` copies every value it meets, and a consumer's need not be copyable.
        counted = dataclasses.replace(
            self, stages=(), consumer_disagreements=(), unobserved=(), residue=()
        )
        document: dict[str, object] = dataclasses.asdict(counted)
        for name in (
            "disagreements",
            "second_pass_violations",
            "side_assertion_failures",
            "subprocess_disagreements",
            "designated_failures",
        ):
            document[name] = list(getattr(self, name))
        document["rename_cuts"] = _plain(document["rename_cuts"])
        document["verdict"] = self.verdict
        document["stages"] = [dataclasses.asdict(stage) for stage in self.stages]
        document["consumer_disagreements"] = [
            {
                "position": position(entry.position),
                "expected": repr(entry.expected),
                "observed": repr(entry.observed),
            }
            for entry in self.consumer_disagreements
        ]
        document["unobserved"] = [
            {
                "identity": identity(entry.identity),
                "cut": entry.cut,
                "kind": entry.kind,
                "reason": entry.reason,
                "facts": None if entry.facts is None else _plain(dataclasses.asdict(entry.facts)),
            }
            for entry in self.unobserved
        ]
        document["residue"] = [
            {"position": position(entry.position), "path": entry.path, "detail": entry.detail}
            for entry in self.residue
        ]
        return document


def _plain(value: object) -> object:
    """`value` with every tuple in it a list, as JSON reads it back."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def with_accounting(report: SweepReport, accounting: SweepAccounting) -> SweepReport:
    """`report` carrying the accounting of the enumeration its cells came from."""
    # Synthetic sweeps can append named move cells with no positions.
    if (report.cells < accounting.cells or report.positions_covered != accounting.positions_covered
            or accounting.positions_covered != accounting.cells + accounting.deduped):
        raise ValueError("incomplete enumeration coverage")
    return dataclasses.replace(
        report,
        rename_model=accounting.rename_model if report.cells == accounting.cells else None,
        rename_cuts=accounting.rename_cuts,
        deduped=accounting.deduped,
        skips=dict(accounting.skips),
        probe_folded=accounting.probe_folded,
        left_out=dict(accounting.left_out),
    )


# --- the sweep --------------------------------------------------------------------------------


def _stage_coverage(stream: Stream, txid: str, labelled: Counter[str | None]) -> tuple[StageCoverage, ...]:
    stages = derive_stages(stream, txid)
    # Of stages sharing a position, the last one names their cuts.
    naming = {stage.position: stage.name for stage in stages}
    return (
        StageCoverage(SEED, labelled[SEED], co_located=False, ordering_only=False),
        *(
            StageCoverage(
                stage.name,
                labelled[naming[stage.position]],
                co_located=stage.co_located,
                ordering_only=stage.ordering_only,
            )
            for stage in stages
        ),
    )


def _facts(stream: Stream, result: CellResult) -> HaltFacts | None:
    """The facts of a halted state, from the act's record as it was read after the hook;
    `None` where the hook did not halt or the record holds no diagnostic."""
    record = result.record
    if not result.halted or record is None or record.halt_diagnostic is None:
        return None
    diagnostic = record.halt_diagnostic
    return halt_facts(
        diagnostic,
        record.spec.effects,
        None
        if diagnostic.effect_id is None
        else staging_creation_mode(stream, record.txid, diagnostic.effect_id),
    )


def sweep_cells(
    stream: Stream,
    cells: Sequence[Cell],
    *,
    txid: str | None,
    roots: CellRoots,
    observe: Callable[[CutRoot], object],
    expect: Callable[[Position], object],
    storage,
    allowlist,
    patcher: Patcher,
    earlier_records: Mapping[str, tuple] | None = None,
    after_rebuild: Callable[[Path, Path], object] | None = None,
    on_result: Callable[[Cell, CellResult], object] | None = None,
) -> SweepReport:
    """Recover each of `cells` once and judge every position it stands for.

    Each cell is rebuilt where `roots` says, `after_rebuild(project_root, metadata_root)`
    runs if given, and `observe(root)` is called twice, as `judge.run_cell` describes.
    `expect(position)` is then evaluated for every position of a state the hook observed
    and compared with that state's observation. `on_result(cell, result)` hands each
    cell's judgment to the caller.

    `txid` is the act's transaction. With it the judge projects that transaction's
    record, the positional cross-check holds every position cut before the act's
    `prepared` commit to a state with no record of the act and every later one to a state
    with one, the residue rule runs, and each unobserved position carries its identity
    and, for a halt, its facts.
    `earlier_records` is the projection of every record the seed held, as
    `check_recording` returns it; each is compared in every state whose store can be read.

    `txid=None` is for a bare stream, which has no act txid, stages or effect paths: the
    store's last row is projected, and the record rule, the cross-check, the residue rule
    and the earlier-record comparison are off. `earlier_records` must then be `None`.

    Installs a spy on recovery's classification through `patcher`, and undoes that patcher
    before returning or raising. A failure to rebuild a cell re-raises from here.
    """
    if txid is None and earlier_records is not None:
        raise ValueError("earlier records are compared for an act's transaction; none was named")
    started = time.monotonic()
    act: Act | None = None
    record_cut: int | None = None
    if txid is not None:
        act = Act(
            txid=txid,
            paths=tuple(
                f"project/{occurrence.path}"
                for effect in recorded_effects(stream, txid)
                for occurrence in occurrences(effect)
            ),
            seed=durable_state(stream, FIRST_CUT).tree,
            earlier_records=earlier_records,
        )
        record_cut = stream.commit_index(PREPARED) + 1

    disagreements: list[str] = []
    second_pass: list[str] = []
    side: list[str] = []
    consumer: list[ConsumerDisagreement] = []
    unobserved: list[Unobserved] = []
    residue: list[Residue] = []
    totals: Counter[str] = Counter()
    labelled: Counter[str | None] = Counter()
    no_record_positions = 0
    positions_before_record = 0

    spy = RecoverySpy(patcher)
    try:
        for index, cell in enumerate(cells):
            root = roots.prepare()
            try:
                result = run_cell(
                    cell,
                    (root.project_root, root.metadata_root),
                    storage,
                    observe=partial(observe, root),
                    spy=spy,
                    allowlist=allowlist,
                    act=act,
                    after_rebuild=after_rebuild,
                )
            finally:
                roots.release(root)

            where = f"cell {index} cut={cell.cut}"
            if result.disagreement is not None:
                disagreements.append(f"{where}: {result.disagreement}")
            if result.second_pass_violation is not None:
                second_pass.append(f"{where}: {result.second_pass_violation}")
            side.extend(f"{where}: {item}" for item in result.side_assertion_failures)
            counts = result.counts
            totals["classified"] += min(counts["classified"], 1)
            for bucket in ("halted", "plan_halted", "assembly_halted", "refused", "failed", "no_record", "settled"):
                totals[bucket] += counts[bucket]
            totals["drift"] += counts["drift_preserved"]
            labelled.update(position.stage for position in cell.positions)

            if result.unobserved is not None:
                kind, reason = result.unobserved
                facts = None if act is None else _facts(stream, result)
                if cell.positions:
                    unobserved.extend(
                        Unobserved(position.identity, position.cut, kind, reason, facts)
                        for position in cell.positions
                    )
                else:
                    unobserved.append(Unobserved(None, cell.cut, kind, reason, facts))
            elif not counts["failed"]:
                for position in cell.positions:
                    owed = expect(position)
                    if owed != result.observation:
                        consumer.append(ConsumerDisagreement(position, owed, result.observation))
            residue.extend(
                Residue(position, path, detail)
                for position in cell.positions
                for path, detail in result.residue
            )

            # The record rule. A refused or failed state's store was never read, so it
            # is on neither side.
            if record_cut is not None and not (counts["refused"] or counts["failed"]):
                holds_record = result.projection is not None
                before = [position.cut for position in cell.positions if position.cut < record_cut]
                positions_before_record += len(before)
                if not holds_record:
                    no_record_positions += len(cell.positions)
                misfiled = (
                    before if holds_record else [p.cut for p in cell.positions if p.cut >= record_cut]
                )
                if misfiled:
                    side.append(
                        f"{where}: the state holds {'a' if holds_record else 'no'} record of the act, "
                        f"but its positions at cuts {misfiled} lie "
                        f"{'before' if holds_record else 'at or after'} the act's prepared commit"
                    )

            if on_result is not None:
                on_result(cell, result)
    finally:
        patcher.undo()

    # Every cell lands in exactly one outcome bucket, and the buckets must add back up to
    # the cells run. A regression that stopped classifying moves cells between buckets
    # rather than failing anything, so only a partition check notices. `classified`
    # counts cells that reached `classify_recovery`, the recovery model's halts included;
    # `assembly_halted` are halts raised before classification.
    partition = sum(
        totals[bucket]
        for bucket in ("classified", "assembly_halted", "refused", "failed", "no_record", "settled")
    )
    if partition != len(cells):
        side.append(
            "outcome buckets do not partition the sweep -- "
            f"classified={totals['classified']} assembly_halted={totals['assembly_halted']} "
            f"refused={totals['refused']} failed={totals['failed']} "
            f"no_record={totals['no_record']} settled={totals['settled']} "
            f"sum={partition} cells={len(cells)}"
        )

    return SweepReport(
        cells=len(cells),
        disagreements=tuple(disagreements),
        second_pass_violations=tuple(second_pass),
        side_assertion_failures=tuple(side),
        preserved_drift_cells=totals["drift"],
        classified_cells=totals["classified"],
        halted_cells=totals["halted"],
        plan_halted_cells=totals["plan_halted"],
        assembly_halted_cells=totals["assembly_halted"],
        settled_cells=totals["settled"],
        refused_cells=totals["refused"],
        failed_cells=totals["failed"],
        no_record_cells=totals["no_record"],
        seconds=time.monotonic() - started,
        positions_covered=sum(len(cell.positions) for cell in cells),
        unique_recoveries=len(cells),
        stages=() if txid is None else _stage_coverage(stream, txid, labelled),
        no_record_positions=no_record_positions,
        positions_before_record=positions_before_record,
        consumer_disagreements=tuple(consumer),
        unobserved=tuple(unobserved),
        residue=tuple(residue),
    )


def check_recording(
    recording: Recording, roots: CellRoots, *, storage, allowlist, policy: CutPolicy = DEFAULT_POLICY
) -> Mapping[str, tuple]:
    """Check that `recording` rebuilds to the live worlds it recorded, and return the
    projection of every record its seed held, by txid.

    Before any recovery, where `roots` says: the seed cell is rebuilt and its digest
    compared with `recording.seed_digest`; the seed's records are read from that rebuilt
    cell, through one binding; then the end cut is rebuilt with every pending unit's
    maximal survivor subset and compared with `recording.final_digest`. A seed with no
    store gives an empty mapping.

    Raises `RecordingRefused`, naming which world differs, when either does: a recording
    that missed a write, or holds a seed other than the one the act ran on, would be swept
    as something that never existed. Also raises it when the seed already holds a record
    of `recording.txid`, which cannot then be the act's own.
    """
    name = recording.workload.name
    stream = recording.stream
    records: Mapping[str, tuple] = {}
    root = roots.prepare()
    try:
        reconstruct(durable_state(stream, recording.first_cut), root.project_root, root.metadata_root)
        if world_digest(root.project_root, root.metadata_root) != recording.seed_digest:
            raise RecordingRefused(
                f"{name}: the seed world rebuilt from the recording differs from the live "
                "seed world the act ran on"
            )
        if (root.metadata_root / "atoms.db").exists():
            records = inspect(root.project_root, root.metadata_root, storage, allowlist)["records"]
    finally:
        roots.release(root)
    if recording.txid in records:
        raise RecordingRefused(
            f"{name}: the seed already holds a record of transaction {recording.txid}, "
            "which cannot then be the act's own"
        )

    end = len(stream.events)
    pairs = ()
    if policy.rename_model == "ext4-jbd2":
        prepared = stream.commit_index(PREPARED) + 1
        pairs = pending_renames(stream, recording.txid, recording.effects, prepared).get(end, ())
    final = (final_rename_state(stream, pairs) if pairs else
             apply_survivors(durable_state(stream, end), stream, end, maximal_survivors(stream, end)))
    if isinstance(final, Skip):
        raise RecordingRefused(
            f"{name}: the end of the recording cannot be rebuilt with every pending unit "
            f"surviving: {final.reason}"
        )
    root = roots.prepare()
    try:
        reconstruct(final, root.project_root, root.metadata_root)
        if world_digest(root.project_root, root.metadata_root) != recording.final_digest:
            raise RecordingRefused(
                f"{name}: the final world rebuilt from the recording differs from the live "
                "final world the act left"
            )
    finally:
        roots.release(root)
    return records


def sweep(
    recording: Recording,
    *,
    observe: Callable[[CutRoot], object],
    expect: Callable[[Position], object],
    storage,
    allowlist,
    patcher: Patcher,
    policy: CutPolicy = DEFAULT_POLICY,
    roots: Callable[[], CutRoot] | None = None,
) -> SweepReport:
    """Sweep `recording`: recover every state its cuts can leave, once, through the
    consumer's own entry, and say for every position whether the consumer saw what it was
    owed.

    `observe(root)` is the consumer's whole fresh entry and read: it opens what it must,
    which is the only recovery, and returns a comparable value. It is called twice per
    state. When it raises, the exception's explicit cause chain decides: an engine halt
    or an access refusal leaves the state's positions unobserved, and anything else fails
    the cell. `expect(position)` returns the value owed at a position and is evaluated for
    every position of every observed state. `storage` and `allowlist` are what the
    harness's own read of the store binds with, after the hook: a consumer passes its
    production profile and the production allowlist.

    `roots=None` rebuilds each state in place, at the recorded root's own paths, inside
    the recording's workspace. Before every rebuild the workspace and every root and
    bystander recorded in it are checked against what the harness holds, and a failed
    check raises `WorkspaceRefused` before anything is removed or written. Otherwise
    `roots()` gives fresh roots for each state. Each directory it names must be absent or
    empty, and is removed once the state is judged. `WorkspaceRefused` is raised, and
    nothing removed, when one is neither, when after the hook one is no longer the directory
    rebuilt in, or when those checks of the workspace fail.

    Before any recovery the recording is checked against the live worlds it recorded
    (`check_recording`); `RecordingRefused` is raised when the seed or the final world
    does not rebuild, or the seed already holds the act's txid. `PendingCapExceeded` is
    raised as `enumerate_cells` raises it. A rebuild that fails partway re-raises.

    **The patcher must be made for this call.** `sweep` puts a spy on recovery's
    classification and undoes every patch it installed before it returns or raises, by
    calling `patcher.undo()`, which reverts everything on that patcher: a patch the
    caller put on the same object is undone with them. Pass a fresh
    `pytest.MonkeyPatch()`, never a shared fixture. Only a refusal raised before the
    first recovery, by the checks above, leaves the patcher alone.

    The report's verdict is `zero-violation`, `inconclusive` or `violation`
    (`SweepReport.verdict`); only the first certifies the consumer's assertion.
    """
    cell_roots = in_place_roots(recording) if roots is None else fresh_roots(
        roots, workspace=recording.workload.workspace
    )
    earlier = check_recording(recording, cell_roots, storage=storage, allowlist=allowlist, policy=policy)
    cells, accounting = enumerate_cells(recording, policy=policy)
    identities = {p.identity for cell in cells for p in cell.positions}
    if (None in identities or len(identities) != accounting.positions_covered
            or len(cells) != accounting.cells):
        raise ValueError("missing or duplicate position identity")
    report = sweep_cells(
        recording.stream,
        cells,
        txid=recording.txid,
        roots=cell_roots,
        observe=observe,
        expect=expect,
        storage=storage,
        allowlist=allowlist,
        patcher=patcher,
        earlier_records=earlier,
    )
    return with_accounting(report, accounting)
