"""The synthetic scenarios' half of the persistence-cut model: what is bound to this suite.

`atoms.persistence_cut` holds the generic model. Here are the pieces that import test code
or a test framework, or patch the production allowlist: the lease entry under a test
allowlist, the exerciser binding, the subprocess placement, the sabotage tables with their
designated checks, and the `Sweeper` behind the `cut_matrix` fixture.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import itertools
import sqlite3
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import ClassVar

from atoms.fs.platform import select_backend
from atoms.persistence_cut.cells import (
    Cell,
    complete_named_cell,
    named_tuples,
)
from atoms.persistence_cut.judge import CellResult, Refused, run_cell, world_digest
from atoms.persistence_cut.projection import inspect
from atoms.persistence_cut.rebuild import (
    create_roots,
    discard_roots,
    realign_durable_identities,
    reconstruct,
)
from atoms.persistence_cut.recorder import (
    RecordingCutBackend,
    attach_store_sequencer,
    backup_db,
    snapshot_seed,
)
from atoms.persistence_cut.sabotage import (
    Designated,
    Sabotage,
    audit_sabotage,
    designated_cell,
    install_sabotage,
)
from atoms.persistence_cut.state import Skip, apply_survivors, durable_state, maximal_survivors
from atoms.persistence_cut.stream import Commit, Mutation, Seed, Stream, Unit
from atoms.persistence_cut.sweep import enumerate_cells

# --- top-level recording -----------------------------------------------------------


def record_scenario(
    entry,
    ingredients,
    monkeypatch,
    *,
    caught: bool = False,
    sabotage: Sabotage | None = None,
) -> Stream:
    """Seed, snapshot event 0, and record only the transaction (controller ruling).

    Bootstrap (`setup_clean`: seed the world, register the root) is seed-owned per
    the specification and runs unrecorded, through the plain backend. `snapshot_seed`
    captures the tree bootstrap produced -- including the store `register_root` just
    created -- as the durable-state fold's starting overlay, so the recorded stream
    never enumerates it as entry-unit mutation. Only afterwards is the backend wrapped
    and the transaction alone run through it. `final_world_digest` is computed last, so
    the fidelity self-check has a live-world target to compare against.

    `sabotage` is one the specification `Sabotage` arm, installed for this recording only and
    audited on the way out: an arm that swallowed a different number of barriers than it
    declared has silently stopped suppressing the thing it names -- an engine refactor
    moving a flush, a scenario growing a second one -- and must fail here rather than
    hand back a stream whose designated check would then quietly pass.
    """
    from tests.exerciser import setup_clean, transact, transact_caught

    backend, project_root, metadata_root, storage = ingredients
    setup_clean(entry, ingredients, monkeypatch)

    stream = Stream()
    if sabotage is not None:
        install_sabotage(stream, sabotage)
    snapshot_seed(project_root, metadata_root, stream)
    db_path = Path(metadata_root) / "atoms.db"
    stream.backups[0] = backup_db(db_path) if db_path.exists() else None
    stream.events.append(Seed(world_digest(project_root, metadata_root), 0))

    recorder = RecordingCutBackend(backend, stream)
    recorded_ingredients = (recorder, project_root, metadata_root, storage)
    attach_store_sequencer(
        stream,
        monkeypatch,
        metadata_root,
        stale_commit=None if sabotage is None else sabotage.stale_commit,
    )

    if caught:
        transact_caught(entry, recorded_ingredients, monkeypatch)
    else:
        stream.returned_outcome = transact(entry, recorded_ingredients).outcome

    stream.final_world_digest = world_digest(project_root, metadata_root)
    if sabotage is not None:
        audit_sabotage(stream, sabotage)
    return stream


def durable_projection(project_root, metadata_root, storage, allowlist) -> dict | None:
    """`projection.inspect`'s canonical projection, serialized -- the one reader both
    children use.

    `tests/fixtures/coordinator/coordinator_child.py` (the recovery placement) and `tests/fixtures/coordinator/execute_child.py`
    (the whole-cell placement) both call this rather than each growing its own projection
    reader, and the serializer is `tests/exerciser.py`'s, shared with the in-process
    `_durable_projection` -- so "the projection" means one thing in every process the
    matrix runs code in.
    """
    from tests.exerciser import serialize_projection

    return serialize_projection(
        inspect(Path(project_root), Path(metadata_root), storage, allowlist)["projection"]
    )


def enter_lease(
    project_root: Path, metadata_root: Path, captured, *, storage, monkeypatch, allowlist
) -> str:
    """One fresh lease entry -- the real composition root, recovery running at entry.

    With its keywords bound it is the `enter` hook `run_cell` takes: it returns
    `"resolved"` or `"halted"`, or raises `Refused`.

    The spy is installed on `atoms.coordinator.recover.classify_recovery`
    (`recover.py:59` binds the name at import from `atoms.core.recovery`, and
    `recover.resolve` calls it once per resolution at `recover.py:712`), which is the
    lease-entry recovery's classification point -- `commit.py`/`execute.py` hold their
    own bindings for the originating-command routes, and patching those would capture
    nothing here.

    `CERTIFIED_ALLOWLIST` is patched here too, not left to whatever an earlier recording
    happened to leave installed: `root.py` is the single production bind call site and it ships empty, so a lease entry that did not patch it would refuse
    every volume -- and one that relied on a *leaked* patch would silently depend on the
    recording's roots still being the same mount.
    """
    from atoms.chain.errors import ChainStateInvalid
    from atoms.coordinator import recover, root
    from atoms.core.errors import TransactionHalted
    from atoms.store.errors import MetadataStoreInvalid

    with monkeypatch.context() as patched:
        classify = recover.classify_recovery

        def capture(snapshot):
            plan = classify(snapshot)
            captured.append((snapshot, plan))
            return plan

        patched.setattr(recover, "classify_recovery", capture)
        patched.setattr(root, "CERTIFIED_ALLOWLIST", allowlist)
        try:
            with root._recovery_lease(
                select_backend(), str(project_root), str(metadata_root), storage
            ):
                pass
        except TransactionHalted:
            return "halted"
        except PermissionError as refused:
            raise Refused(f"{type(refused).__name__}: {refused}") from refused
        except OSError as refused:
            if refused.errno not in {errno.EACCES, errno.EPERM}:
                raise
            raise Refused(f"{type(refused).__name__}: {refused}") from refused
        except (ChainStateInvalid, MetadataStoreInvalid) as refused:
            raise Refused(f"{type(refused).__name__}: {refused}") from refused
    return "resolved"


def cell_roots(ext4_volume: Path, slot: str) -> tuple[Path, Path]:
    """The roots a cell named `slot` is reconstructed into, named here rather than spelled
    twice: a caller that passes `retain=True` needs to find them afterwards."""
    return Path(ext4_volume) / f"{slot}-project", Path(ext4_volume) / f"{slot}-metadata"


def run_cell_in_a_fresh_process(
    cell: Cell,
    ext4_volume: Path,
    *,
    slot: str,
    drift=None,
) -> dict:
    """Reconstruct one cell and run its **first** recovery in a fresh process.

    Steps 1 and 2 of `run_cell` are performed identically -- reconstruct, then
    `realign_durable_identities` before anything recovers, then the family's drift -- and
    the lease entry that follows is `tests/fixtures/coordinator/coordinator_child.py`, the same child the kill
    matrix's `_recover` spawns, rather than an in-process `root._recovery_lease`. The
    child builds its own allowlist from its own roots, so nothing about the parent's
    patched module state can leak into the placement being measured; that is the point of
    the arm.

    Returns the child's parsed JSON (`halted`, `projection`, `lease`, `durable`). The
    caller compares the `projection` against the in-process cell's, serialized by the
    same `serialize_projection`. The reconstructed roots are always discarded: the child
    already read everything the comparison needs.

    The two child config keys are this arm's alone: `projection` (the document to
    compare) and `torn_blobs` (a reconstructed cut can carry a durable `blob` row whose
    bytes were still pending, which is a defect anywhere else and a fact here).
    """
    from tests.coordinator.test_coordinator_kill_matrix import _recover

    project_root, metadata_root = cell_roots(ext4_volume, slot)
    create_roots(project_root, metadata_root)
    reconstruct(cell.state, project_root, metadata_root)
    realign_durable_identities(project_root, metadata_root)
    if drift is not None:
        # Same carve-out as `run_cell`: a cut predating the drift target's own directory
        # simply runs undrifted.
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            drift(Path(project_root))
    try:
        return _recover(
            project_root, metadata_root, {"projection": True, "torn_blobs": True}
        )
    finally:
        discard_roots(project_root, metadata_root)


def _placement_complaints(result: CellResult, child: dict) -> tuple[str, ...]:
    """Every way the fresh-process placement of one cell disagrees with the in-process
    one.

    Three comparisons, in widening order of what they would catch:

    - the **halt** verdict: both placements must either raise `TransactionHalted` at
      lease entry or neither must;
    - the **persisted halt diagnostic**, byte-exactly. `encode_diagnostic` is
      token-free, so there is nothing here to alpha-rename and no reason to compare up
      to anything -- a single differing byte is a real divergence;
    - the whole canonical **projection**, up to `serialize_projection` -- state, commit
      decision, rollback result, journals, and whether the record is still active.

    The diagnostic is compared on its own as well as inside the projection so a failure
    names the halt rather than dumping the whole document twice.
    """
    from tests.exerciser import serialize_projection

    expected = serialize_projection(result.projection)
    complaints: list[str] = []
    if bool(child["halted"]) != result.halted:
        complaints.append(
            f"the child {'halted' if child['halted'] else 'resolved'} where the "
            f"in-process placement {'halted' if result.halted else 'resolved'}"
        )
    left = None if expected is None else expected["halt_diagnostic"]
    right = None if child["projection"] is None else child["projection"]["halt_diagnostic"]
    if left != right:
        complaints.append(
            f"the persisted halt diagnostic differs across placements: {left!r} != {right!r}"
        )
    if child["projection"] != expected:
        complaints.append(
            f"the child's projection {child['projection']!r} disagrees with the "
            f"in-process {expected!r}"
        )
    return tuple(complaints)


# --- the specification sabotage arms and their designated checks --------------------------


def _window_label(stream: Stream) -> str | None:
    """The label of the most recent store `Commit` -- the recording-time window an arm
    suppresses inside. `"e1-started"` is open from the moment the first effect's journal
    row is durably STARTED until its `DONE` row commits, which is exactly the interval
    the specification arms 2-4 say a mutation must become durable in."""
    for event in reversed(stream.events):
        if type(event) is Commit:
            return event.label
    return None


def _published_insert(stream: Stream, kind: str, covered: frozenset) -> Unit | None:
    """The publication rename's `insert` unit, when this flush is the barrier that
    publishes it, and `None` otherwise.

    Every effect in the matrix publishes by renaming a verified scratch object over its
    live name -- a two-unit `remove`+`insert` `Mutation` -- and then flushing the
    directory that must hold the new name before the effect's `DONE` row commits. So
    "the flush that covers the most recent transfer's insert, inside the `e1-started`
    window" identifies that barrier without the recorder having to know any path: it is
    found from the recorded stream's own shape, the same way `named_tuples` and
    `_mkdir_publication_cut` find theirs.
    """
    if kind != "directory" or _window_label(stream) != "e1-started":
        return None
    last = next(
        (event for event in reversed(stream.events) if type(event) is Mutation), None
    )
    if last is None or len(last.units) != 2:
        return None
    by_change = {unit.change: unit for unit in last.units}
    if set(by_change) != {"remove", "insert"}:
        return None
    insert = by_change["insert"]
    return insert if insert.key in covered else None


def _blobs_directory_flush(stream: Stream, kind: str, covered: frozenset) -> bool:
    """Arm 1: `promote_staging`'s `flush_directory` over `blobs/sha256`, matched by that
    directory's own token (a seed-era object -- `ensure_metadata_layout` builds the blob
    store before any recording starts, so it is in `seed_entries`, never a `Mutation`)."""
    from atoms.store.blobs import BLOBS_DIRECTORY, SHA256_DIRECTORY

    if kind != "directory":
        return False
    blobs = stream.seed_entries[(stream.roots["metadata"], BLOBS_DIRECTORY)]
    sha256 = stream.seed_entries[(blobs, SHA256_DIRECTORY)]
    return any(key[0] == "entry" and key[1] == sha256 for key in covered)


def _publication_flush(stream: Stream, kind: str, covered: frozenset) -> bool:
    """Arms 2 and 3: the flush that makes an effect's publication rename durable.

    Arm 2 (`minimal-create`) owes one swallow -- `create_file.py`'s single
    `flush_directory(site.parent_fd)` between the transfer and `DONE`.

    Arm 3 (`minimal-move`) owes **two**, and that is a measured property of the
    scenario rather than a wider net: `minimal-move` moves `d/source.txt` to
    `d/destination.txt`, so `move.py`'s destination-parent flush and the source-parent
    flush that follows it are the *same directory*, and each would separately publish
    the transfer's insert. Suppressing only the first would leave the second covering
    it, and the arm would silently suppress nothing at all. "The move's destination-parent
    flush" is therefore every post-transfer flush of that parent, and the arm's declared
    swallow count is what pins it: a scenario whose source and destination parents
    differ would owe exactly one.
    """
    return _published_insert(stream, kind, covered) is not None


def _live_parent_flush(stream: Stream, kind: str, covered: frozenset) -> bool:
    """Arm 4: `create_directory.py`'s live-parent flush, the *first* of the specification two
    cross-directory publication flushes -- distinguished from the `work/` flush that
    follows it by the published name's parent being the project root."""
    insert = _published_insert(stream, kind, covered)
    return insert is not None and insert.key[1] == stream.roots["project"]


