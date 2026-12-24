"""Judging one cell: recover its rebuilt world and compare it with the recovery model."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from atoms.chain.errors import ChainStateInvalid
from atoms.coordinator import recover
from atoms.core.errors import TransactionHalted
from atoms.core.recovery import HaltPlan, RollbackResult, TransactionState, apply_recovery_plan
from atoms.core.scratch import is_engine_reserved_leaf, is_scratch_leaf
from atoms.fs.bootstrap import PROBE_DIRECTORY
from atoms.persistence_cut.cells import Cell
from atoms.persistence_cut.projection import inspect
from atoms.persistence_cut.rebuild import realign_durable_identities, reconstruct
from atoms.persistence_cut.state import WorldTree
from atoms.persistence_cut.stream import DB_FAMILY
from atoms.store.blobs import BLOBS_DIRECTORY
from atoms.store.errors import MetadataStoreInvalid
from atoms.store.records import StoredRecord
from atoms.store.workspace import STAGING_PARENT, WORK_PARENT

LOCK_LEAF = "lock"  # `acquire_project_lock`'s metadata_root child (`fs/lock.py:217`)


def _walk_lstat(base: Path):
    """Yield every (path, lstat) under `base`, recursively, never following symlinks.

    A directory whose *durable* mode denies the owner read or search permission is
    yielded, never descended into, and never chmod'd: the specification survivor product
    branches an entry unit independently of its paired `meta mode` unit, so a
    reconstructed world legitimately contains a mode-`0` directory (a directed
    zero-mode test pins exactly that shape). Its contents are unobservable -- to the
    engine as much as to this walk -- so "an unreadable directory at this mode" is the
    whole canonical fact about it, and the mode is already part of every digest entry.
    Restoring permission to look inside would mutate the very world the second pass is
    about to compare.
    """
    try:
        children = sorted(base.iterdir())
    except PermissionError:
        return
    for child in children:
        try:
            info = child.lstat()
        except PermissionError:
            continue
        yield child, info
        if stat.S_ISDIR(info.st_mode):
            yield from _walk_lstat(child)


_UNREADABLE = "unreadable"


def _content_hash(path: Path) -> str:
    """The file's content digest, or the `_UNREADABLE` marker for a mode that denies it.

    Same ruling as `_walk_lstat`: a survivor subset may drop a file's `meta mode` unit
    while keeping its entry, and the specification reconstructs that faithfully as a mode-`0`
    file. Its bytes are unobservable -- to the engine as much as to this digest -- and
    the mode itself is already a digested field, so the marker records exactly what is
    knowable instead of raising.
    """
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except PermissionError:
        return _UNREADABLE


def world_digest(project_root: str | Path, metadata_root: str | Path) -> str:
    """Canonical digest of both real trees (the specification fidelity self-check): path,
    kind, mode, content hash, symlink target, and hard-link-group structure.

    `.#~chain` is **included** -- unlike `snapshot_seed`'s bootstrap scope, chain
    reconciliation is under test here. The DB family directly under the metadata root is
    **excluded**: the store's durable state is compared by backup identity, never by file
    bytes, and no `-wal`/`-shm`/`-journal` file is ever replayed. A file of one of those
    names anywhere else is an ordinary file and is digested.
    """
    entries: list[tuple[str, str, int | None, str | None, str | None, tuple[int, int] | None]] = []
    groups: dict[tuple[int, int], list[str]] = {}
    for label, root in (("project", Path(project_root)), ("metadata", Path(metadata_root))):
        for path, info in _walk_lstat(root):
            if label == "metadata" and path.parent == root and path.name in DB_FAMILY:
                continue
            rel = f"{label}/{path.relative_to(root).as_posix()}"
            if stat.S_ISLNK(info.st_mode):
                entries.append((rel, "symlink", None, None, os.readlink(path), None))
            elif stat.S_ISDIR(info.st_mode):
                entries.append((rel, "dir", stat.S_IMODE(info.st_mode), None, None, None))
            else:
                content_hash = _content_hash(path)
                inode_key = (info.st_dev, info.st_ino)
                entries.append(
                    (rel, "file", stat.S_IMODE(info.st_mode), content_hash, None, inode_key)
                )
                groups.setdefault(inode_key, []).append(rel)

    digest = hashlib.sha256()
    for rel, kind, mode, content_hash, target, inode_key in sorted(entries, key=lambda e: e[0]):
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(kind.encode())
        digest.update(b"\0")
        digest.update(str(mode).encode() if mode is not None else b"-")
        digest.update(b"\0")
        digest.update((content_hash or "").encode())
        digest.update(b"\0")
        digest.update((target or "").encode())
        digest.update(b"\0")
        if kind == "file":
            assert inode_key is not None
            for member in sorted(groups[inode_key]):
                digest.update(member.encode())
                digest.update(b"\0")
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class CellResult:
    """One cell's verdict.

    `agrees` is the recovery model comparison's answer, and is `True` when the comparison did not
    apply (no durable record, or a refusal that never reached the classifier) -- read
    `counts["classified"]` to tell "agreed" from "not compared". `halted` is true when
    recovery at the lease entry raised `TransactionHalted`, whatever the hook made of it, which is *not* a disagreement: the specification "cells where the recovery model halts assert the halt agrees and is preserved".

    `projection`/`model_projection` are the durable and reduced projections (the specification
    widened shape: state, commit decision, rollback result, halt diagnostic, journals,
    active). `world` is the post-recovery tree in `WorldState.tree`'s shape, consumed by
    directed repair assertions. `counts` carries the per-cell taxonomy.

    The three failure fields exist because the sweep *reports* rather than stopping at
    the first bad cell: a single failing cell says almost nothing about whether the
    disagreement is systematic, and the parametrized sweep test asserts the aggregated
    tuples are empty, which is the same assertion with a far better failure message.

    `observation` is what the hook returned on its first call. `unobserved` is set where
    it returned nothing because it ended in a halt or an access refusal: the kind (`halt`
    or `refusal`) and the reason, and `observation` then says nothing. `residue` lists,
    as `(path, what differs)`, every path of the act that a state with the act undecided
    left unlike the seed; it is only ever filled for a cell judged for an act. `record` is
    the record `projection` projects, as it was read after the first call; `None` where
    there was none, or the store was not read.
    """

    agrees: bool
    halted: bool
    projection: tuple | None
    model_projection: tuple | None
    world: WorldTree
    counts: dict[str, int]
    disagreement: str | None = None
    second_pass_violation: str | None = None
    side_assertion_failures: tuple[str, ...] = ()
    observation: object = None
    unobserved: tuple[str, str] | None = None
    residue: tuple[tuple[str, str], ...] = ()
    record: StoredRecord | None = None


def world_tree(project_root: str | Path, metadata_root: str | Path) -> WorldTree:
    """The live world in `WorldState.tree`'s shape (the specification/the specification), for comparison
    against a modelled tree and for directed assertions.

    Two deliberate differences from `_materialize_tree`'s modelled trees, both so a live
    tree and a modelled one can be compared after `_normalized_tree`:

    - a hard-link group is keyed by its lexicographically first member path rather than
      by a model token, because inode numbers are exactly what reconstruction does not
      preserve while the *relation* is;
    - a file whose durable mode denies reading carries `None` for its content, matching
      `world_digest`'s `_UNREADABLE` marker rather than raising.
    """
    tree: WorldTree = {}
    groups: dict[tuple[int, int], list[str]] = {}
    for label, root in (("project", Path(project_root)), ("metadata", Path(metadata_root))):
        for path, info in _walk_lstat(root):
            if label == "metadata" and path.parent == root and path.name in DB_FAMILY:
                continue
            rel = f"{label}/{path.relative_to(root).as_posix()}"
            if stat.S_ISLNK(info.st_mode):
                tree[rel] = ("symlink", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                tree[rel] = ("dir", stat.S_IMODE(info.st_mode))
            else:
                try:
                    content: bytes | None = path.read_bytes()
                except PermissionError:
                    content = None
                tree[rel] = ("file", content, stat.S_IMODE(info.st_mode))
                groups.setdefault((info.st_dev, info.st_ino), []).append(rel)

    for members in groups.values():
        if len(members) < 2:
            continue
        key = ("link-group", min(members))
        for rel in members:
            kind, content, mode = tree[rel]
            tree[rel] = (kind, content, mode, key)
    return tree


def _normalized_tree(tree: WorldTree) -> WorldTree:
    """Rewrite every hard-link-group key to the group's first member path.

    `_materialize_tree` keys a group by its model token and `world_tree` by a real
    inode pair's first member; neither number survives comparison across a
    reconstruction, and the relation both encode -- "these paths are one inode" -- does.
    """
    members: dict[tuple, list[str]] = {}
    for rel, value in tree.items():
        if value[0] == "file" and len(value) == 4:
            members.setdefault(value[3], []).append(rel)
    renamed = {key: ("link-group", min(paths)) for key, paths in members.items()}
    return {
        rel: (value if value[0] != "file" or len(value) != 4 else (*value[:3], renamed[value[3]]))
        for rel, value in tree.items()
    }


def inaccessible_paths(tree: WorldTree) -> tuple[str, ...]:
    """Every path in `tree` whose durable mode denies the owner the access the engine
    needs: read+search on a directory, read on a file (the specification independent
    `meta mode` axis is what puts them there)."""
    def denied(value: tuple) -> bool:
        if value[0] == "dir":
            return value[1] & 0o500 != 0o500
        return value[0] == "file" and not value[2] & 0o400

    return tuple(rel for rel, value in sorted(tree.items()) if denied(value))


def model_projection(snapshot, plan) -> tuple:
    """the recovery model's fixed point in the durable projection's shape."""
    reduced = apply_recovery_plan(snapshot, plan)
    return (
        reduced.transaction_state,
        reduced.commit_decision,
        reduced.rollback_result,
        reduced.halt_diagnostic,
        reduced.journals,
        reduced.active,
    )


class Refused(Exception):
    """A lease entry the reconstructed world's own durable modes made impossible.

    A reconstructed world can hold an object whose durable mode denies the engine the
    access it needs -- a mode-`0` workspace, chain-staging file, or effect-scratch file.
    The engine meets those with an access refusal (`PermissionError`, or a typed
    `ChainStateInvalid`/`MetadataStoreInvalid` naming the unreadable leaf) rather than a
    recovery plan, and never reaches `classify_recovery`.

    **Post-ruling scope (2026-08-15).** This used to be ~48% of every sweep, because a
    creation's mode was an independently tearing unit and half the product dropped it.
    Contract:  creation-mode ruling deleted that class outright, and the bucket now
    measures **0 on every minimal scenario**. What can still reach it is a mode *change*
    to a denying mode (`set_mode`/`repair_entry_mode` are the only remaining sources) --
    which no current scenario performs. The machinery is kept rather than deleted
    because it is the guard that turns such a world into an explicit, explained outcome
    instead of a raw traceback out of a sweep; if `refused_cells` starts counting again,
    a mode-changing scenario (or a regression) is what put it there.
    Such a cell still carries a real obligation -- the refusal must be deterministic and
    must not mutate the world further -- which is what `run_cell` asserts for it. A
    refusal that NO inaccessible object in the reconstructed world explains is a
    side-assertion failure, not an accepted outcome: `run_cell` checks the explanation
    rather than trusting the exception type.

    `run_cell` reads a refusal off whatever the hook raised (`hook_outcome`); this type is
    what a caller that enters a lease itself raises for one.
    """


OBSERVED = "observed"
HALT = "halt"
REFUSAL = "refusal"
FAILED = "failed"


@dataclass(frozen=True)
class Outcome:
    """How one call of the hook ended. `kind` is `observed` with the `value` it returned,
    or `halt`, `refusal` or `failed` with the `reason` read off what it raised."""

    kind: str
    value: object = None
    reason: str | None = None


def hook_outcome(raised: BaseException) -> Outcome:
    """What an exception out of the hook says, by its explicit cause chain.

    The exception itself and then each `__cause__` are looked at in turn. The first that
    is an engine halt (`TransactionHalted`) makes the call a halt; the first that is an
    access refusal (`PermissionError`, an `OSError` with `EACCES` or `EPERM`,
    `ChainStateInvalid`, `MetadataStoreInvalid`) makes it a refusal. The reason is that
    exception's own text, so a consumer's wrapper around it does not change it. Anything
    else is `failed`, with the outermost exception's text. An exception that was merely
    being handled when another was raised (`__context__`) is not followed.
    """
    seen: set[int] = set()
    link: BaseException | None = raised
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        text = f"{type(link).__name__}: {link}"
        if isinstance(link, TransactionHalted):
            return Outcome(HALT, reason=text)
        if isinstance(link, (PermissionError, ChainStateInvalid, MetadataStoreInvalid)) or (
            isinstance(link, OSError) and link.errno in {errno.EACCES, errno.EPERM}
        ):
            return Outcome(REFUSAL, reason=text)
        link = link.__cause__
    return Outcome(FAILED, reason=f"{type(raised).__name__}: {raised}")


def _call(observe: Callable[[], object]) -> Outcome:
    try:
        return Outcome(OBSERVED, value=observe())
    except Exception as raised:  # noqa: BLE001 - what the hook raised is the outcome being judged
        return hook_outcome(raised)


class RecoverySpy:
    """Every classification that lease-entry recovery makes, and every halt it raises,
    while this is installed.

    Installed on `atoms.coordinator.recover.classify_recovery`, the name `recover.resolve`
    calls once per resolution, and on `recover.TransactionHalted`, the name it raises every
    halt by, before classification or after it: the commit and execute routes hold their
    own bindings for the originating command, and patching those would capture nothing of a
    recovery at entry. `patcher` is anything with `setattr` and `undo`; undoing it removes
    the spy.
    """

    def __init__(self, patcher) -> None:
        self._captured: list[tuple] = []
        self._halts: list[TransactionHalted] = []
        classify = recover.classify_recovery

        def capture(snapshot):
            plan = classify(snapshot)
            self._captured.append((snapshot, plan))
            return plan

        def halted(diagnostic):
            halt = TransactionHalted(diagnostic)
            self._halts.append(halt)
            return halt

        patcher.setattr(recover, "classify_recovery", capture)
        patcher.setattr(recover, "TransactionHalted", halted)

    def drain(self) -> list[tuple]:
        """The `(snapshot, plan)` of each classification since the last drain."""
        captured, self._captured = self._captured, []
        return captured

    def drain_halts(self) -> list[TransactionHalted]:
        """Each halt recovery raised since the last drain."""
        halts, self._halts = self._halts, []
        return halts


def _call_under(spy: RecoverySpy, observe: Callable[[], object]) -> tuple[Outcome, str | None]:
    """How one call of the hook ended, and what it hid if recovery halted under it.

    A halt ends the entry: nothing of the root may be read past it. So a hook that
    returned a value, or raised an access refusal, over a halt recovery raised has
    observed nothing. The outcome is then the halt itself, as an honest hook would have
    ended, and the second value says what the hook gave instead.
    """
    spy.drain_halts()
    outcome = _call(observe)
    halts = spy.drain_halts()
    if not halts or outcome.kind in (HALT, FAILED):
        return outcome, None
    gave = f"returned {outcome.value!r}" if outcome.kind == OBSERVED else f"raised the refusal {outcome.reason}"
    return hook_outcome(halts[0]), f"recovery halted and the hook {gave}: {halts[0]}"


@dataclass(frozen=True)
class Act:
    """What the judge is told of the act a recording holds.

    `txid` is the transaction whose record is projected. `paths` are the paths its
    effects name, as `project/...` keys of a world tree, and `seed` the seed world's
    tree: together they are what the residue rule compares. `earlier_records` is the
    projection of every record the seed already held, by txid, or `None` to leave them
    uncompared.
    """

    txid: str
    paths: tuple[str, ...]
    seed: WorldTree
    earlier_records: Mapping[str, tuple] | None = None


def _engine_owned(rel: str) -> bool:
    """True for a path the engine owns and may reclaim at any lease entry: capability
    probing's scratch, the workspace slots, the blob store (`_reclaim_orphans` removes
    every unindexed blob at every entry), and any reserved scratch leaf. What is left is
    the *external* world -- the state the specification requires recovery to preserve."""
    # The metadata root's own furniture: the layout directories every lease entry
    # (re)creates and verifies (`ensure_metadata_layout`), and the lock file
    # `acquire_project_lock` opens or creates (`fs/lock.py:217`). A lease entered over a
    # world that predates them creates them -- correctly -- so they are engine-owned in
    # both directions of the external-state comparison, never "spurious external state".
    # Matched by directory root or trailing-slash prefix (never a bare string prefix),
    # so a sibling like `metadata/probeX` is not wrongly allowlisted alongside `probe`.
    owned = (PROBE_DIRECTORY, STAGING_PARENT, WORK_PARENT, BLOBS_DIRECTORY)
    roots = tuple(f"metadata/{name}" for name in owned)
    if rel in roots or rel.startswith(tuple(f"{root}/" for root in roots)):
        return True
    if rel == f"metadata/{LOCK_LEAF}":
        return True
    return any(is_engine_reserved_leaf(part) for part in rel.split("/")[1:])


def scratch_survivors(tree: WorldTree) -> tuple[str, ...]:
    """Every surviving generated scratch leaf `.#~<txid>.<effect>.<role>` (the closed
    grammar of `atoms.core.scratch.is_scratch_leaf`) -- what a terminal state must have
    reclaimed."""
    return tuple(
        rel
        for rel in sorted(tree)
        if any(is_scratch_leaf(part) for part in rel.split("/")[1:])
    )


def occupied_slots(tree: WorldTree) -> tuple[str, ...]:
    """Every surviving entry *inside* a workspace slot (`metadata/staging/<txid>/...`,
    `metadata/work/<txid>/...`).

    The slot directories themselves legitimately outlive a terminal recovery: the only
    reclamation rule is `_reclaim_orphans`' "no `transaction_record` row names this
    txid" (`coordinator/lease.py:24`, the boundary contract), and a settled transaction keeps its
    row forever. What the specification requires is that the slots are *empty* -- every staged
    blob promoted or dropped, every work-slot scratch published or removed.
    """
    slots = (f"metadata/{STAGING_PARENT}/", f"metadata/{WORK_PARENT}/")
    return tuple(
        rel for rel in sorted(tree) if rel.startswith(slots) and rel.count("/") > 2
    )


def external_differences(before: WorldTree, after: WorldTree) -> tuple[str, ...]:
    """Every way `after`'s external (non-engine-owned) state differs from `before`'s --
    in **both** directions.

    Used for the no-record cells, whose whole obligation is that recovery reclaims
    engine scratch and touches nothing else. One direction is not enough: a recovery
    that faithfully preserved every prior path while *creating* a spurious one (an
    un-reclaimed staged file promoted into the project, a restored tombstone) would pass
    a survivors-only check while having invented external state out of a world with no
    durable record to authorize it.
    """
    left, right = _normalized_tree(before), _normalized_tree(after)
    lost = [
        f"lost {rel}"
        for rel, value in sorted(left.items())
        if not _engine_owned(rel) and right.get(rel) != value
    ]
    created = [
        f"created {rel}"
        for rel in sorted(right)
        if not _engine_owned(rel) and rel not in left
    ]
    return tuple(lost + created)


def _residue(act: Act, world: WorldTree, record) -> tuple[tuple[str, str], ...]:
    """Every path of the act that an undecided state left unlike the seed.

    Compared: each path the act's effects name and, where one is a directory in either
    world, everything beneath it, so a member left in a directory the act created is
    found with the directory. Nothing is excused: the protocol's ordinary undo restores
    each effect's preimage and removes its scratch, and what it preserves as another
    writer's is settled `external_drift_preserved` and is residue at the preserved path.
    """
    seed, after = _normalized_tree(act.seed), _normalized_tree(world)
    preserved = record is not None and record.rollback_result is RollbackResult.EXTERNAL_DRIFT_PRESERVED
    found: list[tuple[str, str]] = []
    for rel in sorted({*seed, *after}):
        if not any(rel == path or rel.startswith(f"{path}/") for path in act.paths):
            continue
        if seed.get(rel) == after.get(rel):
            continue
        if rel not in seed:
            what = "is left where the seed had nothing"
        elif rel not in after:
            what = "is gone where the seed had an entry"
        else:
            what = "differs from the seed's entry"
        found.append((rel, f"{what}, preserved as external drift" if preserved else what))
    if preserved and not found:
        found.append(("", "the act settled external_drift_preserved with every effect path as the seed had it"))
    return tuple(found)


def run_cell(
    cell: Cell,
    roots: tuple[Path, Path],
    storage,
    *,
    observe: Callable[[], object],
    spy: RecoverySpy,
    allowlist,
    act: Act | None = None,
    after_rebuild: Callable[[Path, Path], object] | None = None,
) -> CellResult:
    """Reconstruct one cell, recover it through the hook, and judge it against the
    recovery model.

    `roots` are two existing, empty directories, which stay the caller's: it made them
    and it removes them, or rebuilds in them again. `observe` is the hook, already bound
    to them: one whole fresh entry and read, recovery running at entry. `spy` is
    installed by the caller and captures each classification the hook's recovery makes.

    The steps, in order:

    1. reconstruct the cell's world into `roots`, then realign the durable
       approval-evidence identities onto it (`realign_durable_identities` -- without
       which every record-bearing cell halts on an artifact of reconstruction);
    2. call `after_rebuild(project_root, metadata_root)`, if given: an external drift a
       scenario plants, or a state a test forces;
    3. call the hook. It returns an observation, or raises, and what it raised is read by
       its cause chain (`hook_outcome`): an engine halt, an access refusal, or a failure
       of the cell;
    4. read the canonical durable projection, widened with `halt_diagnostic`: of the
       act's own transaction when `act` is given, of the store's last row otherwise;
    5. compute the recovery model's own fixed point over the captured `(snapshot, plan)` and compare;
    6. call the hook a **second** time and require the outcome, the canonical projection
       and the world digest to be unchanged -- canonical projection equality, never
       SQLite byte equality (the specification: "not identical physical SQLite bytes");
    7. run the side assertions the recovery model does not model: the chain parses with its
       registration/settlement pairing intact, no generated scratch leaf survives a
       terminal state, the workspace slots are empty, and no unindexed blob remains.

    A cell with **no durable record** (a cut before the `prepared` commit) skips the recovery model
    comparison -- there is nothing to classify -- and instead asserts that recovery
    classified nothing, every external path survives untouched, and the engine's own
    scratch is reclaimed.

    A cell whose hook **halted** is not observed. A halt that arrived through the
    classifier must agree with the recovery model's fixed point; one raised before
    classification must have been frozen durably in the record. The halt is read from
    recovery, not only from the hook: a hook that returns a value or raises a refusal over
    one is judged as halted, and hiding it is a side-assertion failure.

    A cell whose reconstructed world denies the engine access to one of its own leaves
    (a **refusal**) asserts determinism only: the second pass must refuse identically and
    leave the world byte-identical, and an unexplained refusal is a side-assertion
    failure.

    A hook that raised anything else **fails** the cell: it is reported as a
    side-assertion failure and nothing more is read from a world left in an unknown state.

    With `act`, three rules more. Every record the seed held (`act.earlier_records`) must
    project as it did in the seed, in every state whose store could be read, halted ones
    included. And where the act is undecided after recovery -- no record of it, or rolled
    back -- every path its effects name must be as the seed had it; each difference is
    listed in `residue`. A halted state holds the act's record and is neither, so it takes
    no residue check.

    `named_tuples`' cells arrive here too, from the other survivor vocabulary
    (`apply_survivors` on a bare chosen key, rather than the enumeration's folded set).
    Nothing below reads `cell.survivors` -- a `Cell` is a `Cell` -- so both run
    identically; `complete_named_cell` is what makes the bare one physically runnable.
    """
    project_root, metadata_root = roots
    reconstruct(cell.state, project_root, metadata_root)
    counts = {
        "realigned_identities": realign_durable_identities(project_root, metadata_root),
        "classified": 0,
        "halted": 0,
        "plan_halted": 0,
        "assembly_halted": 0,
        "refused": 0,
        "failed": 0,
        "no_record": 0,
        "settled": 0,
        "drifted": 0,
        "drift_preserved": 0,
    }

    reconstructed = world_tree(project_root, metadata_root)
    if after_rebuild is not None:
        after_rebuild(project_root, metadata_root)
    before = world_tree(project_root, metadata_root)
    drift_footprint = tuple(
        rel for rel, value in before.items() if reconstructed.get(rel) != value
    )
    counts["drifted"] = int(bool(drift_footprint))
    inaccessible = inaccessible_paths(before)

    failures: list[str] = []
    spy.drain()
    first, hidden = _call_under(spy, observe)
    captured = spy.drain()
    if first.kind == FAILED:
        counts["failed"] = 1
        return CellResult(
            agrees=True,
            halted=False,
            projection=None,
            model_projection=None,
            world=world_tree(project_root, metadata_root),
            counts=counts,
            side_assertion_failures=(
                f"the hook raised {first.reason}, which is neither a halt nor an access refusal",
            ),
        )
    if hidden is not None:
        failures.append(hidden)
    refusal = first.reason if first.kind == REFUSAL else None
    halted = first.kind == HALT
    if refusal is not None:
        counts["refused"] = 1
        if not inaccessible:
            failures.append(f"unexplained refusal with every mode accessible: {refusal}")
    counts["halted"] = int(halted)
    # Two different halts reach the same exception. the recovery model's own `HaltPlan` arrives through
    # the classifier (captured, and compared below); an *assembly* halt
    # (`_halt_for_findings`, `coordinator/recover.py:499`) is raised from the topology
    # diff BEFORE any classification, so it carries no plan to compare -- what it owes
    # is that the halt was frozen durably before it was raised.
    counts["plan_halted"] = int(halted and bool(captured))
    counts["assembly_halted"] = int(halted and not captured)
    counts["classified"] = len(captured)

    world = world_tree(project_root, metadata_root)
    digest = world_digest(project_root, metadata_root)

    if refusal is not None:
        second, _hidden = _call_under(spy, observe)
        violation = (
            None
            if second.kind == REFUSAL
            and second.reason == refusal
            and world_digest(project_root, metadata_root) == digest
            else f"first pass refused {refusal!r}; second pass gave "
            f"{second.reason if second.kind != OBSERVED else second.kind!r}"
        )
        return CellResult(
            agrees=True,
            halted=False,
            projection=None,
            model_projection=None,
            world=world,
            counts=counts,
            second_pass_violation=violation,
            side_assertion_failures=tuple(failures),
            unobserved=(REFUSAL, refusal),
        )

    # `recover.resolve` classifies exactly once per resolution (`recover.py:712`), so a
    # second capture would mean a lease resolved twice inside one entry -- the spy is
    # the only place that could ever notice.
    if len(captured) > 1:
        failures.append(f"classify_recovery ran {len(captured)} times in one entry")

    facts = inspect(
        project_root, metadata_root, storage, allowlist, None if act is None else act.txid
    )
    projection = facts["projection"]
    fixed_point = model_projection(*captured[0]) if captured else None
    disagreement: str | None = None

    if halted and not captured:
        record = facts["record"]
        if record is None or (
            record.assembly_halt is None and record.state is not TransactionState.HALTED
        ):
            failures.append("a halt was raised without a durable halt record")

    if projection is not None and not captured and not halted:
        # The fifth outcome: a durable record `resolve` had nothing to classify, because
        # it was already settled and detached before the cut. Without its own bucket
        # these cells hide inside "cells - everything else", and a regression that
        # silently stopped classifying would look like a sweep full of settled cells.
        counts["settled"] = 1
        record = facts["record"]
        assert record is not None
        if facts["active"] or record.state not in {
            TransactionState.COMMITTED,
            TransactionState.ROLLED_BACK,
        }:
            failures.append(
                f"a durable record was neither classified nor settled: state="
                f"{record.state.name} active={facts['active']}"
            )

    if projection is None:
        counts["no_record"] = 1
        if captured:
            failures.append("recovery classified a world holding no durable record")
        differences = external_differences(before, world)
        if differences:
            failures.append(f"external state not preserved: {differences}")
    elif captured:
        if projection != fixed_point:
            disagreement = (
                f"durable {projection!r} disagrees with the recovery fixed point "
                f"{fixed_point!r}"
            )
        plan = captured[0][1]
        if type(plan) is HaltPlan:
            record = facts["record"]
            assert record is not None
            if record.halt_diagnostic != plan.diagnostic:
                disagreement = (
                    "the persisted halt diagnostic is not the plan's: "
                    f"{record.halt_diagnostic!r} != {plan.diagnostic!r}"
                )

    if captured and drift_footprint:
        # Counted only where recovery actually classified the world: a refused or
        # record-free cell preserves the blocker by never looking at it, which is not
        # the property the specification drift family is about. ALL of the footprint must
        # survive -- a drift that plants three paths and keeps one is not "the external
        # blocker was preserved".
        planted = _normalized_tree(before)
        settled_world = _normalized_tree(world)
        counts["drift_preserved"] = int(
            all(settled_world.get(rel) == planted.get(rel) for rel in drift_footprint)
        )

    # --- side assertions the recovery model does not model ------------------------------
    chain = facts["chain"]
    failures.extend(chain["failures"])
    record = facts["record"]
    if chain["present"] and record is not None:
        if record.registration_digest is not None and (
            record.registration_digest not in chain["registrations"]
        ):
            failures.append(
                f"record registration digest {record.registration_digest} is not a "
                "durable chain entry"
            )
        if record.settlement_digest is not None and (
            record.settlement_digest not in chain["settlements"]
        ):
            failures.append(
                f"record settlement digest {record.settlement_digest} is not a "
                "durable chain entry"
            )
    terminal = not facts["active"] and not halted
    if terminal:
        survivors = scratch_survivors(world)
        if survivors:
            failures.append(f"scratch survived a terminal state: {survivors}")
        occupied = occupied_slots(world)
        if occupied:
            failures.append(f"workspace slots are not empty: {occupied}")
        if chain["present"] and chain["survivors"]:
            failures.append("a chain staging survivor outlived a terminal state")
    if facts["unindexed_blobs"]:
        failures.append(f"unindexed blobs survived reclamation: {facts['unindexed_blobs']}")

    # --- what an act owes beyond its own record ------------------------------------------
    earlier = None if act is None else act.earlier_records
    if earlier is not None:
        failures.extend(_earlier_record_changes(earlier, facts["records"]))
    residue: tuple[tuple[str, str], ...] = ()
    if act is not None and not halted and (
        record is None or record.state is TransactionState.ROLLED_BACK
    ):
        residue = _residue(act, world, record)

    # --- the mandatory second pass --------------------------------------
    violation: str | None = None
    second, hidden_again = _call_under(spy, observe)
    if hidden is None and hidden_again is not None:
        failures.append(f"on the second entry, {hidden_again}")
    if second.kind != first.kind:
        violation = (
            f"the second pass ended {second.kind} ({second.reason}) where the first ended "
            f"{first.kind}"
            if second.kind != OBSERVED
            else f"the second pass observed {second.value!r} where the first ended {first.kind}"
        )
    elif halted and second.reason != first.reason:
        violation = f"the second pass halted on {second.reason!r} where the first halted on {first.reason!r}"
    elif not halted and second.value != first.value:
        violation = (
            f"the second pass observed {second.value!r} where the first observed {first.value!r}"
        )
    if violation is None:
        again = inspect(
            project_root, metadata_root, storage, allowlist, None if act is None else act.txid
        )
        if again["projection"] != projection:
            violation = (
                f"the second pass moved the projection: {projection!r} -> "
                f"{again['projection']!r}"
            )
        elif earlier is not None and (
            moved := sorted(
                txid for txid in earlier if again["records"].get(txid) != facts["records"].get(txid)
            )
        ):
            violation = f"the second pass moved the seed's records {moved}"
        elif world_digest(project_root, metadata_root) != digest:
            violation = "the second pass moved the world"

    return CellResult(
        agrees=disagreement is None,
        halted=halted,
        projection=projection,
        model_projection=fixed_point,
        world=world,
        counts=counts,
        disagreement=disagreement,
        second_pass_violation=violation,
        side_assertion_failures=tuple(failures),
        observation=None if halted else first.value,
        unobserved=(HALT, first.reason or "") if halted else None,
        residue=residue,
        record=record,
    )


def _earlier_record_changes(earlier: Mapping[str, tuple], records: Mapping[str, tuple]) -> list[str]:
    """Each record the seed held whose projection is not the seed's any more."""
    return [
        f"the seed's record {txid} projects {records.get(txid)!r} after recovery, not {held!r} "
        "as in the seed"
        for txid, held in sorted(earlier.items())
        if records.get(txid) != held
    ]
