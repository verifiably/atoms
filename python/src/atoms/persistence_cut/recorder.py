"""Recording one act: the backend recorder, the store commit sequencer, the seed snapshot.

A `RecordingCutBackend` sits beneath the audited facade and delegates every call to the
real backend. Recording is success-only: operands are resolved before the delegated call
(so a rename or removal can still name what it removed), and a failed delegated call
appends nothing, because the exception propagates before any
`_emit_mutation`/`_emit_barrier` call is reached.

Only creation (or reference-with-intent, per the specification short list:
`create_exclusive`, `create_or_open` when it creates, `mkdir_child`, `symlink_child`,
`link_anchor`, `transfer_noclobber`, `exchange`, `unlink_child`, `rmdir_child`, `write`,
`set_mode`, `set_marker_xattr`, `repair_entry_mode`) appends a `Mutation`; every other
Backend method is a pure delegate plus fd-table bookkeeping.

Store COMMITs share one sequencer with the recording backend (`attach_store_sequencer`):
each successful `Store.transaction()` exit appends a `Commit` event labelled from the
mutating `_StoreTransaction` method actually called inside it -- not from a precomputed,
effect-counted schedule, which only a single-effect act could have.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
from pathlib import Path

from atoms.persistence_cut.stream import (
    DB_FAMILY,
    Barrier,
    Commit,
    ModelInode,
    Mutation,
    Stream,
    Unit,
)
from atoms.store.connection import Store


class RecordingCutBackend:
    """Success-only recorder beneath the audited facade.

    Every Backend method is implemented explicitly. Pure opens and probes delegate and
    perform fd-table/identity bookkeeping only; the methods the specification lists as
    mutating additionally resolve operands before the delegated call, and append a
    `Mutation` after it succeeds.
    """

    def __init__(self, inner, stream: Stream) -> None:
        self._inner = inner
        self._stream = stream

    # --- identity and bookkeeping -------------------------------------------------
    def _register_identity(
        self, info: os.stat_result, *, parent_fd: int | None = None, name: str | None = None
    ) -> int:
        stream = self._stream
        identity_key = (info.st_dev, info.st_ino)
        token = stream.identity.get(identity_key)
        if token is not None:
            return token
        token = next(stream.tokens)
        stream.identity[identity_key] = token
        stream.identity_reverse[token] = identity_key
        if stat.S_ISDIR(info.st_mode):
            kind = "directory"
        elif stat.S_ISLNK(info.st_mode):
            kind = "symlink"
        else:
            kind = "file"
        target = None
        if kind == "symlink" and parent_fd is not None and name is not None:
            target = os.readlink(name, dir_fd=parent_fd)
        stream.inodes[token] = ModelInode(token, kind, target)
        if kind == "file":
            stream.images.setdefault(token, bytearray())
        return token

    def _forget_if_orphaned(self, token: int | None) -> None:
        """Evict `token`'s (st_dev, st_ino) mapping once no live entry names it.

        Called after every entry removal. Does *not* touch `stream.inodes` (token
        values are never reused) or any open fd's `fd_token` entry (unaffected,
        since `write`/`set_mode`/etc. read the fd table directly) -- only the
        forward `identity` lookup a *future* create/open would otherwise collide
        with if the real filesystem reuses the freed (st_dev, st_ino) pair.
        """
        stream = self._stream
        if token is None or any(value == token for value in stream.entries.values()):
            return
        identity_key = stream.identity_reverse.pop(token, None)
        if identity_key is not None:
            stream.identity.pop(identity_key, None)

    def _resolve_entry_token(self, parent_token: int, parent_fd: int, name: str) -> int:
        """The token at (parent_token, name), minting one from a pre-call lstat if unseen.

        Covers a name whose entry was never created through this recorder -- a seed-era
        survivor -- so a rename or removal of it still names the object it displaced.
        """
        stream = self._stream
        token = stream.entries.get((parent_token, name))
        if token is not None:
            return token
        info = os.lstat(name, dir_fd=parent_fd)
        token = self._register_identity(info, parent_fd=parent_fd, name=name)
        stream.entries[(parent_token, name)] = token
        return token

    def _track_open(self, fd: int) -> int:
        info = os.fstat(fd)
        token = self._register_identity(info)
        self._stream.fd_token[fd] = token
        return token

    # --- mutation / barrier emission ------------------------------------------------
    def _is_db_unit(self, unit: Unit) -> bool:
        stream = self._stream
        key = unit.key
        if key[0] == "entry":
            name = key[2]
            if name in DB_FAMILY:
                if unit.object_token is not None:
                    stream.db_tokens.add(unit.object_token)
                return True
            return False
        return key[1] in stream.db_tokens

    def _emit_mutation(self, *units: Unit) -> None:
        stream = self._stream
        kept = tuple(unit for unit in units if not self._is_db_unit(unit))
        if not kept:
            return
        for unit in kept:
            stream.pending[unit.key] = unit
        stream.events.append(Mutation(kept))

    def _pending_keys(self) -> frozenset:
        return frozenset(self._stream.pending)

    def _emit_barrier(self, covered: frozenset, *, kind: str) -> None:
        """Append the `Barrier` this flush publishes -- unless a the specification sabotage arm
        swallows it (`Stream.suppress`), in which case the covered units stay pending
        and no event is appended at all: the arm's whole content is that the model's
        recorded view no longer holds a durability barrier the engine really performed.
        `kind` is `"file"`/`"directory"`, the two flush shapes an arm distinguishes.
        """
        stream = self._stream
        if stream.suppress is not None and stream.suppress(stream, kind, covered):
            stream.suppressed += 1
            return
        for key in covered:
            stream.pending.pop(key, None)
        stream.events.append(Barrier(covered))

    # --- pure opens: delegate, then identity/fd bookkeeping only -------------------
    def open_root(self, path: str) -> int:
        fd = self._inner.open_root(path)
        self._track_open(fd)
        return fd

    def open_child_directory(self, parent_fd: int, name: str) -> int:
        fd = self._inner.open_child_directory(parent_fd, name)
        self._track_open(fd)
        return fd

    def open_directory_handle(self, parent_fd: int, name: str) -> int:
        fd = self._inner.open_directory_handle(parent_fd, name)
        self._track_open(fd)
        return fd

    def open_existing(
        self, parent_fd: int, name: str, *, read_write: bool = False, nofollow: bool = False
    ) -> int:
        fd = self._inner.open_existing(
            parent_fd, name, read_write=read_write, nofollow=nofollow
        )
        self._track_open(fd)
        self._stream.fd_offset[fd] = 0
        return fd

    def open_regular_nofollow(self, parent_fd: int, name: str) -> int:
        fd = self._inner.open_regular_nofollow(parent_fd, name)
        self._track_open(fd)
        return fd

    def symlink_fingerprint(self, parent_fd: int, name: str):
        return self._inner.symlink_fingerprint(parent_fd, name)

    def lock_exclusive(self, fd: int) -> None:
        self._inner.lock_exclusive(fd)

    def try_lock_exclusive(self, fd: int) -> bool:
        return self._inner.try_lock_exclusive(fd)

    def close_fd(self, fd: int) -> None:
        self._inner.close_fd(fd)
        stream = self._stream
        stream.fd_token.pop(fd, None)
        stream.fd_offset.pop(fd, None)

    def detach_fd(self, fd: int) -> None:
        self._inner.detach_fd(fd)
        stream = self._stream
        stream.fd_token.pop(fd, None)
        stream.fd_offset.pop(fd, None)

    # --- creation: mint a token, register the entry, emit ONE insert carrying the
    # creation mode (the specification as amended 2026-08-15 -- a create journals its inode
    # with its entry, so the mode cannot tear away beneath a durable entry; only a
    # later `set_mode`/`repair_entry_mode` change emits an independently tearing
    # `meta` unit) ----------------------------------------------------------------
    def create_exclusive(self, parent_fd: int, name: str, mode: int) -> int:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        fd = self._inner.create_exclusive(parent_fd, name, mode)
        token = self._register_identity(os.fstat(fd))
        stream.entries[(parent, name)] = token
        stream.fd_token[fd] = token
        stream.fd_offset[fd] = 0
        stream.creation_modes.setdefault(token, mode)
        self._emit_mutation(Unit(("entry", parent, name), "insert", token))
        return fd

    def create_or_open(self, parent_fd: int, name: str, mode: int) -> int:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            existed = True
        except FileNotFoundError:
            existed = False
        fd = self._inner.create_or_open(parent_fd, name, mode)
        token = self._register_identity(os.fstat(fd))
        stream.fd_token[fd] = token
        stream.fd_offset[fd] = 0
        if not existed:
            stream.entries[(parent, name)] = token
            stream.creation_modes.setdefault(token, mode)
            self._emit_mutation(Unit(("entry", parent, name), "insert", token))
        return fd

    def mkdir_child(self, parent_fd: int, name: str, mode: int) -> None:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        self._inner.mkdir_child(parent_fd, name, mode)
        token = self._register_identity(os.lstat(name, dir_fd=parent_fd))
        stream.entries[(parent, name)] = token
        stream.creation_modes.setdefault(token, mode)
        self._emit_mutation(Unit(("entry", parent, name), "insert", token))

    def symlink_child(self, parent_fd: int, name: str, target: str) -> None:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        self._inner.symlink_child(parent_fd, name, target)
        info = os.lstat(name, dir_fd=parent_fd)
        token = self._register_identity(info, parent_fd=parent_fd, name=name)
        stream.entries[(parent, name)] = token
        self._emit_mutation(Unit(("entry", parent, name), "insert", token))

    # --- removal ---------------------------------------------------------------
    def unlink_child(self, parent_fd: int, name: str) -> None:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        token = self._resolve_entry_token(parent, parent_fd, name)
        self._inner.unlink_child(parent_fd, name)
        stream.entries.pop((parent, name), None)
        self._forget_if_orphaned(token)
        self._emit_mutation(Unit(("entry", parent, name), "remove", token))

    def rmdir_child(self, parent_fd: int, name: str) -> None:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        token = self._resolve_entry_token(parent, parent_fd, name)
        self._inner.rmdir_child(parent_fd, name)
        stream.entries.pop((parent, name), None)
        self._forget_if_orphaned(token)
        self._emit_mutation(Unit(("entry", parent, name), "remove", token))

    # --- rename / exchange / hard link -----------------------------------------
    def transfer_noclobber(self, src_fd: int, src: str, dst_fd: int, dst: str) -> None:
        stream = self._stream
        src_dir = stream.fd_token[src_fd]
        dst_dir = stream.fd_token[dst_fd]
        token = self._resolve_entry_token(src_dir, src_fd, src)
        self._inner.transfer_noclobber(src_fd, src, dst_fd, dst)
        stream.entries.pop((src_dir, src), None)
        stream.entries[(dst_dir, dst)] = token
        self._emit_mutation(
            Unit(("entry", src_dir, src), "remove", token),
            Unit(("entry", dst_dir, dst), "insert", token),
        )

    def exchange(self, parent_fd: int, left: str, right: str) -> None:
        stream = self._stream
        parent = stream.fd_token[parent_fd]
        left_token = self._resolve_entry_token(parent, parent_fd, left)
        right_token = self._resolve_entry_token(parent, parent_fd, right)
        self._inner.exchange(parent_fd, left, right)
        stream.entries[(parent, left)] = right_token
        stream.entries[(parent, right)] = left_token
        self._emit_mutation(
            Unit(("entry", parent, left), "replace", right_token),
            Unit(("entry", parent, right), "replace", left_token),
        )

    def link_anchor(self, src_fd: int, src: str, dst_fd: int, dst: str) -> None:
        stream = self._stream
        src_dir = stream.fd_token[src_fd]
        dst_dir = stream.fd_token[dst_fd]
        token = self._resolve_entry_token(src_dir, src_fd, src)
        self._inner.link_anchor(src_fd, src, dst_fd, dst)
        stream.entries[(dst_dir, dst)] = token
        self._emit_mutation(Unit(("entry", dst_dir, dst), "insert", token))

    # --- content and metadata ----------------------------------------------------
    def write(self, fd: int, data: bytes) -> int:
        written = self._inner.write(fd, data)
        stream = self._stream
        token = stream.fd_token[fd]
        offset = stream.fd_offset.get(fd, 0)
        image = stream.images.setdefault(token, bytearray())
        image[offset : offset + written] = data[:written]
        stream.fd_offset[fd] = offset + written
        self._emit_mutation(Unit(("data", token), "image", token, bytes(image)))
        return written

    def set_mode(self, fd: int, mode: int) -> None:
        self._inner.set_mode(fd, mode)
        token = self._stream.fd_token.get(fd)
        if token is not None:
            self._emit_mutation(Unit(("meta", token, "mode"), "mode", token, mode))

    def set_marker_xattr(self, fd: int, name: str, value: bytes) -> None:
        self._inner.set_marker_xattr(fd, name, value)
        token = self._stream.fd_token.get(fd)
        if token is not None:
            self._emit_mutation(
                Unit(("meta", token, f"xattr:{name}"), "xattr", token, value)
            )

    def repair_entry_mode(self, parent_fd, name, mode, *, before_change) -> None:
        self._inner.repair_entry_mode(parent_fd, name, mode, before_change=before_change)
        stream = self._stream
        parent = stream.fd_token.get(parent_fd)
        if parent is None:
            return
        token = self._resolve_entry_token(parent, parent_fd, name)
        self._emit_mutation(Unit(("meta", token, "mode"), "mode", token, mode))

    # --- durable publish: barrier coverage --------------------------
    def flush_file(self, fd: int) -> None:
        self._inner.flush_file(fd)
        token = self._stream.fd_token.get(fd)
        covered = (
            frozenset(
                key
                for key in self._pending_keys()
                if key[0] in ("data", "meta") and key[1] == token
            )
            if token is not None
            else frozenset()
        )
        self._emit_barrier(covered, kind="file")

    def flush_directory(self, fd: int) -> None:
        self._inner.flush_directory(fd)
        directory = self._stream.fd_token.get(fd)
        covered = (
            frozenset(
                key
                for key in self._pending_keys()
                if (key[0] == "entry" and key[1] == directory)
                or (key[0] == "meta" and key[1] == directory)
            )
            if directory is not None
            else frozenset()
        )
        self._emit_barrier(covered, kind="directory")


# --- the store commit sequencer ------------------------------------------------


def backup_db(db_path: Path) -> bytes:
    """A serialized in-memory copy of the SQLite database at `db_path`.

    The live database runs WAL (design's own pragma probe), and `Connection.backup`
    copies page 1 verbatim -- including the file-format-version bytes at offsets 18/19,
    which read 2 ("may use WAL") on a WAL-mode source even though the `:memory:`
    destination itself only ever runs in-memory journalling (`PRAGMA journal_mode`
    reports `memory`, never `wal`, on `dest`). A later `Connection.deserialize` of
    those bytes then reads a WAL-format header on a fresh connection and fails
    (`OperationalError: unable to open database file`) trying to open a WAL sidecar no
    memory-VFS database can have. The backup is already a complete, page-consistent
    snapshot with no separate WAL to reconcile, so forcing both bytes back to 1 (legacy
    rollback format -- reconstruction never needs WAL, only a plain readable file) is
    safe and restores a cleanly deserializable image.
    """
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        dest = sqlite3.connect(":memory:")
        try:
            source.backup(dest)
            data = bytearray(dest.serialize())
            assert len(data) >= 20 and data[18] in (1, 2) and data[19] in (1, 2), (
                "not a SQLite file image at the expected file-format-version offsets "
                f"(len={len(data)}, [18]={data[18:19]!r}, [19]={data[19:20]!r})"
            )
            data[18] = 1
            data[19] = 1
            return bytes(data)
        finally:
            dest.close()
    finally:
        source.close()


class _LabelingTransaction:
    """Wraps one `_StoreTransaction`, naming the mutating method actually called.

    Not a positional schedule: a hardcoded list of names would hold only for a
    single-effect act, and a recorded act may carry several effects, so the label is read
    off the write instead of counted.
    """

    __slots__ = ("_inner", "_label")

    def __init__(self, inner) -> None:
        self._inner = inner
        self._label: str | None = None

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def label(self) -> str | None:
        return self._label

    def promote_staging(self, *args, **kwargs):
        result = self._inner.promote_staging(*args, **kwargs)
        self._label = "prepared"
        return result

    def insert_record(self, *args, **kwargs):
        result = self._inner.insert_record(*args, **kwargs)
        self._label = "prepared"
        return result

    def set_active(self, txid):
        result = self._inner.set_active(txid)
        self._label = "prepared" if txid is not None else "detach"
        return result

    def set_registration_digest(self, *args, **kwargs):
        result = self._inner.set_registration_digest(*args, **kwargs)
        self._label = "registration-binding"
        return result

    def set_settlement_digest(self, *args, **kwargs):
        result = self._inner.set_settlement_digest(*args, **kwargs)
        self._label = "settlement-binding"
        return result

    def set_transaction_state(self, txid, state):
        result = self._inner.set_transaction_state(txid, state)
        self._label = state.value
        return result

    def set_commit_decision(self, txid, decision):
        result = self._inner.set_commit_decision(txid, decision)
        self._label = decision.value
        return result

    def set_journal_state(self, txid, effect_id, state):
        result = self._inner.set_journal_state(txid, effect_id, state)
        self._label = f"{effect_id}-{state.value}"
        return result

    def set_assembly_halt(self, *args, **kwargs):
        result = self._inner.set_assembly_halt(*args, **kwargs)
        self._label = "assembly-halt"
        return result


def attach_store_sequencer(
    stream: Stream, patcher, metadata_root: str, *, stale_commit: str | None = None
) -> None:
    """Wrap `Store.transaction` so each successful exit appends a labelled `Commit`.

    The wrapper runs the original contextmanager to completion and, on success, backs up
    `atoms.db` and appends the event. `patcher` is any object with `setattr` and `undo`;
    undoing it is the caller's.

    `stale_commit` is the specification arm 5, and it is the one sabotage that is not a
    swallowed barrier: the named label's transaction still commits for real, but the
    model's durable metadata does **not** advance to it -- the `Commit` event carries the
    *previous* backup. That is exactly "cleanup and return proceed without the durable
    COMMITTED COMMIT": the run returns `COMMITTED` while nothing durable says so.

    The stale window is exactly **one commit wide**: `[the stale commit, the next
    commit)`. Only the named label's backup advance is withheld; the very next store
    transaction (in `minimal-create`, `settlement-binding`) takes a fresh, *real* backup
    of a database that has long since recorded the decision, so every cut at or after
    that commit reconstructs a store which does hold it. The arm's designated cut must
    therefore sit inside that window, at the stale commit itself.
    """
    original = Store.transaction
    db_path = Path(metadata_root) / "atoms.db"

    @contextlib.contextmanager
    def sequenced(self):
        with original(self) as txn:
            labeling = _LabelingTransaction(txn)
            yield labeling
        label = labeling.label()
        if label is None:
            raise AssertionError(
                "a store transaction committed without a recognized mutating call"
            )
        if label == stale_commit:
            stream.stale_commits += 1
            backup_id = max(stream.backups)
        else:
            backup_id = len(stream.backups)
            stream.backups[backup_id] = backup_db(db_path)
        stream.events.append(Commit(label, backup_id))

    patcher.setattr(Store, "transaction", sequenced)


# --- seeding -----------------------------------------------------------------------


def snapshot_seed(project_root: str, metadata_root: str, stream: Stream) -> None:
    """Register every seed-era object's identity/token, and populate the seed overlay
    `durable_state` folds from -- the root token for each labelled root, the seed-era
    entry map, every seed-era inode's mode, and every seed-era file's byte image -- by
    walking the real filesystem directly, before the recording backend is attached.

    Shares `stream.tokens`/`stream.identity`/`stream.inodes` with `RecordingCutBackend`,
    so a later Backend call touching one of these objects (a rename, a write) resolves
    the *same* token via its (st_dev, st_ino) identity -- unifying seed-era and recorded
    objects in one namespace (`stream`'s module docstring; the specification inode-identity
    ruling).
    """

    def register(info: os.stat_result, *, symlink_target: str | None = None) -> int:
        identity_key = (info.st_dev, info.st_ino)
        token = stream.identity.get(identity_key)
        if token is not None:
            return token
        token = next(stream.tokens)
        stream.identity[identity_key] = token
        stream.identity_reverse[token] = identity_key
        if stat.S_ISDIR(info.st_mode):
            kind = "directory"
        elif stat.S_ISLNK(info.st_mode):
            kind = "symlink"
        else:
            kind = "file"
        stream.inodes[token] = ModelInode(token, kind, symlink_target)
        return token

    def walk(directory: Path, parent_token: int, *, at_root: bool) -> None:
        for child in sorted(directory.iterdir()):
            name = child.name
            if at_root and name in DB_FAMILY:
                continue
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode):
                token = register(info, symlink_target=os.readlink(child))
            else:
                token = register(info)
                stream.seed_modes[token] = stat.S_IMODE(info.st_mode)
                if stat.S_ISREG(info.st_mode):
                    stream.seed_images[token] = child.read_bytes()
            stream.seed_entries[(parent_token, name)] = token
            if stat.S_ISDIR(info.st_mode):
                walk(child, token, at_root=False)

    for label, root in (("project", project_root), ("metadata", metadata_root)):
        base = Path(root)
        root_token = register(base.lstat())
        stream.roots[label] = root_token
        walk(base, root_token, at_root=True)