def blob_integrity_failures(metadata_root: Path) -> tuple[str, ...]:
    """Every way the reconstructed store fails to resolve a blob its record references
    (the specification arm 1's "a record-referenced blob absent or short").

    "Referenced" is the record's **final surface**: the content the transaction promised
    to materialize, which is what the payload capture stages and `promote_staging`
    publishes. A `pre` fingerprint's digest is deliberately not included -- it describes
    a file already on disk and no scenario stages a blob for it, so demanding a leaf for
    it would fail every healthy store.

    The spec is decoded with production's own `from_canonical_json`, never re-parsed by
    hand, so a spec shape this test cannot read is a real decode failure.

    The referenced set is asserted nonempty, for the same reason arms 2-5 assert their
    cell reached the recovery model: the passing answer here is "no failures", so a designated cell whose
    record referenced no blob at all -- a cut before the record, a spec of directory-only
    effects -- would pass by checking nothing.
    """
    from atoms.core.canonical import from_canonical_json
    from atoms.core.fingerprint import FileState
    from atoms.store.blobs import BLOBS_DIRECTORY, SHA256_DIRECTORY, digest_to_leaf

    metadata_root = Path(metadata_root)
    db_path = metadata_root / "atoms.db"
    if not db_path.exists():
        return ("the reconstructed world holds no store",)
    connection = sqlite3.connect(db_path)
    try:
        indexed = {
            digest: byte_len
            for digest, byte_len in connection.execute(
                "SELECT digest, byte_len FROM blob"
            )
        }
        specs = [
            row[0] for row in connection.execute("SELECT spec_json FROM transaction_record")
        ]
    finally:
        connection.close()

    referenced = {
        entry.state.content_hash
        for spec_json in specs
        for entry in from_canonical_json(spec_json).final_surface
        if type(entry.state) is FileState
    }
    assert referenced, (
        "no record in the reconstructed store references a blob: the blob-integrity "
        "check would pass without examining anything"
    )
    blobs = metadata_root / BLOBS_DIRECTORY / SHA256_DIRECTORY
    failures: list[str] = []
    for digest in sorted(referenced):
        if digest not in indexed:
            failures.append(f"{digest} is referenced by the record but not indexed")
            continue
        leaf = blobs / digest_to_leaf(digest)
        if not leaf.exists():
            failures.append(f"{digest} is indexed but its leaf is absent")
            continue
        content = leaf.read_bytes()
        if len(content) != indexed[digest]:
            failures.append(
                f"{digest} is {len(content)} bytes, the index says {indexed[digest]}"
            )
        elif "sha256:" + hashlib.sha256(content).hexdigest() != digest:
            failures.append(f"the leaf named {digest} hashes to something else")
    return tuple(failures)


