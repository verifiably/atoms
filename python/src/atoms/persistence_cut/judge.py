"""Judging one cell: recover its rebuilt world and compare it with the recovery model."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from atoms.core.recovery import HaltPlan, TransactionState, apply_recovery_plan
from atoms.core.scratch import is_engine_reserved_leaf, is_scratch_leaf
from atoms.fs.bootstrap import PROBE_DIRECTORY
from atoms.persistence_cut.cells import Cell
from atoms.persistence_cut.projection import inspect
from atoms.persistence_cut.rebuild import (
    create_roots,
    discard_roots,
    realign_durable_identities,
    reconstruct,
)
from atoms.persistence_cut.state import WorldTree
from atoms.persistence_cut.stream import DB_FAMILY, Stream
from atoms.store.blobs import BLOBS_DIRECTORY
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
    reconciliation is under test here. The DB family is **excluded**: the store's
    durable state is compared by backup identity, never by file bytes,
    and no `-wal`/`-shm`/`-journal` file is ever replayed.
    """
    entries: list[tuple[str, str, int | None, str | None, str | None, tuple[int, int] | None]] = []
    groups: dict[tuple[int, int], list[str]] = {}
    for label, root in (("project", Path(project_root)), ("metadata", Path(metadata_root))):
        for path, info in _walk_lstat(root):
            if path.parent == root and path.name in DB_FAMILY:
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
    the lease entry ended in `TransactionHalted`, which is *not* a disagreement: the specification "cells where the recovery model halts assert the halt agrees and is preserved".

    `projection`/`model_projection` are the durable and reduced projections (the specification
    widened shape: state, commit decision, rollback result, halt diagnostic, journals,
    active). `world` is the post-recovery tree in `WorldState.tree`'s shape, consumed by
    directed repair assertions. `counts` carries the per-cell taxonomy.

    The three failure fields exist because the sweep *reports* rather than stopping at
    the first bad cell: a single failing cell says almost nothing about whether the
    disagreement is systematic, and the parametrized sweep test asserts the aggregated
    tuples are empty, which is the same assertion with a far better failure message.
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
            if path.parent == root and path.name in DB_FAMILY:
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
    """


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


def run_cell(
    cell: Cell,
    stream: Stream,
    roots: tuple[Path, Path],
    storage,
    *,
    enter: Callable[[Path, Path, list[tuple]], str],
    allowlist,
    drift: Callable[[Path], object] | None = None,
    retain: bool = False,
) -> CellResult:
    """Reconstruct one cell, recover it through the real composition path, and judge it
    against the recovery model.

    The steps, in order:

    1. reconstruct the cell's world into `roots`, which it creates, then realign
       the durable approval-evidence identities onto it (`realign_durable_identities` --
       without which every record-bearing cell halts on an artifact of reconstruction);
    2. plant the scenario's external drift, if this family asked for it;
    3. call `enter(project_root, metadata_root, captured)`, the recovery hook: one fresh
       lease entry, recovery running at entry, which appends each classification's
       `(snapshot, plan)` to `captured` and returns `"resolved"` or `"halted"`, or raises
       `Refused`;
    4. read the canonical durable projection, widened with `halt_diagnostic`;
    5. compute the recovery model's own fixed point over the captured `(snapshot, plan)` and compare;
    6. call the hook a **second** time and require the canonical projection and the world
       digest to be unchanged -- canonical projection equality, never SQLite byte
       equality (the specification: "not identical physical SQLite bytes");
    7. run the side assertions the recovery model does not model: the chain parses with its
       registration/settlement pairing intact, no generated scratch leaf survives a
       terminal state, the workspace slots are empty, and no unindexed blob remains.

    A cell with **no durable record** (a cut before the `prepared` commit) skips the recovery model
    comparison -- there is nothing to classify -- and instead asserts the store is empty,
    every external path survives untouched, and the engine's own scratch is reclaimed.

    A cell whose reconstructed world denies the engine access to one of its own leaves
    (`Refused`) asserts determinism only: the second pass must refuse identically and
    leave the world byte-identical, and an unexplained refusal is a side-assertion
    failure.

    The reconstructed roots are removed on the way out unless `retain=True`, which a
    caller that wants to inspect the finished world through the store itself (the
    directed absent-directory test) passes.

    `named_tuples`' cells arrive here too, from the other survivor vocabulary
    (`apply_survivors` on a bare chosen key, rather than `enumerate_cells`' folded set).
    Nothing below reads `cell.survivors` -- a `Cell` is a `Cell` -- so both run
    identically; `complete_named_cell` is what makes the bare one physically runnable.
    """
    project_root, metadata_root = roots
    create_roots(project_root, metadata_root)
    reconstruct(cell.state, project_root, metadata_root)
    counts = {
        "realigned_identities": realign_durable_identities(project_root, metadata_root),
        "classified": 0,
        "halted": 0,
        "plan_halted": 0,
        "assembly_halted": 0,
        "refused": 0,
        "no_record": 0,
        "settled": 0,
        "drifted": 0,
        "drift_preserved": 0,
    }

    reconstructed = world_tree(project_root, metadata_root)
    if drift is not None:
        # A cut early enough to predate the drift target's own directory cannot be
        # drifted at all -- `_drift_delete_target` writes into `d/`, which several cells
        # legitimately do not have. That is a property of the cell, not a failure: the
        # drift family's obligation ("the external blocker survives recovery") is over
        # the cells that could carry a blocker, counted in `drift_preserved`. Only the
        # missing-target errnos are absorbed; any other failure inside a drift callable
        # is a bug in the callable and propagates.
        try:
            drift(Path(project_root))
        except (FileNotFoundError, NotADirectoryError):
            counts["drifted"] = 0
        else:
            counts["drifted"] = 1
    before = world_tree(project_root, metadata_root)
    drift_footprint = tuple(
        rel for rel, value in before.items() if reconstructed.get(rel) != value
    )
    inaccessible = inaccessible_paths(before)

    failures: list[str] = []
    captured: list[tuple] = []
    refusal: str | None = None
    halted = False
    try:
        halted = enter(project_root, metadata_root, captured) == "halted"
    except Refused as refused:
        refusal = str(refused)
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
        second = None
        try:
            enter(project_root, metadata_root, [])
        except Refused as again:
            second = str(again)
        violation = (
            None
            if second == refusal and world_digest(project_root, metadata_root) == digest
            else f"first pass refused {refusal!r}; second pass gave {second!r}"
        )
        if not retain:
            discard_roots(project_root, metadata_root)
        return CellResult(
            agrees=True,
            halted=False,
            projection=None,
            model_projection=None,
            world=world,
            counts=counts,
            second_pass_violation=violation,
            side_assertion_failures=tuple(failures),
        )

    # `recover.resolve` classifies exactly once per resolution (`recover.py:712`), so a
    # second capture would mean the lease resolved twice inside one entry -- the spy is
    # the only place that could ever notice.
    assert len(captured) <= 1, f"classify_recovery ran {len(captured)} times in one entry"

    facts = inspect(project_root, metadata_root, storage, allowlist)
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

    # --- the mandatory second pass --------------------------------------
    violation: str | None = None
    try:
        enter(project_root, metadata_root, [])
    except Refused as refused:
        violation = f"the second pass refused where the first resolved: {refused}"
    if violation is None:
        again = inspect(project_root, metadata_root, storage, allowlist)
        if again["projection"] != projection:
            violation = (
                f"the second pass moved the projection: {projection!r} -> "
                f"{again['projection']!r}"
            )
        elif world_digest(project_root, metadata_root) != digest:
            violation = "the second pass moved the world"

    if not retain:
        discard_roots(project_root, metadata_root)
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
    )
