"""Private root copy and fork orchestration.

Internal coordinator helper module invoked by `atoms.coordinator.commands`.
Maintains acyclic one-way imports (`commands -> _copy -> lifecycle / root`):
this module never imports `atoms.coordinator.commands`, receiving
`capture_baseline` as a callback from the public facade.
"""

from __future__ import annotations

import base64 as _base64
import contextlib
import errno
import json as _json
import os
import stat as _stat_module
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast as _cast

from atoms.chain.append import append_entry as _append_entry
from atoms.chain.append import bootstrap_chain as _bootstrap_chain
from atoms.chain.errors import ChainStateInvalid
from atoms.chain.model import GenesisEntry, PathStateJSON, state_from_json
from atoms.chain.read import validate_chain as _validate_chain
from atoms.coordinator import lifecycle as _lifecycle
from atoms.coordinator.lifecycle import (
    DestinationOverride,
    LifecycleState,
    RootOperationId,
    RootOperationInvalid,
    RootOperationMismatch,
    SourceSnapshotMoved,
    SourceSnapshotRefused,
    _validate_registered_surface,
)
from atoms.coordinator.recover import _registered_root
from atoms.coordinator.root import (
    _claimed_destination_lease as _root_claimed_destination_lease,
)
from atoms.coordinator.root import _lifecycle_view, _writable_recovery_lease
from atoms.core.errors import PreconditionRefused, ProtocolError, SpecValidationError
from atoms.core.fingerprint import FileState, SymlinkState
from atoms.core.paths import require_rel_path
from atoms.core.scratch import CHAIN_LEAF
from atoms.fs.audit import AuditedBackend
from atoms.fs.backend import Backend, write_all
from atoms.fs.lock import (
    acquire_existing_project_lock,
    close_all,
    establish_root,
)
from atoms.fs.volume import StorageProfile

_CaptureBaseline = Callable[
    [AuditedBackend, int, tuple[str, ...]],
    tuple[tuple[str, PathStateJSON], ...],
]


@dataclass(slots=True)
class _CopyPlan:
    """Everything one copy operation is, canonically: the identity IS the
    canonical request bytes, with the operation id riding beside them."""

    kind: str
    source_root: str
    source_metadata_root: str
    dest_root: str
    dest_metadata_root: str
    storage: StorageProfile
    source_head: str | None
    genesis_payload: bytes | None
    surface_paths: tuple[str, ...] | None
    overrides: tuple[DestinationOverride, ...] | None
    operation_id: str | None = None
    required_prefix: str | None = None
    required_states: tuple[tuple[str, PathStateJSON], ...] = ()

    def request_obj(self) -> dict[str, object]:
        if self.kind == "replicate":
            assert self.source_head is not None
            return _lifecycle.replicate_request(
                self.source_root,
                self.source_metadata_root,
                self.dest_root,
                self.dest_metadata_root,
                self.storage,
                self.source_head,
            )
        assert self.genesis_payload is not None
        assert self.overrides is not None
        assert self.source_head is not None
        return _lifecycle.fork_request(
            self.source_root,
            self.source_metadata_root,
            self.dest_root,
            self.dest_metadata_root,
            self.storage,
            self.source_head,
            self.genesis_payload,
            self.surface_paths,
            self.overrides,
            required_prefix=self.required_prefix,
            required_states=self.required_states,
        )

    def request(self) -> _lifecycle.OperationRequest:
        return _lifecycle.OperationRequest.of(self.request_obj())

    def claim(self) -> bytes:
        assert self.operation_id is not None
        return _lifecycle.encode_claim(self.operation_id, self.request())

    def final_state(self) -> str:
        return "writable" if self.kind == "fork" else "read-only-unserviceable"


class _NeedsSource(Exception):
    """Internal: destination evidence alone cannot finish this phase."""


@dataclass(frozen=True, slots=True)
class _CopySource:
    backend: Backend
    root_fd: int
    tip: str
    root_path: str