def _blob_integrity_failed(designated: Designated) -> bool:
    """Arm 1, judged on the reconstructed store before recovery touches it.

    Measured (Task 9): recovery over the sabotaged world resolves *cleanly* -- the
    record is still `PREPARED`, so the plan undoes nothing, and nothing else ever opens
    the missing blob. `list_unindexed_blobs` walks the leaves that are present and so
    cannot see an indexed digest with no leaf either, which is why not one of the
    sweep's own assertions notices. This designated check is the only instrument that
    does, which is exactly why the specification gives the arm its own named failure rather than
    hoping some cell differs.
    """
    return bool(blob_integrity_failures(designated.metadata_root))


def _designated_halt(designated: Designated) -> bool:
    """Arms 2-4: recovery halted, over a `DONE` journal row, where the unsabotaged cell
    converges.

    The designated cell is the same cell in both runs -- the cut at the effect's `DONE`
    commit with nothing pending surviving. Unsabotaged, the effect's mutation is already
    durable there (that is precisely what the suppressed flush does), so the cell is the
    published world and recovery resolves it; sabotaged, the mutation is still pending
    and is dropped, so a `DONE` journal row meets a world the effect never reached.

    Two guards keep this from passing vacuously on the unsabotaged half, where "did not
    halt" is the passing answer: the cell must have carried a durable record and reached
    `classify_recovery` at all. And the halt itself must be the recovery model's own (`plan_halted`,
    never a topology assembly halt) *and* carry a `DONE` journal row in its persisted
    diagnostic -- which is the designated failure's own sentence, not merely "something
    went wrong here". Measured, all three arms halt `EFFECT_TUPLE_UNATTRIBUTABLE` naming
    the effect and the paths the missing barrier left behind.
    """
    from atoms.core.recovery import JournalState

    result = designated.result
    assert result is not None, "arms 2-4 judge a recovered cell"
    assert result.projection is not None, (
        "the designated cell carries no durable record: it cannot show a DONE row"
    )
    assert result.counts["classified"] == 1, (
        f"the designated cell never reached recovery classification (counts={result.counts})"
    )
    if not result.counts["plan_halted"]:
        return False
    diagnostic = result.projection[3]
    return diagnostic is not None and any(
        row.state is JournalState.DONE for row in diagnostic.journals
    )


