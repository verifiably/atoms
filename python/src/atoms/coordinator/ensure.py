"""Create-only placement of immutable files outside the transaction chain."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from enum import StrEnum

from atoms.coordinator.capture import PayloadSource, _stream_into
from atoms.coordinator.effects.common import verify_live_file
from atoms.coordinator.lease import Lease
from atoms.core.errors import PreconditionRefused
from atoms.core.fingerprint import FileState
from atoms.fs.backend import Backend
from atoms.fs.lock import close_all
from atoms.fs.lookup import inherited_constraints
from atoms.fs.resolve import EntryKind, FilesystemIdentity, PathResolver, PresentFrontier, _identity
from atoms.store.workspace import Workspace

__all__ = ("EnsureRefusal", "EnsureRefused", "run")

_CHUNK = 1 << 20


class EnsureRefusal(StrEnum):
    EXISTING_MISMATCH = "existing-mismatch"
    NOT_REGULAR = "not-regular"
    PAYLOAD_MISMATCH = "payload-mismatch"


class EnsureRefused(PreconditionRefused):
    """One listed path could not be ensured."""

    def __init__(self, path: str, reason: EnsureRefusal) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path!r}: {reason}")


def _confirm_present(
    backend: Backend,
    parent_fd: int,
    leaf: str,
    path: str,
    state: FileState,
    observed: PresentFrontier,
) -> None:
    if observed.kind is not EntryKind.REGULAR_FILE:
        raise EnsureRefused(path, EnsureRefusal.NOT_REGULAR)
    try:
        fd = backend.open_regular_nofollow(parent_fd, leaf)
    except OSError as caught:
        if caught.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
        raise EnsureRefused(path, EnsureRefusal.NOT_REGULAR) from caught

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or _identity(info) != observed.identity or info.st_nlink != 1:
            raise EnsureRefused(path, EnsureRefusal.NOT_REGULAR)
        digest = hashlib.sha256()
        length = 0
        while chunk := os.read(fd, _CHUNK):
            digest.update(chunk)
            length += len(chunk)
        if f"sha256:{digest.hexdigest()}" != state.content_hash or length != state.byte_len:
            raise EnsureRefused(path, EnsureRefusal.EXISTING_MISMATCH)
        backend.flush_file(fd)
    finally:
        backend.close_fd(fd)


def _publish(
    backend: Backend,
    workspace: Workspace,
    name: str,
    parent_fd: int,
    leaf: str,
    path: str,
    state: FileState,
    payloads: PayloadSource,
) -> bool:
    stage_fd = workspace.staging_fd
    fd = backend.create_exclusive(stage_fd, name, 0o600)
    try:
        with payloads.open(state.content_hash) as source:
            digest, length = _stream_into(backend, source, fd)
        if digest != state.content_hash or length != state.byte_len:
            raise EnsureRefused(path, EnsureRefusal.PAYLOAD_MISMATCH)
        backend.set_mode(fd, state.mode)
        backend.flush_file(fd)
        try:
            backend.transfer_noclobber(stage_fd, name, parent_fd, leaf)
        except FileExistsError:
            return False
        verify_live_file(backend, fd, parent_fd, leaf, state)
        backend.flush_file(fd)
        return True
    finally:
        backend.close_fd(fd)


def run(
    lease: Lease,
    workspace: Workspace,
    items: tuple[tuple[str, FileState], ...],
    payloads: PayloadSource,
) -> tuple[str, ...]:
    binding = lease._binding
    backend = binding.backend
    resolver = PathResolver(binding)
    created: list[str] = []
    flushed_edges: set[tuple[FilesystemIdentity, str, FilesystemIdentity]] = set()

    for index, (path, state) in enumerate(items):
        resolved = resolver.resolve(path)
        present = resolved.frontier
        if isinstance(present, PresentFrontier) and resolved.remainder:
            raise EnsureRefused(path, EnsureRefusal.NOT_REGULAR)
        if resolved.remainder:
            constraints = inherited_constraints(
                resolved.deepest_constraints, binding.evidence.configuration.filesystem_type
            )
            for component in resolved.remainder:
                resolver._require_name_fits(component, constraints, path)

        *parents, leaf = path.split("/")
        directory_fds = [binding.project_root_fd]
        identities = [resolved.root.identity]
        try:
            for depth, component in enumerate(parents):
                parent_fd = directory_fds[-1]
                if depth >= len(resolved.hops):
                    backend.mkdir_child(parent_fd, component, 0o755)
                child_fd = backend.open_child_directory(parent_fd, component)
                directory_fds.append(child_fd)
                identity = _identity(os.fstat(child_fd))
                if depth < len(resolved.hops) and identity != resolved.hops[depth].facts.identity:
                    raise PreconditionRefused(f"a directory on {path!r} changed during resolution")
                identities.append(identity)

            parent_fd = directory_fds[-1]
            if isinstance(present, PresentFrontier):
                _confirm_present(backend, parent_fd, leaf, path, state, present)
            elif _publish(backend, workspace, str(index), parent_fd, leaf, path, state, payloads):
                created.append(path)
            else:
                occupied = resolver.resolve(path)
                if not isinstance(occupied.frontier, PresentFrontier) or occupied.remainder:
                    raise EnsureRefused(path, EnsureRefusal.NOT_REGULAR)
                if tuple(hop.facts.identity for hop in occupied.hops) != tuple(identities[1:]):
                    raise PreconditionRefused(f"a directory on {path!r} changed during publication")
                _confirm_present(backend, parent_fd, leaf, path, state, occupied.frontier)

            backend.flush_directory(parent_fd)
            # Each remembered edge was present when its parent directory was flushed.
            for depth in reversed(range(len(parents))):
                edge = identities[depth], parents[depth], identities[depth + 1]
                if edge not in flushed_edges:
                    backend.flush_directory(directory_fds[depth])
                    flushed_edges.add(edge)
        finally:
            close_all(backend, reversed(directory_fds[1:]))

    return tuple(created)