@contextlib.contextmanager
def _quiescent_read_only_root(backend, root: str, metadata_root: str):
    """A held existing metadata lock plus a detached-audited validated chain.

    The non-writable read path: no probe, reclamation,
    recovery, writable open, or sidecar write. Any state that would need
    recovery refuses instead.
    """

    lock = acquire_existing_project_lock(backend, metadata_root)
    assert lock is not None
    with lock:
        audited = AuditedBackend.detached(backend, project_root=root)
        root_fd, root_path, _ = establish_root(audited, root, create=False)
        try:
            try:
                chain_fd = audited.open_child_directory(root_fd, CHAIN_LEAF)
            except OSError as caught:
                raise PreconditionRefused(
                    "this root has no registered chain to read"
                ) from caught
            try:
                validated = _validate_chain(audited, chain_fd)
            finally:
                audited.close_fd(chain_fd)
            if validated.survivors:
                raise PreconditionRefused(
                    "a chain staging survivor requires recovery, which a "
                    "read-only entry never performs"
                )
            if validated.tip is None:
                raise PreconditionRefused("this root's chain has no entries")
            yield _CopySource(
                backend=audited,
                root_fd=root_fd,
                tip=validated.tip,
                root_path=root_path,
            ), validated
        finally:
            audited.close_fd(root_fd)


@contextlib.contextmanager
def _copy_source(backend, source_root: str, source_metadata_root: str, storage):
    """The copy-source lease: coherent for a writable source, quiescent for a
    read-only one, refused otherwise. A missing source propagates OSError."""
    source_fd, _, _ = establish_root(backend, source_root, create=False)
    backend.close_fd(source_fd)
    view = _lifecycle_view(backend, source_root, source_metadata_root, storage)
    if view.state is LifecycleState.WRITABLE:
        with _writable_recovery_lease(
            backend, source_root, source_metadata_root, storage
        ) as lease:
            chain_backend = _cast(AuditedBackend, lease._binding.backend)
            with _registered_root(lease) as (_chain_fd, validated):
                if validated.tip is None:
                    raise PreconditionRefused(
                        "the source root's chain has no entries"
                    )
                yield _CopySource(
                    backend=chain_backend,
                    root_fd=lease._binding.project_root_fd,
                    tip=validated.tip,
                    root_path=lease._binding.project_root_path,
                )
        return
    if view.state in (
        LifecycleState.READ_ONLY_SERVICEABLE,
        LifecycleState.READ_ONLY_UNSERVICEABLE,
    ):
        if view.schema_version == 2:
            raise PreconditionRefused(
                "a pre-lifecycle version-2 source cannot be read coherently; "
                "migrate_root_to_lifecycle_v3 is its only transition"
            )
        operation = view.operation
        if operation is not None and operation.phase != "complete":
            raise PreconditionRefused(
                "the source carries an incomplete root operation"
            )
        with _quiescent_read_only_root(
            backend, source_root, source_metadata_root
        ) as (source, _validated):
            yield source
        return
    raise PreconditionRefused(
        f"root lifecycle state {view.state.value} does not admit this root "
        "as a copy source"
    )


def _copy_declared_paths(
    entries: Mapping[str, object], plan: _CopyPlan
) -> frozenset[str]:
    declared = {
        path
        for path in entries
        if path.partition("/")[0] != CHAIN_LEAF
    }
    if plan.overrides:
        declared.update(override.path for override in plan.overrides)
    return frozenset(declared)


def _verify_copy_row(plan: _CopyPlan, row) -> None:
    if row.kind != plan.kind or row.request_json != plan.request().operation_json:
        raise RootOperationMismatch(
            "the recorded destination operation is not this request"
        )
    if plan.operation_id is None:
        plan.operation_id = row.operation_id
    elif row.operation_id != plan.operation_id:
        raise RootOperationMismatch(
            "the root claim and the recorded operation disagree"
        )