def _returned_outcome_reversed(designated: Designated) -> bool:
    """Arm 5: the returned-outcome permanence invariant.

    A transaction that returned `COMMITTED` to its caller must never resolve
    `ROLLED_BACK` on recovery. The recorded run's own returned outcome is read from the
    stream rather than assumed -- an arm bound to a scenario that did not commit would
    be asserting nothing, and fails loudly here instead.
    """
    from atoms.chain.model import ChainOutcome
    from atoms.core.recovery import TransactionState

    result = designated.result
    assert result is not None, "arm 5 judges a recovered cell"
    assert designated.stream.returned_outcome is ChainOutcome.COMMITTED, (
        "the returned-outcome permanence arm needs a recorded run that returned "
        f"COMMITTED, got {designated.stream.returned_outcome!r}"
    )
    assert result.projection is not None, "the designated cell carries no durable record"
    assert result.counts["classified"] == 1, (
        f"the designated cell never reached recovery classification (counts={result.counts})"
    )
    return result.projection[0] is TransactionState.ROLLED_BACK


SABOTAGE_ARMS: tuple[Sabotage, ...] = (
    Sabotage(
        name="blob-flush",
        scenario="minimal-create",
        marker="blob-integrity",
        cut_label="prepared",
        barrier=_blobs_directory_flush,
        swallows=1,
        recovers=False,
        check=_blob_integrity_failed,
    ),
    Sabotage(
        name="pre-done-flush",
        scenario="minimal-create",
        marker="done-meets-pre-state-halt",
        cut_label="e1-done",
        barrier=_publication_flush,
        swallows=1,
        check=_designated_halt,
    ),
    Sabotage(
        name="move-destination-flush",
        scenario="minimal-move",
        marker="done-meets-absent-destination-halt",
        cut_label="e1-done",
        barrier=_publication_flush,
        swallows=2,
        check=_designated_halt,
    ),
    Sabotage(
        name="live-parent-flush",
        scenario="minimal-mkdir",
        marker="done-meets-absent-directory-halt",
        cut_label="e1-done",
        barrier=_live_parent_flush,
        swallows=1,
        check=_designated_halt,
    ),
    # Contract:  named this arm's cut "after committed cleanup" and was re-sited
    # 2026-08-15 to the decision-adjacent cut: the sequencer withholds one commit's
    # backup advance, so the stale window is `[committed, settlement-binding)` and the
    # after-cleanup cut lies past it, on a real post-decision backup that does hold
    # COMMITTED. The invariant is indifferent to where inside the window it is read.
    Sabotage(
        name="committed-decision",
        scenario="minimal-create",
        marker="returned-outcome-permanence",
        cut_label="committed",
        stale_commit="committed",
        check=_returned_outcome_reversed,
    ),
)


def sabotage_arm(name: str, scenario: str) -> Sabotage:
    """The arm named `name`, which must be the one declared for `scenario` -- an arm run
    against another scenario would suppress nothing and check nothing."""
    for arm in SABOTAGE_ARMS:
        if arm.name != name:
            continue
        if arm.scenario != scenario:
            raise KeyError(
                f"sabotage arm {name!r} is declared for scenario {arm.scenario!r}, "
                f"not {scenario!r}"
            )
        return arm
    raise KeyError(f"no sabotage arm named {name!r}")


