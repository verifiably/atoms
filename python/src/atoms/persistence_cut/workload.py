"""A consumer workload and its recording: one real write act, one root under cut.

A consumer declares the root its act writes transactionally, the workspace that root
lies in, and every other root the act enters as a bystander. `record` runs the act once
against a recording backend and returns what the act did to the root under cut, or
refuses by raising.
"""

from __future__ import annotations

import errno
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from atoms.coordinator import execute
from atoms.core.canonical import from_canonical_json
from atoms.core.effects import Effect, variant_name
from atoms.fs.backend import Backend
from atoms.persistence_cut.judge import world_digest
from atoms.persistence_cut.recorder import (
    RecordingCutBackend,
    RootUnderCutBackend,
    attach_store_sequencer,
    backup_db,
    snapshot_seed,
)
from atoms.persistence_cut.sabotage import Sabotage, audit_sabotage, install_sabotage
from atoms.persistence_cut.stages import Stage, decision_position, derive_stages
from atoms.persistence_cut.stream import Commit, Seed, Stream
from atoms.persistence_cut.workspace import (
    DirectoryIdentity,
    Workspace,
    WorkspaceRefused,
    confined_directory,
    hold_directories,
    open_directories,
    overlap,
    release_directories,
    verify_workspace,
)

# The first cut of a consumer recording: the seed world, with nothing of the act durable.
# Cut 0, the empty world before the seed, is not a state the act can leave.
FIRST_CUT = 1

_REPORTED_VIOLATIONS = 8


class RecordingRefused(Exception):
    """A workload cannot be recorded as one act on one root inside its workspace."""


class Patcher(Protocol):
    """What `record` needs of a patcher: `pytest.MonkeyPatch` is one."""

    def setattr(self, target: object, name: str, value: object) -> None: ...

    def undo(self) -> None: ...


@dataclass(frozen=True)
class CutRoot:
    """One root, as the two directories the engine is given for it."""

    project_root: Path
    metadata_root: Path


@dataclass(frozen=True)
class Workload:
    """One consumer act and where it runs.

    `act` is given the recording backend and must put it where its composition root
    hands a backend to the engine. `root` is the one root the act writes
    transactionally; it lies in `workspace`. `bystanders` are roots the act may enter
    but must not write.
    """

    name: str
    workspace: Workspace
    root: CutRoot
    bystanders: tuple[CutRoot, ...]
    act: Callable[[Backend], object]


@dataclass(frozen=True)
class Recording:
    """One recorded act.

    `stream` holds the root under cut's traffic alone. `txid` is the one transaction
    record the act's `prepared` commit added. `effects` are that transaction's effects,
    in order, and `effect_kinds` names their kinds. `stages` are the act's named stages in
    the order it passed them: its store commits, and the marks derived from the stream.
    `decision_position` is the first cut at which the `committed` commit is durable, or
    `None` for an act that never decided. `result` is what the act returned and `error`
    what it raised (one of them is `None`). `root_identities` are the identities of the
    root's project and metadata directories, held from before the act. `seed_digest` and
    `final_digest` are the live world's digest immediately before and after the act, the
    database family left out.
    """

    workload: Workload
    stream: Stream
    txid: str
    first_cut: int
    effects: tuple[Effect, ...]
    effect_kinds: frozenset[str]
    stages: tuple[Stage, ...]
    decision_position: int | None
    result: object
    error: Exception | None
    root_identities: tuple[DirectoryIdentity, DirectoryIdentity]
    seed_digest: str
    final_digest: str


def _check_placement(workload: Workload) -> tuple[DirectoryIdentity, DirectoryIdentity]:
    """The identities of the root's two directories, once the workload is placed as
    confinement requires: the workspace is the one this process allocated, both
    directories lie strictly inside it with no symbolic link on the way, and every
    bystander directory is disjoint from both, as they are from each other."""
    workspace, root = workload.workspace, workload.root
    verify_workspace(workspace)
    try:
        identities = (
            confined_directory(workspace, root.project_root),
            confined_directory(workspace, root.metadata_root),
        )
    except WorkspaceRefused as refused:
        raise RecordingRefused(f"the root under cut is not confined: {refused}") from refused
    # A rebuild removes and re-creates each directory by itself, so neither may hold the other.
    fault = overlap(os.path.realpath(root.project_root), os.path.realpath(root.metadata_root))
    if fault is not None:
        raise RecordingRefused(f"metadata directory {root.metadata_root} {fault} {root.project_root}")
    for bystander in workload.bystanders:
        for theirs in (bystander.project_root, bystander.metadata_root):
            for ours in (root.project_root, root.metadata_root):
                fault = overlap(os.path.realpath(ours), os.path.realpath(theirs))
                if fault is not None:
                    raise RecordingRefused(f"bystander directory {theirs} {fault} {ours}")
    return identities