def _apply_overrides(plan: _CopyPlan, dest_backend, dest_root_fd: int) -> None:
    """Retained overrides, applied before baseline capture — idempotently on
    a retry, byte-for-byte or not at all."""
    assert plan.overrides is not None
    for override in plan.overrides:
        parent, _, leaf = override.path.rpartition("/")
        parents = parent.split("/") if parent else []
        opened: list[int] = []
        parent_fd = dest_root_fd
        try:
            for component in parents:
                parent_fd = dest_backend.open_child_directory(
                    parent_fd, component
                )
                opened.append(parent_fd)
            try:
                info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None:
                if not _stat_module.S_ISREG(info.st_mode):
                    raise PreconditionRefused(
                        f"override target {override.path!r} is not absent or "
                        "a regular file"
                    )
                fd = dest_backend.open_regular_nofollow(parent_fd, leaf)
                try:
                    existing = _lifecycle._read_fd(fd)
                finally:
                    dest_backend.close_fd(fd)
                if (
                    existing == override.payload
                    and _stat_module.S_IMODE(info.st_mode) == override.mode
                ):
                    continue
                dest_backend.unlink_child(parent_fd, leaf)
            fd = dest_backend.create_exclusive(parent_fd, leaf, override.mode)
            try:
                write_all(dest_backend, fd, override.payload)
                dest_backend.set_mode(fd, override.mode)
                dest_backend.flush_file(fd)
            finally:
                dest_backend.close_fd(fd)
            dest_backend.flush_directory(parent_fd)
        finally:
            close_all(dest_backend, reversed(opened))


def _visible_payload_path(path: str) -> bool:
    return all(not part.startswith(".") for part in path.split("/"))


def _finish_fork_construction(
    plan: _CopyPlan,
    dest_backend,
    dest_root_fd: int,
    source_entries: Mapping[str, PathStateJSON],
    *,
    capture_baseline: _CaptureBaseline,
) -> str:
    """Construct genesis from the copied snapshot or the explicit surface."""
    assert plan.genesis_payload is not None
    snapshot_baseline = None
    if plan.surface_paths is None:
        snapshot_baseline = tuple(
            (path, state)
            for path, state in sorted(source_entries.items())
            if state[0] != ("kind", "directory") and _visible_payload_path(path)
        )
    chain_fd = _bootstrap_chain(dest_backend, dest_root_fd)
    try:
        validated = _validate_chain(dest_backend, chain_fd)
        if validated.survivors:
            raise RootOperationInvalid("the claimed destination chain carries a staging survivor")
        if validated.entries:
            digest, genesis = validated.entries[0]
            if (
                type(genesis) is not GenesisEntry
                or genesis.payload != plan.genesis_payload
                or len(validated.entries) != 1
                or (snapshot_baseline is not None and genesis.baseline != snapshot_baseline)
            ):
                raise RootOperationInvalid("the claimed destination chain contradicts the retained fork operation")
            return digest
        if plan.surface_paths is None:
            assert snapshot_baseline is not None
            baseline = snapshot_baseline
        else:
            _apply_overrides(plan, dest_backend, dest_root_fd)
            baseline = capture_baseline(
                _cast(AuditedBackend, dest_backend), dest_root_fd, plan.surface_paths
            )
        return _append_entry(
            dest_backend,
            chain_fd,
            validated,
            GenesisEntry(plan.genesis_payload, baseline),
        )
    finally:
        dest_backend.close_fd(chain_fd)