@dataclass(frozen=True)
class SweepReport:
    """One scenario's sweep. `cells`/`deduped`/`skips` come from `enumerate_cells`'
    accounting; the three failure tuples are empty on a healthy sweep and name the cell
    and the fault when they are not. `subprocess_cells`/`subprocess_disagreements` are
    Task 7's placement axis, and `designated_failures` names every the specification designated
    check that failed -- empty on an unsabotaged sweep, and, on a `sabotage=` run,
    exactly the sabotaged arm's marker.

    **A `sabotage=` run enumerates no cells at all** (`Sweeper._sabotaged`), so only
    `designated_failures` and `seconds` describe it. `cells` counts the designated cells
    that ran -- one per arm of the scenario, NOT a survivor product -- and every other
    field is a structural zero/empty meaning "not measured here", not a measured result.
    In particular `skips == {}` is the absence of skip accounting rather than a sweep
    that skipped nothing, so an assertion about skips, dedupes, disagreements, or the
    placement axis must be made on an unsabotaged sweep, where they are real."""

    cells: int
    deduped: int
    skips: dict[str, int]  # a copy: a frozen report must not alias the accounting's dict
    disagreements: tuple[str, ...]
    second_pass_violations: tuple[str, ...]
    side_assertion_failures: tuple[str, ...]
    named_tuple_cells_ran: int
    preserved_drift_cells: int
    subprocess_cells: int
    subprocess_disagreements: tuple[str, ...]
    designated_failures: tuple[str, ...]
    # How many of `subprocess_cells` halted. The placement arm's sharpest assertion is
    # that the persisted halt diagnostic compares byte-exactly across processes, and a
    # scenario whose cells never halt asserts that vacuously -- so the count is reported
    # and a directed test requires it to be nonzero where halts are expected.
    subprocess_halt_cells: int = 0
    classified_cells: int = 0
    halted_cells: int = 0
    plan_halted_cells: int = 0
    settled_cells: int = 0
    refused_cells: int = 0
    no_record_cells: int = 0
    # `SweepAccounting.probe_folded`, carried through so the whole accounting of a sweep
    # can be compared across a change to the model.
    probe_folded: int = 0
    seconds: float = 0.0


@dataclass(frozen=True)
class NamedCell:
    """One of the specification named tuples, already run. Construction asserts the cell was
    clean, so a directed test reads `result` without re-checking the sweep's invariants."""

    scenario: str
    tuple_name: str
    cell: Cell
    result: CellResult

    def __post_init__(self) -> None:
        assert self.result.disagreement is None, self.result.disagreement
        assert self.result.second_pass_violation is None, self.result.second_pass_violation
        assert not self.result.side_assertion_failures, self.result.side_assertion_failures