def _transaction_records(image: bytes | None) -> dict[str, str]:
    """`txid -> spec_json` for every transaction record in one store backup."""
    if image is None:
        return {}
    memory = sqlite3.connect(":memory:")
    try:
        memory.deserialize(image)
        return dict(memory.execute("SELECT txid, spec_json FROM transaction_record"))
    finally:
        memory.close()


def _the_acts_record(stream: Stream) -> tuple[str, str] | str:
    """The `(txid, spec_json)` of the one record the act's `prepared` commit added, or
    the reason the stream does not hold exactly one transaction."""
    backup_before = 0
    added: list[dict[str, str]] = []
    for event in stream.events:
        if type(event) is Seed:
            backup_before = event.backup_id
        elif type(event) is Commit:
            if event.label == "prepared":
                before = _transaction_records(stream.backups[backup_before])
                after = _transaction_records(stream.backups[event.backup_id])
                added.append({txid: spec for txid, spec in after.items() if txid not in before})
            backup_before = event.backup_id
    if not added:
        return "the act committed no transaction on the root under cut"
    if len(added) > 1:
        return f"the act committed {len(added)} transactions on the root under cut, not one"
    if len(added[0]) != 1:
        return (
            f"the act's prepared commit added {len(added[0])} transaction records, not one"
        )
    return next(iter(added[0].items()))


def recorded_effects(stream: Stream, txid: str) -> tuple[Effect, ...]:
    """The effects of transaction `txid`, in order, read from the backup of the `prepared`
    commit that added its record. Raises `KeyError` when no such commit holds it."""
    for event in stream.events:
        if type(event) is Commit and event.label == "prepared":
            spec = _transaction_records(stream.backups[event.backup_id]).get(txid)
            if spec is not None:
                return tuple(from_canonical_json(spec).effects)
    raise KeyError(f"no prepared commit of the stream added a record of transaction {txid}")


def _fail_effect(patcher: Patcher, ordinal: int) -> list[str]:
    """Make the engine's apply fail at the act's effect number `ordinal`, counted from 0.

    The failure is the operating system's refusal of the effect's first write: it is
    raised where the engine applies the effect, after the effect's `started` commit and
    before anything of it reaches the filesystem, so the engine's own rollback runs. The
    returned list names each effect it was raised for. `patcher` undoes it.
    """
    failed: list[str] = []
    apply = execute._apply_effect

    def failing(lease, approved, table, effect):
        if approved.compiled.spec.effects.index(effect) == ordinal:
            failed.append(effect.effect_id)
            raise OSError(errno.EIO, f"effect {ordinal} ({effect.effect_id}) was made to fail")
        return apply(lease, approved, table, effect)

    patcher.setattr(execute, "_apply_effect", failing)
    return failed


def record(
    workload: Workload,
    *,
    backend: Backend,
    patcher: Patcher,
    fail_effect: int | None = None,
    sabotage: Sabotage | None = None,
) -> Recording:
    """Record `workload.act` once, against `backend`, and return the recording.

    The act runs exactly once and is given a recording backend wrapping `backend`.
    `record` snapshots the seed, installs the store sequencer on the root's metadata
    root, runs the act, and keeps what the act returned or raised.

    **The patcher must be made for this call.** `record` undoes every patch it
    installed before it returns or raises, by calling `patcher.undo()`, which reverts
    everything on that patcher: a patch the caller put on the same object is undone
    with them. Pass a fresh `pytest.MonkeyPatch()`, never a shared fixture. Only a
    refusal of the arguments or the placement, raised before the seed is read or
    anything is patched, leaves the patcher alone.

    Raises `WorkspaceRefused` when the workload's workspace is not the directory this
    process allocated, when a bystander directory does not exist, or when the act left
    another directory where one of the root's two or of a bystander's was. Raises `RecordingRefused`, before the act runs, when the root under cut does not
    lie strictly inside that workspace, is reached through a symbolic link, or overlaps a
    bystander, or when one of its two directories holds the other. After the act, and
    before its result is handed back, raises `RecordingRefused` when a bystander received
    a mutation other than its own capability probing and the creation of its lock file,
    anything outside every declared root was mutated through the backend, a store other
    than the root's committed, the act committed no transaction or several, or the effect
    `fail_effect` names was never reached. The act's own error, if it raised one, is that
    refusal's cause. Raises `ValueError` when two of the act's stages would take one name, as two
    store commits with one label would.

    `fail_effect` is the ordinal, counted from 0 in `Recording.effects`' order, of one
    effect whose application is made to fail with an `OSError` before it writes anything.
    The engine then rolls the act back and settles it, all of it recorded; the act sees
    the engine's error as it would any other, and whatever it raises is kept in
    `Recording.error`. A negative ordinal is refused with `ValueError`. `sabotage`
    installs one falsification arm for this recording and audits it on the way out.
    """
    if fail_effect is not None and fail_effect < 0:
        raise ValueError(f"fail_effect counts the act's effects from 0, not {fail_effect}")
    identities = _check_placement(workload)
    # Held from before the act: a directory the act removes cannot then pass its inode on
    # to another one made at its path.
    opened = open_directories(
        {workload.root.project_root: identities[0], workload.root.metadata_root: identities[1]},
        bystanders=[
            directory
            for member in workload.bystanders
            for directory in (member.project_root, member.metadata_root)
        ],
    )
    try:
        recording = _record_held(
            workload,
            identities,
            backend=backend,
            patcher=patcher,
            fail_effect=fail_effect,
            sabotage=sabotage,
        )
        hold_directories(workload.workspace, opened)
    except BaseException:
        release_directories(opened)
        raise
    return recording