def _prove_destination(
    plan: _CopyPlan,
    dest_backend: Backend,
    dest_root_fd: int,
    source_entries: Mapping[str, object],
    genesis_digest: str | None,
) -> _lifecycle.OperationRequest:
    """The destination snapshot, with its path set checked against exactly
    what this operation may have written: extras refuse."""
    chain_head = genesis_digest if plan.kind == "fork" else plan.source_head
    assert chain_head is not None
    snapshot = _lifecycle.tree_snapshot(dest_backend, dest_root_fd, chain_head)
    _head, dest_entries = _lifecycle.parse_snapshot(snapshot.operation_json)
    expected = {
        path
        for path in source_entries
        if plan.kind == "replicate" or path.partition("/")[0] != CHAIN_LEAF
    }
    if plan.kind == "fork":
        assert plan.overrides is not None and genesis_digest is not None
        expected.update(override.path for override in plan.overrides)
        expected.add(CHAIN_LEAF)
        expected.add(f"{CHAIN_LEAF}/{genesis_digest}")
    extras = set(dest_entries) - expected
    missing = expected - set(dest_entries)
    if extras or missing:
        raise RootOperationInvalid(
            "the destination tree does not match this operation: extra "
            f"{sorted(extras)}, missing {sorted(missing)}"
        )
    return snapshot


def _advance_copy(
    plan: _CopyPlan,
    source: _CopySource | None,
    lease,
    *,
    capture_baseline: _CaptureBaseline,
) -> None:
    """Run the remaining pipeline from the durable phase, raising
    `_NeedsSource` when destination evidence cannot carry a step alone."""
    store = lease._store
    binding = lease._binding
    dest_backend = binding.backend
    dest_root_fd = binding.project_root_fd

    row = store.read_root_operation()
    if row is None:
        if plan.operation_id is None:
            raise ProtocolError("a stamp requires the claimed operation id")
        _lifecycle._stamp_copy_destination(
            store,
            plan.operation_id,
            plan.kind,
            plan.request(),
            _lifecycle._read_machine_identity(),
            binding.project_root_path,
        )
        row = store.read_root_operation()
        assert row is not None
    else:
        _verify_copy_row(plan, row)

    if row.phase == "complete":
        return
    if row.phase == "recorded":
        if source is None:
            raise _NeedsSource
        snapshot = _lifecycle.tree_snapshot(
            source.backend,
            source.root_fd,
            plan.source_head or source.tip,
            exclude_chain=plan.kind == "fork",
        )
        if plan.required_prefix is not None:
            prefix = plan.required_prefix + "/"
            _, entries = _lifecycle.parse_snapshot(snapshot.operation_json)
            actual = {
                path: state
                for path, state in entries.items()
                if path.startswith(prefix) and state[0] != ("kind", "directory")
            }
            if actual != dict(plan.required_states):
                raise SourceSnapshotRefused(
                    f"source snapshot under {plan.required_prefix!r} disagrees with required states"
                )
        _lifecycle._store_source_snapshot(store, snapshot)
        row = store.read_root_operation()
        assert row is not None

    if row.phase == "source-snapshot-durable":
        assert row.source_snapshot_json is not None
        _head, entries = _lifecycle.parse_snapshot(row.source_snapshot_json)
        declared = _copy_declared_paths(entries, plan)
        dest_backend.set_declared_paths(declared)
        try:
            missing = _lifecycle._copy_tree(
                source.backend if source is not None else None,
                source.root_fd if source is not None else None,
                dest_backend,
                dest_root_fd,
                entries,
            )
            if missing:
                raise _NeedsSource
            genesis_digest = (
                _finish_fork_construction(
                    plan,
                    dest_backend,
                    dest_root_fd,
                    entries,
                    capture_baseline=capture_baseline,
                )
                if plan.kind == "fork"
                else None
            )
            snapshot = _prove_destination(
                plan, dest_backend, dest_root_fd, entries, genesis_digest
            )
        finally:
            dest_backend.clear_declared_paths()
        dest_backend.flush_directory(dest_root_fd)
        _lifecycle._store_tree_proof(store, snapshot, genesis_digest)
        row = store.read_root_operation()
        assert row is not None

    if row.phase == "tree-durable":
        assert row.source_snapshot_json is not None
        _head, entries = _lifecycle.parse_snapshot(row.source_snapshot_json)
        assert row.destination_snapshot_json is not None
        reproved = _prove_destination(
            plan, dest_backend, dest_root_fd, entries, row.genesis_digest
        )
        if reproved.operation_json != row.destination_snapshot_json:
            raise RootOperationInvalid(
                "the pre-grant destination tree contradicts its stored proof"
            )
        if plan.operation_id is None:
            plan.operation_id = row.operation_id
        _lifecycle.remove_root_claim(
            dest_backend, dest_root_fd, plan.claim()
        )
        _lifecycle._complete_root_operation(
            store, final_state=plan.final_state()
        )