class Sweeper:
    """The `cut_matrix` fixture's object: sweep a scenario, or run one named tuple cell.

    Each recording gets its own **fresh project root**, unlike `coordinator_on`'s single
    shared one: a scenario's `seed_world` builds the same paths every time, so two
    recordings in one test (Task 7's four compound scenarios, Task 8's two directions)
    would collide in the shared root. The test allowlist is built once per fixture, off
    a throwaway root on the same volume -- it names the resolved mount tuple and the
    storage profile, never a path, so one is valid for every cell.
    """

    # Sabotaged runs already performed in THIS process, by `(scenario, arm name)`.
    # Class-level on purpose: the `cut_matrix` fixture builds one `Sweeper` per test, and
    # the duplicate requests come from different tests (`test_sabotage_{1,2,5}` and the
    # three-arm exactness test all ask for the same three `minimal-create` pairs). Only
    # `_sabotaged` reads or writes it -- an unsabotaged, `caught=`, `drift=`, or
    # `subprocess_subset=` sweep is never memoized, and a fresh process starts with it
    # empty and records for itself. A `SweepReport` holds no path, so a report recorded
    # on one test's volume is the same evidence on the next test's.
    _sabotaged_reports: ClassVar[dict[tuple[str, str], SweepReport]] = {}

    def __init__(self, ext4_volume: Path, storage, monkeypatch) -> None:
        self._volume = Path(ext4_volume)
        self._storage = storage
        self._monkeypatch = monkeypatch
        self._slots = itertools.count()
        self._allowlist = None

    def allowlist(self):
        if self._allowlist is None:
            from atoms.fs.lock import acquire_project_lock
            from tests.fs_support import build_test_allowlist

            root = self._volume / "allowlist-project"
            root.mkdir()
            with acquire_project_lock(
                select_backend(), str(self._volume / "allowlist-metadata")
            ) as lock:
                self._allowlist = build_test_allowlist(lock, str(root), self._storage)
        return self._allowlist

    def record(
        self, name: str, *, caught: bool = False, sabotage: Sabotage | None = None
    ) -> Stream:
        """Record one scenario, then **undo the recording's patches**.

        `record_scenario` installs two of them: `_enable_commands`' allowlist, and
        `attach_store_sequencer`'s wrapper on `Store.transaction`. Left standing, that
        wrapper appends a `Commit` event -- and takes a full `backup_db` of the
        *recording's* database -- for every store transaction any later recovery in the
        same test performs, and a second recording in one test (Task 7 sweeps four
        scenarios) would nest a second wrapper inside the first. A private
        `MonkeyPatch` undone here scopes both to the recording that needs them; the
        `Stream` it produced is plain data and outlives them.
        """
        import pytest

        from tests.exerciser import scenario

        index = next(self._slots)
        project_root = self._volume / f"record-{index}-project"
        project_root.mkdir()
        ingredients = (
            select_backend(),
            str(project_root),
            str(self._volume / f"record-{index}-metadata"),
            self._storage,
        )
        recording = pytest.MonkeyPatch()
        try:
            return record_scenario(
                scenario(name), ingredients, recording, caught=caught, sabotage=sabotage
            )
        finally:
            recording.undo()

    def _enter(self):
        """`run_cell`'s recovery hook: `enter_lease` under this sweep's test allowlist."""
        return partial(
            enter_lease,
            storage=self._storage,
            monkeypatch=self._monkeypatch,
            allowlist=self.allowlist(),
        )

    def _run(self, name: str, cell: Cell, stream: Stream, drift) -> CellResult:
        return run_cell(
            cell,
            stream,
            cell_roots(self._volume, f"{name}-{next(self._slots)}"),
            self._storage,
            enter=self._enter(),
            allowlist=self.allowlist(),
            drift=drift,
        )

    def __call__(
        self,
        scenario_name: str,
        *,
        caught: bool = False,
        drift: bool = False,
        subprocess_subset: bool = False,
        sabotage: str | None = None,
    ) -> SweepReport:
        """Sweep one scenario: every cell of `enumerate_cells`, then the specification named tuples.

        `subprocess_subset=True` adds the specification **placement axis** on top: a declared
        subset of the swept cells is reconstructed a second time and has its *first*
        recovery run in a fresh process (`run_cell_in_a_fresh_process`), and the two
        placements' canonical projections must agree.

        THE SUBSET RULE (declared, never sampled -- the specification). A cell joins the
        subprocess arm iff it is:

        1. one of the specification **named-tuple cells** -- the dual-name/anchor-only worlds,
           where one inode carries two live names and a fresh process must resolve the
           same one;
        2. an **the recovery model-halt cell** -- `classify_recovery` returned a `HaltPlan`, so the run
           persists a halt diagnostic, and the arm's sharpest assertion (the persisted
           token-free diagnostic compares byte-exactly across the placement boundary) has
           something to compare;
        3. the **first cell at or after each store-commit label** -- for every `Commit`
           event in the recorded stream, the first enumerated cell whose cut folds that
           commit into its durable base (`cut >= index + 1`). Store commits are where the
           durable record moves, so this walks the record through every state it reaches
           while spending one child per store transition rather than one per cell.
           Concretely this is almost always the **empty-survivor** cell at that cut:
           `enumerate_cells` walks cuts in order and emits each cut's combos in
           increasing size, so the first cell at or after a commit is the bare durable
           base with no pending unit surviving -- the clean "the store committed and
           nothing else landed" world, which is the right one to place a child on.

        Cells whose reconstructed world refuses the engine outright (`refused`) are
        excluded: their obligation is a deterministic *refusal*, which is asserted
        in-process, and the child would exit nonzero rather than serialize a projection.

        Everything identity-bearing stays in-process, where it is alpha-renamed:
        `realign_durable_identities` rewrites the durable approval evidence onto the
        reconstructed inodes and `_normalized_tree` rewrites hard-link-group keys. What
        crosses the process boundary is `serialize_projection`'s token-free document
        only.

        `sabotage="<arm>"` runs the specification falsification instead of the sweep -- see
        `_sabotaged`. Every *unsabotaged* sweep additionally runs the designated checks
        of whichever arms name its scenario, which is where `designated_failures == ()`
        comes from: the arms' other half, that an unsabotaged run passes them.
        """
        from tests.exerciser import scenario

        if sabotage is not None:
            return self._sabotaged(scenario_name, sabotage_arm(sabotage, scenario_name))

        entry = scenario(scenario_name)
        planted = None
        if drift:
            if entry.drift is None:
                raise KeyError(f"scenario {scenario_name!r} declares no drift")
            planted = entry.drift

        started = time.monotonic()
        stream = self.record(scenario_name, caught=caught)
        cells, accounting = enumerate_cells(stream)
        named = named_tuples(stream)

        disagreements: list[str] = []
        second_pass: list[str] = []
        side: list[str] = []
        totals = {
            "classified": 0,
            "halted": 0,
            "plan_halted": 0,
            "assembly_halted": 0,
            "refused": 0,
            "no_record": 0,
            "settled": 0,
            "drift": 0,
        }

        def absorb(label: str, cell: Cell, result: CellResult) -> None:
            where = f"{scenario_name} {label} cut={cell.cut}"
            if result.disagreement is not None:
                disagreements.append(f"{where}: {result.disagreement}")
            if result.second_pass_violation is not None:
                second_pass.append(f"{where}: {result.second_pass_violation}")
            side.extend(f"{where}: {item}" for item in result.side_assertion_failures)
            totals["classified"] += min(result.counts["classified"], 1)
            totals["halted"] += result.counts["halted"]
            totals["plan_halted"] += result.counts["plan_halted"]
            totals["assembly_halted"] += result.counts["assembly_halted"]
            totals["refused"] += result.counts["refused"]
            totals["no_record"] += result.counts["no_record"]
            totals["settled"] += result.counts["settled"]
            totals["drift"] += result.counts["drift_preserved"]

        # Retained only for the placement arm, which needs each cell's verdict *after*
        # the whole sweep to select the recovery model-halt ones. A `CellResult` carries the cell's
        # entire post-recovery world tree, and the compound sweeps run ~300 of them, so
        # an unconditional list would hold every tree of every cell alive to the end of
        # the sweep for nothing.
        ran: list[tuple[str, Cell, CellResult]] = []
        for index, cell in enumerate(cells):
            result = self._run(scenario_name, cell, stream, planted)
            absorb(f"cell {index}", cell, result)
            if subprocess_subset:
                ran.append((f"cell {index}", cell, result))
        named_labels = set()
        for tuple_name, named_cell in sorted(named.items()):
            cell = complete_named_cell(named_cell, stream)
            result = self._run(scenario_name, cell, stream, planted)
            absorb(tuple_name, cell, result)
            named_labels.add(tuple_name)
            if subprocess_subset:
                ran.append((tuple_name, cell, result))

        # Contract:  reconstruction-fidelity self-check, run inside every sweep
        # rather than only at the three
        # directed-test scenarios: reconstruct the end cut with every pending unit's
        # maximal survivor subset and compare it against the live final world. Same
        # recipe as `test_full_durable_reconstruction_equals_the_live_final_world`.
        end = len(stream.events)
        survivors = maximal_survivors(stream, end)
        fidelity_state = apply_survivors(durable_state(stream, end), stream, end, survivors)
        assert not isinstance(fidelity_state, Skip), (
            f"{scenario_name}: the maximal survivor subset was unrepresentable: "
            f"{fidelity_state}"
        )
        fidelity_project, fidelity_metadata = cell_roots(
            self._volume, f"{scenario_name}-fidelity-{next(self._slots)}"
        )
        create_roots(fidelity_project, fidelity_metadata)
        try:
            reconstruct(fidelity_state, fidelity_project, fidelity_metadata)
            fidelity_digest = world_digest(fidelity_project, fidelity_metadata)
        finally:
            discard_roots(fidelity_project, fidelity_metadata)
        if fidelity_digest != stream.final_world_digest:
            side.append(
                f"{scenario_name}: fidelity -- end-cut maximal-survivor reconstruction "
                f"digest {fidelity_digest!r} != live final world digest "
                f"{stream.final_world_digest!r}"
            )

        subprocess_disagreements: list[str] = []
        subprocess_cells = 0
        subprocess_halts = 0
        if subprocess_subset:
            for label, cell, result in self._placement_subset(stream, ran, named_labels):
                subprocess_cells += 1
                subprocess_halts += int(result.halted)
                child = run_cell_in_a_fresh_process(
                    cell,
                    self._volume,
                    slot=f"{scenario_name}-child-{next(self._slots)}",
                    drift=planted,
                )
                subprocess_disagreements.extend(
                    f"{scenario_name} {label} cut={cell.cut}: {complaint}"
                    for complaint in _placement_complaints(result, child)
                )
            # Structural, not test-side: the subset rule is *declared*, so a rule that
            # selected nothing -- a stream with no store commit, a scenario whose cells
            # were all refused -- is a broken arm, and it must fail here rather than
            # leave every caller to remember an emptiness check.
            assert subprocess_cells > 0, (
                f"{scenario_name}: the declared placement subset selected no cell "
                f"(commits={len(stream.commits())} cells={len(cells)} "
                f"named={len(named)})"
            )

        designated = self.designated_failures(scenario_name, stream)

        # Every cell lands in exactly one outcome bucket, and the buckets must add back
        # up to the cells run. This is the assertion that keeps the sweep honest about
        # what it actually exercised: a regression that stopped classifying (as the
        # pre-realignment assembly halt did, silently, for *every* record-bearing cell)
        # moves cells between buckets rather than failing anything, so only a partition
        # check notices. `classified` counts cells that reached `classify_recovery`,
        # the recovery model-halts included; `assembly_halted` are halts raised before classification.
        partition = (
            totals["classified"]
            + totals["assembly_halted"]
            + totals["refused"]
            + totals["no_record"]
            + totals["settled"]
        )
        run = len(cells) + len(named)
        if partition != run:
            side.append(
                f"{scenario_name}: outcome buckets do not partition the sweep -- "
                f"classified={totals['classified']} "
                f"assembly_halted={totals['assembly_halted']} "
                f"refused={totals['refused']} no_record={totals['no_record']} "
                f"settled={totals['settled']} sum={partition} cells={run}"
            )

        report = SweepReport(
            cells=accounting.cells + len(named),
            deduped=accounting.deduped,
            skips=dict(accounting.skips),
            disagreements=tuple(disagreements),
            second_pass_violations=tuple(second_pass),
            side_assertion_failures=tuple(side),
            named_tuple_cells_ran=len(named),
            preserved_drift_cells=totals["drift"],
            subprocess_cells=subprocess_cells,
            subprocess_disagreements=tuple(subprocess_disagreements),
            subprocess_halt_cells=subprocess_halts,
            designated_failures=designated,
            classified_cells=totals["classified"],
            halted_cells=totals["halted"],
            plan_halted_cells=totals["plan_halted"],
            settled_cells=totals["settled"],
            refused_cells=totals["refused"],
            no_record_cells=totals["no_record"],
            probe_folded=accounting.probe_folded,
            seconds=time.monotonic() - started,
        )
        print(
            f"\n[cut-matrix] {scenario_name}: cells={report.cells} "
            f"(classified={report.classified_cells} halted={report.halted_cells} "
            f"a3-halted={report.plan_halted_cells} "
            f"refused={report.refused_cells} no-record={report.no_record_cells} "
            f"settled={report.settled_cells} "
            f"named={report.named_tuple_cells_ran} drift-preserved="
            f"{report.preserved_drift_cells}) deduped={report.deduped} "
            f"subprocess={report.subprocess_cells} "
            f"(halted={report.subprocess_halt_cells}) "
            f"designated={report.designated_failures} "
            f"skips={report.skips} in {report.seconds:.1f}s"
        )
        return report

    def _sabotaged(self, scenario_name: str, arm: Sabotage) -> SweepReport:
        """One the specification falsification arm: record `scenario_name` with `arm` installed,
        then run **every** designated check that names this scenario.

        Not a sweep. Contract:  requires an arm to "name one required cell, and state the
        expected designated failure -- never 'any cell happens to differ'", so a
        sabotaged run's verdict comes from the designated checks alone; re-enumerating
        the whole survivor product over a stream that is missing a barrier would spend a
        sweep's worth of cells to assert nothing the arm is about. Every check of the
        scenario runs, not just the sabotaged arm's own, so a run can assert that
        exactly one of them fired (`minimal-create` carries three).

        **Memoized per process** by `(scenario, arm)` in `_sabotaged_reports`: the
        second request for a pair this process has already run returns the first run's
        immutable report instead of recording and checking again. The arm is part of
        the key, so one arm's report never answers another's request.
        """
        key = (scenario_name, arm.name)
        memoized = self._sabotaged_reports.get(key)
        if memoized is not None:
            print(
                f"\n[cut-matrix] {scenario_name} sabotage={arm.name}: memoized from an "
                f"earlier run in this process, failures={memoized.designated_failures}"
            )
            return memoized
        started = time.monotonic()
        stream = self.record(scenario_name, sabotage=arm)
        designated = self.designated_failures(scenario_name, stream)
        arms = [item for item in SABOTAGE_ARMS if item.scenario == scenario_name]
        # `cells` is the designated cells that ran; every other field is a structural
        # zero meaning "not measured on a sabotaged run" (`SweepReport`'s docstring).
        report = SweepReport(
            cells=len(arms),
            deduped=0,
            skips={},
            disagreements=(),
            second_pass_violations=(),
            side_assertion_failures=(),
            named_tuple_cells_ran=0,
            preserved_drift_cells=0,
            subprocess_cells=0,
            subprocess_disagreements=(),
            designated_failures=designated,
            seconds=time.monotonic() - started,
        )
        print(
            f"\n[cut-matrix] {scenario_name} sabotage={arm.name}: "
            f"swallowed={stream.suppressed} stale-commits={stream.stale_commits} "
            f"designated-cells={report.cells} failures={designated} "
            f"in {report.seconds:.1f}s"
        )
        self._sabotaged_reports[key] = report
        return report

    def designated_failures(self, scenario_name: str, stream: Stream) -> tuple[str, ...]:
        """Run every the specification designated check declared for `scenario_name` against
        `stream`, returning the markers of those that failed.

        Each check gets its arm's designated cell, reconstructed into its own fresh
        roots -- and recovered through `run_cell` first where the arm's failure is a
        recovery outcome. The roots are always discarded, and the `try` opens *before*
        the reconstruction so a raise out of `run_cell`, `reconstruct`, or the check
        itself leaves nothing behind on the volume every other cell shares.
        """
        failures: list[str] = []
        for arm in SABOTAGE_ARMS:
            if arm.scenario != scenario_name:
                continue
            cell = designated_cell(stream, arm)
            project_root, metadata_root = cell_roots(
                self._volume, f"{scenario_name}-designated-{next(self._slots)}"
            )
            try:
                result = None
                if arm.recovers:
                    result = run_cell(
                        cell,
                        stream,
                        (project_root, metadata_root),
                        self._storage,
                        enter=self._enter(),
                        allowlist=self.allowlist(),
                        retain=True,
                    )
                else:
                    create_roots(project_root, metadata_root)
                    reconstruct(cell.state, project_root, metadata_root)
                if arm.check(
                    Designated(stream, cell, project_root, metadata_root, result)
                ):
                    failures.append(arm.marker)
            finally:
                # Only the roots that exist: a raise from the first `mkdir` would
                # otherwise have `discard_roots` raise `FileNotFoundError` over the
                # real failure, and teaching the shared helper to tolerate a missing
                # root would hide a cell whose roots really did vanish.
                discard_roots(
                    *(root for root in (project_root, metadata_root) if root.exists())
                )
        return tuple(failures)

    def _placement_subset(
        self,
        stream: Stream,
        ran: list[tuple[str, Cell, CellResult]],
        named_labels: set[str],
    ) -> list[tuple[str, Cell, CellResult]]:
        """The declared subprocess subset -- `__call__`'s docstring states the rule.

        Insertion-ordered and deduplicated by label: several store commits routinely
        select the same first-cell-after, and a named-tuple cell can also be an the recovery model-halt
        cell, but a cell is worth exactly one child.
        """
        selected: dict[str, tuple[str, Cell, CellResult]] = {}
        enumerated = [item for item in ran if item[0] not in named_labels]
        for index, event in enumerate(stream.events):
            if type(event) is not Commit:
                continue
            for item in enumerated:
                if item[1].cut >= index + 1 and not item[2].counts["refused"]:
                    selected.setdefault(item[0], item)
                    break
        for item in ran:
            label, _cell, result = item
            if result.counts["refused"]:
                continue
            if label in named_labels or result.counts["plan_halted"]:
                selected.setdefault(label, item)
        return list(selected.values())

    def named_cell(self, scenario_name: str, tuple_name: str, *, caught: bool = False):
        stream = self.record(scenario_name, caught=caught)
        cell = complete_named_cell(named_tuples(stream)[tuple_name], stream)
        return NamedCell(
            scenario=scenario_name,
            tuple_name=tuple_name,
            cell=cell,
            result=self._run(scenario_name, cell, stream, None),
        )