def _record_held(
    workload: Workload,
    identities: tuple[DirectoryIdentity, DirectoryIdentity],
    *,
    backend: Backend,
    patcher: Patcher,
    fail_effect: int | None,
    sabotage: Sabotage | None,
) -> Recording:
    """`record` once the placement holds and the root's directories are held open."""
    root = workload.root
    stream = Stream()
    foreign_commits: list[tuple[str, str | None]] = []
    failed: list[str] = []
    result: object = None
    error: Exception | None = None
    try:
        if sabotage is not None:
            install_sabotage(stream, sabotage)
        snapshot_seed(str(root.project_root), str(root.metadata_root), stream)
        database = root.metadata_root / "atoms.db"
        stream.backups[0] = backup_db(database) if database.exists() else None
        seed_digest = world_digest(root.project_root, root.metadata_root)
        stream.events.append(Seed(seed_digest, 0))

        recording_backend = RootUnderCutBackend(
            RecordingCutBackend(backend, stream),
            backend,
            root=(root.project_root, root.metadata_root),
            bystanders=[(member.project_root, member.metadata_root) for member in workload.bystanders],
        )
        attach_store_sequencer(
            stream,
            patcher,
            str(root.metadata_root),
            stale_commit=None if sabotage is None else sabotage.stale_commit,
            foreign_commits=foreign_commits,
        )
        if fail_effect is not None:
            failed = _fail_effect(patcher, fail_effect)
        try:
            result = workload.act(recording_backend)
        except Exception as raised:  # noqa: BLE001 - the consumer's own error is part of the recording
            error = raised
    finally:
        patcher.undo()
    final_digest = world_digest(root.project_root, root.metadata_root)
    stream.final_world_digest = final_digest

    refusals: list[str] = []
    violations = recording_backend.violations
    if violations:
        shown = "; ".join(violations[:_REPORTED_VIOLATIONS])
        more = len(violations) - _REPORTED_VIOLATIONS
        refusals.append(
            "the act mutated outside the root under cut ("
            + shown
            + (f"; and {more} more" if more > 0 else "")
            + ")"
        )
    if foreign_commits:
        refusals.append(
            "a store other than the root's committed ("
            + "; ".join(f"{path}, {label}" for path, label in foreign_commits[:_REPORTED_VIOLATIONS])
            + ")"
        )
    if fail_effect is not None and not failed:
        refusals.append(f"the act reached no effect {fail_effect}, so nothing was made to fail")
    found = _the_acts_record(stream)
    if isinstance(found, str) or refusals:
        reasons = [*refusals, found] if isinstance(found, str) else refusals
        raise RecordingRefused(f"{workload.name}: " + "; ".join(reasons)) from error
    txid, spec_json = found  # the one record the act's `prepared` commit added
    effects = tuple(from_canonical_json(spec_json).effects)
    stages = derive_stages(stream, txid)

    if sabotage is not None:
        audit_sabotage(stream, sabotage)
    return Recording(
        workload=workload,
        stream=stream,
        txid=txid,
        first_cut=FIRST_CUT,
        effects=effects,
        effect_kinds=frozenset(variant_name(effect) for effect in effects),
        stages=stages,
        decision_position=decision_position(stages),
        result=result,
        error=error,
        root_identities=identities,
        seed_digest=seed_digest,
        final_digest=final_digest,
    )