def _preflight_claim(backend: Backend, dest_root: str) -> _lifecycle.RootClaim | None:
    """The published destination's claim, if the destination exists at all."""
    try:
        root_fd, _, _ = establish_root(backend, dest_root, create=False)
    except OSError as caught:
        if caught.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise
    try:
        payload = _lifecycle.read_root_claim(backend, root_fd)
    finally:
        backend.close_fd(root_fd)
    if payload is None:
        return None
    return _lifecycle.decode_claim(payload)


def _adopt_claim(plan: _CopyPlan, claim: _lifecycle.RootClaim) -> None:
    """An existing claim is resumable only for the exact operation request;
    replicate adopts the head its first invocation captured."""
    recorded = _json.loads(claim.request_json)
    if plan.kind == "replicate" and plan.source_head is None:
        head = recorded.get("source_head")
        _lifecycle.require_source_head(head)
        # Adopt the head the first invocation captured, then compare the
        # whole request: a later observed head never redefines the operation.
        plan.source_head = head
    if plan.request_obj() == recorded:
        plan.operation_id = claim.operation_id
        return
    raise RootOperationMismatch(
        "the destination claim names a different operation request"
    )


def _dest_metadata_carrier_exists(backend: Backend, dest_metadata_root: str) -> bool:
    try:
        fd, _, _ = establish_root(backend, dest_metadata_root, create=False)
    except OSError as caught:
        if caught.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise
    try:
        return os.path.exists(
            os.path.join(f"/proc/self/fd/{fd}", "atoms.db")
        )
    finally:
        backend.close_fd(fd)


@contextlib.contextmanager
def _claimed_destination_lease(backend: Backend, plan: _CopyPlan):
    """The destination's nonblocking lock plus its bound store lease."""
    with _root_claimed_destination_lease(
        backend, plan.dest_root, plan.dest_metadata_root, plan.storage
    ) as lease:
        yield lease


def _finish_with_source(
    backend: Backend,
    plan: _CopyPlan,
    *,
    capture_baseline: _CaptureBaseline,
) -> None:
    """The canonical two-lock order: source blocking, then destination tried;
    the phase is re-read after the destination comes back."""
    with _copy_source(
        backend, plan.source_root, plan.source_metadata_root, plan.storage
    ) as source:
        if plan.source_head is None:
            plan.source_head = source.tip
        elif source.tip != plan.source_head:
            raise SourceSnapshotMoved(
                f"the source head moved: expected {plan.source_head}, "
                f"observed {source.tip}"
            )
        with _claimed_destination_lease(backend, plan) as lease:
            row = _lifecycle._reread_phase_after_reacquisition(lease._store)
            if row is not None:
                _verify_copy_row(plan, row)
            _advance_copy(
                plan, source, lease, capture_baseline=capture_baseline
            )


def _copy_root(
    backend: Backend,
    plan: _CopyPlan,
    *,
    capture_baseline: _CaptureBaseline,
) -> RootOperationId:
    claim = _preflight_claim(backend, plan.dest_root)
    if claim is not None:
        _adopt_claim(plan, claim)
        return _resume_copy(backend, plan, capture_baseline=capture_baseline)
    try:
        dest_fd, _, _ = establish_root(backend, plan.dest_root, create=False)
    except OSError as caught:
        if caught.errno in (errno.ENOENT, errno.ENOTDIR):
            return _fresh_copy(backend, plan, capture_baseline=capture_baseline)
        raise
    backend.close_fd(dest_fd)
    # Occupied, claim-free: resumable only through its own matching carrier.
    if not _dest_metadata_carrier_exists(backend, plan.dest_metadata_root):
        raise PreconditionRefused(
            f"the copy destination {plan.dest_root!r} is occupied without a "
            "root claim; no-clobber refuses it"
        )
    return _resume_copy(backend, plan, capture_baseline=capture_baseline)


def _resume_copy(
    backend: Backend,
    plan: _CopyPlan,
    *,
    capture_baseline: _CaptureBaseline,
) -> RootOperationId:
    # First: what can the destination alone prove?
    needs_source = False
    with _claimed_destination_lease(backend, plan) as lease:
        row = lease._store.read_root_operation()
        if row is not None:
            if plan.kind == "replicate" and plan.source_head is None:
                # Adopt the retained head before comparing the full request.
                recorded = _json.loads(row.request_json)
                head = recorded.get("source_head")
                _lifecycle.require_source_head(head)
                plan.source_head = head
            _verify_copy_row(plan, row)
        if row is None and plan.operation_id is None:
            raise PreconditionRefused(
                f"the copy destination {plan.dest_root!r} carries neither a "
                "claim nor a recorded operation; no-clobber refuses it"
            )
        try:
            _advance_copy(
                plan, None, lease, capture_baseline=capture_baseline
            )
        except _NeedsSource:
            needs_source = True
    if needs_source:
        _finish_with_source(backend, plan, capture_baseline=capture_baseline)
    assert plan.operation_id is not None
    return RootOperationId(plan.operation_id)


def _fresh_copy(
    backend: Backend,
    plan: _CopyPlan,
    *,
    capture_baseline: _CaptureBaseline,
) -> RootOperationId:
    with _copy_source(
        backend, plan.source_root, plan.source_metadata_root, plan.storage
    ) as source:
        if plan.kind == "fork":
            assert plan.source_head is not None
            if source.tip != plan.source_head:
                raise SourceSnapshotMoved(
                    f"the source head moved: expected {plan.source_head}, "
                    f"observed {source.tip}"
                )
        else:
            plan.source_head = source.tip
        plan.operation_id = str(_lifecycle.mint_operation_id())
        dest_parent, dest_leaf = os.path.split(plan.dest_root)
        try:
            _lifecycle._publish_claimed_destination(
                backend, dest_parent, dest_leaf, plan.claim(), plan.operation_id
            )
        except OSError as caught:
            if caught.errno != errno.EEXIST:
                raise
            raced = _preflight_claim(backend, plan.dest_root)
            if raced is None:
                raise PreconditionRefused(
                    f"the copy destination {plan.dest_root!r} appeared without "
                    "a root claim; no-clobber refuses it"
                ) from caught
            plan.operation_id = None
            _adopt_claim(plan, raced)
        with _claimed_destination_lease(backend, plan) as lease:
            _advance_copy(
                plan, source, lease, capture_baseline=capture_baseline
            )
    assert plan.operation_id is not None
    return RootOperationId(plan.operation_id)


def _validate_fork_check(
    required_prefix: str | None,
    required_states: tuple[tuple[str, PathStateJSON], ...],
    surface_paths: tuple[str, ...] | None,
    overrides: tuple[DestinationOverride, ...],
) -> None:
    if required_prefix is None:
        if surface_paths is None:
            raise PreconditionRefused("a snapshot-derived surface requires a required_prefix")
        if required_states:
            raise PreconditionRefused("required_states needs a required_prefix")
        return
    if type(required_prefix) is not str:
        raise PreconditionRefused("required_prefix must be an exact str")
    try:
        prefix = require_rel_path("required_prefix", required_prefix) + "/"
    except SpecValidationError as caught:
        raise PreconditionRefused(str(caught)) from caught
    if overrides:
        raise PreconditionRefused("a checked fork cannot have destination overrides")
    paths = _validate_registered_surface(tuple(path for path, _ in required_states))
    if surface_paths is None:
        if any(not path.startswith(prefix) or not _visible_payload_path(path) for path in paths):
            raise PreconditionRefused("required states must name visible paths under the required prefix")
    elif paths != tuple(path for path in surface_paths if path.startswith(prefix)):
        raise PreconditionRefused("required states must name exactly the registered surface under the required prefix")
    for path, facts in required_states:
        try:
            state = state_from_json(facts)
        except ChainStateInvalid as caught:
            raise PreconditionRefused(f"invalid required state for {path!r}: {caught}") from caught
        if not isinstance(state, (FileState, SymlinkState)):
            raise PreconditionRefused(f"required state for {path!r} must be a file or symlink")


def _plan_copy(
    backend: Backend,
    kind: str,
    source_root: str,
    source_metadata_root: str,
    dest_root: str,
    dest_metadata_root: str,
    storage: StorageProfile,
    *,
    source_head: str | None,
    genesis_payload: bytes | None,
    surface_paths: tuple[str, ...] | None,
    dest_overrides: tuple[DestinationOverride, ...] | None,
    required_prefix: str | None = None,
    required_states: tuple[tuple[str, PathStateJSON], ...] = (),
) -> _CopyPlan:
    # The source spellings canonicalize without requiring existence: a
    # tree-durable or complete retry never opens the source, and a moved or
    # missing source must not block the suffix destination evidence can
    # finish. The paths that DO need the source raise their own
    # OSError when they open it.
    source_canonical, _ = _lifecycle.canonical_absent_ok(backend, source_root)
    source_metadata_canonical, _ = _lifecycle.canonical_absent_ok(
        backend, source_metadata_root
    )
    dest_canonical, _exists = _lifecycle.canonical_absent_ok(backend, dest_root)
    dest_metadata_canonical, _ = _lifecycle.canonical_absent_ok(
        backend, dest_metadata_root
    )
    _lifecycle.require_nonoverlapping(
        {
            "source_root": source_canonical,
            "source_metadata_root": source_metadata_canonical,
            "dest_root": dest_canonical,
            "dest_metadata_root": dest_metadata_canonical,
        }
    )
    return _CopyPlan(
        kind=kind,
        source_root=source_canonical,
        source_metadata_root=source_metadata_canonical,
        dest_root=dest_canonical,
        dest_metadata_root=dest_metadata_canonical,
        storage=storage,
        source_head=source_head,
        genesis_payload=genesis_payload,
        surface_paths=surface_paths,
        overrides=dest_overrides,
        required_prefix=required_prefix,
        required_states=required_states,
    )


def _pending_fork_evidence(
    backend: Backend,
    dest_root: str,
    dest_metadata_root: str,
    storage: StorageProfile,
) -> tuple[RootOperationId, str] | None:
    """Resolve one pending identity and its retained request from the same evidence."""
    dest_canonical, dest_exists = _lifecycle.canonical_absent_ok(
        backend, dest_root
    )
    dest_metadata_canonical, _ = _lifecycle.canonical_absent_ok(
        backend, dest_metadata_root
    )
    claim: _lifecycle.RootClaim | None = None
    if dest_exists:
        claim = _preflight_claim(backend, dest_canonical)
    if claim is not None:
        recorded = _json.loads(claim.request_json)
        if recorded.get("kind") != "fork":
            raise RootOperationMismatch(
                "the destination retains a non-fork operation"
            )
        if (
            recorded.get("dest_root") != dest_canonical
            or recorded.get("dest_metadata_root") != dest_metadata_canonical
        ):
            raise RootOperationMismatch(
                "the destination claim names a different destination"
            )
    view = (
        _lifecycle_view(backend, dest_root, dest_metadata_root, storage)
        if dest_exists
        else None
    )
    if view is None or view.state is LifecycleState.METADATA_LESS:
        if view is not None and view.schema_version == 2:
            raise PreconditionRefused(
                "the destination carries a pre-lifecycle version-2 store"
            )
        return (
            None
            if claim is None
            else (RootOperationId(claim.operation_id), claim.request_json)
        )
    if view.state is LifecycleState.BINDING_MISMATCHED:
        raise PreconditionRefused("destination lifecycle binding mismatched")
    if view.schema_version == 2:
        raise PreconditionRefused(
            "the destination carries a pre-lifecycle version-2 store"
        )
    operation = view.operation
    if operation is None:
        if claim is not None:
            raise RootOperationMismatch(
                "the destination claim has no recorded operation"
            )
        return None
    if operation.kind != "fork":
        raise RootOperationMismatch(
            "the destination retains a non-fork operation"
        )
    if claim is not None and (
        claim.operation_id != operation.operation_id
        or claim.request_json != operation.request_json
        or claim.request_hash != operation.request_hash
    ):
        raise RootOperationMismatch(
            "the root claim and the recorded operation disagree"
        )
    if operation.phase == "complete":
        if claim is not None:
            raise RootOperationInvalid(
                "a root claim survived the operation it names"
            )
        return None
    return RootOperationId(operation.operation_id), operation.request_json


def _plan_from_fork_request(
    recorded: dict[str, object], storage: StorageProfile
) -> _CopyPlan:
    overrides = tuple(
        DestinationOverride(
            path=str(entry["path"]),
            payload=_base64.b64decode(str(entry["payload_b64"])),
            mode=int(entry["mode"]),  # type: ignore[arg-type]
        )
        for entry in _cast(list[dict[str, object]], recorded["dest_overrides"])
    )
    required_states = tuple(
        (path, tuple((key, value) for key, value in state))
        for path, state in _cast(
            list[tuple[str, list[tuple[str, str]]]],
            recorded.get("required_states", []),
        )
    )
    required_prefix = _cast(str | None, recorded.get("required_prefix"))
    raw_surface = recorded["surface_paths"]
    surface_paths = (
        None
        if raw_surface is None
        else tuple(str(path) for path in _cast(list[object], raw_surface))
    )
    _validate_fork_check(required_prefix, required_states, surface_paths, overrides)
    return _CopyPlan(
        kind="fork",
        source_root=str(recorded["source_root"]),
        source_metadata_root=str(recorded["source_metadata_root"]),
        dest_root=str(recorded["dest_root"]),
        dest_metadata_root=str(recorded["dest_metadata_root"]),
        storage=storage,
        source_head=str(recorded["expected_source_head"]),
        genesis_payload=_base64.b64decode(str(recorded["genesis_payload_b64"])),
        surface_paths=surface_paths,
        overrides=overrides,
        required_prefix=required_prefix,
        required_states=required_states,
    )


def _read_pending_fork_request(
    backend: Backend,
    dest_root: str,
    dest_metadata_root: str,
    storage: StorageProfile,
    operation_id: RootOperationId,
) -> dict[str, object]:
    if type(operation_id) is not str:
        raise ProtocolError("operation_id must be an exact str")
    evidence = _pending_fork_evidence(backend, dest_root, dest_metadata_root, storage)
    if evidence is None or evidence[0] != operation_id:
        raise RootOperationMismatch("no pending fork operation with this identity")
    recorded = _json.loads(evidence[1])
    if recorded.get("storage_profile") != {"profile_id": storage.profile_id}:
        raise RootOperationMismatch(
            "the retained operation names a different storage profile"
        )
    return recorded
