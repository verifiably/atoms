"""Rebuilding a modelled world on disk, and removing it again.

The one module of the subpackage that mutates the filesystem directly: a rebuilt world is
by definition written outside the audited facade, and nothing else belongs here.

A known bound, deliberate: `realign_durable_identities` counts an `lstat` hit as a
rewritten identity even when the reconstructed object is not a directory, so its return
value is an upper bound on "directories realigned", not an exact count. It is used as
evidence the step ran, never as an assertion target.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
from pathlib import Path

from atoms.fs.bootstrap import WORK_DIRECTORY
from atoms.persistence_cut.state import WorldState
from atoms.store.schema import SCHEMA_STATEMENTS


def resolve(rel: str, project_root: Path, metadata_root: Path) -> Path:
    label, _, tail = rel.partition("/")
    return (project_root if label == "project" else metadata_root) / tail


def reconstruct(state: WorldState, project_root: Path, metadata_root: Path) -> None:
    """Write `state.tree` onto fresh `project_root`/`metadata_root` directories: model inodes become fresh files, hard-link groups reproduced with `os.link`
    (files only), directory modes applied, symlink targets exact, and the cut's backup
    installed as `atoms.db` **alone** -- never any other `DB_FAMILY` name.

    Modes are applied explicitly with `os.chmod`, never left to `mkdir`'s/`open`'s mode
    argument alone -- the umask would otherwise drift the reconstructed mode away from
    the durable one the fidelity digest checks for.

    Directories are created at a permissive `0o700` first and only chmod'd to their
    *durable* mode in a final, deepest-first pass -- a survivor subset can legitimately
    include an entry `insert` without its paired `meta mode` unit (the specification
    independently-barrier-covered keys), so `_materialize_tree` can hand back a `0`
    (no permission bits at all) directory mode. Applying that mode immediately, before
    the directory is populated or a descendant is even created, would make every path
    through it unresolvable (`os.mkdir`/`os.chmod`/`os.link`/`os.symlink` all need `x`
    on every ancestor). Populating everything first, then locking modes down from the
    leaves toward the roots, means every write that needs to resolve through a
    directory has already happened before that directory's real (possibly `0`) mode is
    ever applied.
    """
    project_root = Path(project_root)
    metadata_root = Path(metadata_root)

    directories = sorted(
        (path for path, value in state.tree.items() if value[0] == "dir"),
        key=lambda path: path.count("/"),
    )
    for rel in directories:
        target = resolve(rel, project_root, metadata_root)
        target.mkdir()
        os.chmod(target, 0o700)

    groups: dict[tuple, list[str]] = {}
    singles: list[str] = []
    for rel, value in state.tree.items():
        if value[0] != "file":
            continue
        if len(value) == 4:
            groups.setdefault(value[3], []).append(rel)
        else:
            singles.append(rel)

    for rel in singles:
        _, content, mode = state.tree[rel]
        target = resolve(rel, project_root, metadata_root)
        target.write_bytes(content)
        os.chmod(target, mode)

    for members in groups.values():
        first, *rest = sorted(members)
        _, content, mode, _group = state.tree[first]
        first_target = resolve(first, project_root, metadata_root)
        first_target.write_bytes(content)
        os.chmod(first_target, mode)
        for rel in rest:
            os.link(first_target, resolve(rel, project_root, metadata_root))

    for rel, value in state.tree.items():
        if value[0] != "symlink":
            continue
        os.symlink(value[1], resolve(rel, project_root, metadata_root))

    # Deepest-first: every path that still needs to resolve *through* a directory
    # (every mkdir/write/link/symlink above) has already happened, so locking a
    # directory down to its real -- possibly `0` -- durable mode here can never block
    # a not-yet-done write.
    for rel in sorted(directories, key=lambda path: path.count("/"), reverse=True):
        os.chmod(resolve(rel, project_root, metadata_root), state.tree[rel][1])

    if state.backup_bytes is not None:
        memory = sqlite3.connect(":memory:")
        try:
            memory.deserialize(state.backup_bytes)
            db_path = metadata_root / "atoms.db"
            connection = sqlite3.connect(db_path)
            try:
                memory.backup(connection)
                # `backup_db` forced the file-format-version bytes back to 1 so the
                # image could be deserialized at all; a *reconstructed* store must be
                # what the live one was -- WAL. `open_database` refuses a completed
                # store in any other journal mode ("converting it would rewrite a
                # database on a guess"), so restoring the recorded mode here is part of
                # reconstruction fidelity, not a repair the engine is being spared.
                mode = connection.execute("PRAGMA journal_mode=wal").fetchone()[0]
                assert mode == "wal", f"reconstructed store would not take WAL: {mode!r}"
            finally:
                connection.close()
        finally:
            memory.close()


def realign_durable_identities(project_root: Path, metadata_root: Path) -> int:
    """Rewrite every durable `approval_evidence` identity onto the reconstructed inodes.

    Contract:  claims reconstruction is "exact up to inode renaming, ... safe because
    nothing durable stores inode numbers". That claim is **wrong about one durable
    document**: `transaction_record.approval_evidence`
    (`atoms.fs.approval.encode_approval_evidence`) pins `(st_dev, st_ino)` for every
    *existing* approved directory and for the work base. Recovery's first act on a live
    record is `_diff_approved_topology` (`coordinator/recover.py:402`), which compares
    those numbers against the live world and, on any difference, persists an
    `AssemblyHalt(APPROVAL_EVIDENCE_MISMATCH)` and raises -- **before**
    `classify_recovery` is ever reached. Reconstruction mints fresh inodes by
    construction, so without this step every record-bearing cell halts on an artifact of
    reconstruction and the recovery model agreement matrix asserts nothing at all (measured: 42 of
    `minimal-create`'s 103 cells, and every cell that ever reached a durable record).

    So the renaming the specification assumes is performed here, at the one place identity is durable:
    each identity-bearing directory's `(st_dev, st_ino)` is replaced by the reconstructed
    object's real one. A declared directory that is *absent* from the reconstructed world
    keeps its recorded identity -- an absent approved directory is a genuine finding the
    matrix must keep seeing, not a renaming. Planned directories (`identity: null`) and
    `mount_id` are untouched: the former carry no identity, and the latter is a real fact
    about the volume, identical because reconstruction stays on it.

    Returns the number of identities rewritten, so a caller can assert the step was not
    a silent no-op.
    """
    db_path = Path(metadata_root) / "atoms.db"
    if not db_path.exists():
        return 0

    def identity_of(path: Path) -> dict[str, int] | None:
        try:
            info = path.lstat()
        except OSError:
            return None
        return {"st_dev": info.st_dev, "st_ino": info.st_ino}

    # `trg_evidence_write_once` (`atoms.store.schema`) aborts any UPDATE of the column,
    # and `classify` compares the whole catalog -- including this trigger's exact SQL
    # text -- against `EXPECTED_CATALOG` before the store opens. So the trigger is
    # dropped and recreated from the production statement itself, never from a
    # hand-copied spelling that could drift from it.
    trigger = next(
        statement
        for statement in SCHEMA_STATEMENTS
        if "trg_evidence_write_once" in statement
    )

    rewritten = 0
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT txid, approval_evidence, assembly_halt FROM transaction_record"
        ).fetchall()
        for txid, evidence, stored_halt in rows:
            # `require_assembly_halt_binding` (`store/records.py:456`) demands
            # `halt.expected == record.approval_evidence`, so rewriting the evidence
            # under a stored halt would break that binding and surface as a
            # `ProtocolError` from deep inside recovery -- read as an engine bug, not as
            # the model's doing. Failing loud here is preferred over silently rewriting
            # `halt.expected` too: no synthetic scenario records a durable assembly halt
            # (measured: none, before or after the creation-mode ruling), and a future
            # sabotage arm that deliberately plants one must be *seen* by the model
            # rather than quietly repaired by it.
            assert stored_halt is None, (
                f"transaction_record {txid} carries a durable assembly halt; realigning "
                "its approval evidence would break the halt binding"
            )
            document = json.loads(evidence)
            work_base = Path(metadata_root) / WORK_DIRECTORY
            work_root = document["work_root"]
            if work_root is not None:
                found = identity_of(work_base)
                if found is not None and found != work_root["identity"]:
                    work_root["identity"] = found
                    rewritten += 1
            for item in document["directories"]:
                if item["identity"] is None:
                    continue
                relative = item["path"]
                target = (
                    work_base / txid
                    if relative is None
                    else Path(project_root) / relative
                    if relative
                    else Path(project_root)
                )
                found = identity_of(target)
                if found is None or found == item["identity"]:
                    continue
                item["identity"] = found
                rewritten += 1
            replacement = json.dumps(
                document, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
            if replacement == evidence:
                continue
            connection.execute("DROP TRIGGER trg_evidence_write_once")
            try:
                connection.execute(
                    "UPDATE transaction_record SET approval_evidence = ? WHERE txid = ?",
                    (replacement, txid),
                )
            finally:
                connection.execute(trigger)
        connection.commit()
    finally:
        connection.close()
    return rewritten


def create_roots(*roots: Path) -> None:
    """Create a cell's empty root directories, which must not exist yet."""
    for root in roots:
        root.mkdir()


def _open_up(root: Path, *, dir_fd: int | None = None) -> None:
    """Give the owner back the access a removal needs on `root` and every directory under
    it. A durable mode can deny the walk `rmtree` makes: a `set_mode` change to `0` is
    representable, and a survivor subset can leave a directory at it.

    The walk lists a symbolic link to a directory among the directories, and `chmod`
    follows one, so links are passed over: what a link names is not this tree's. Each
    directory is reached from the descriptor of the one above it. A relative `root` is
    taken in the directory `dir_fd` is open on."""
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700, dir_fd=dir_fd)
    for _parent, directories, _files, parent_fd in os.fwalk(root, dir_fd=dir_fd):
        for name in directories:
            if stat.S_ISLNK(os.lstat(name, dir_fd=parent_fd).st_mode):
                continue
            with contextlib.suppress(OSError):
                os.chmod(name, 0o700, dir_fd=parent_fd)


def discard_roots(*roots: Path) -> None:
    """Remove a finished cell's reconstructed trees.

    A compound sweep runs hundreds of cells; keeping every cell's two trees (each with its
    own `atoms.db`) would fill one temporary volume for the whole session. Everything the
    sweep asserts on is already in memory by the time this runs: the projections, the
    `world` tree, and the digests.

    A permission failure retries once with every directory opened up. Cleanup never fails
    a cell: the assertions are complete before it is called.
    """
    for root in roots:
        try:
            shutil.rmtree(root)
        except PermissionError:
            _open_up(root)
            shutil.rmtree(root, ignore_errors=True)


def remove_tree(directory: Path, *, dir_fd: int | None = None) -> None:
    """Remove `directory` and everything under it, or raise with part of it left.

    For a directory the caller has verified it may remove: nothing is checked here. A
    symbolic link is never followed, at the top or beneath it. Unlike `discard_roots` a
    failure is an error, because the caller is about to rebuild at this path. A relative
    `directory` is taken in the directory `dir_fd` is open on.
    """
    try:
        shutil.rmtree(directory, dir_fd=dir_fd)
    except PermissionError:
        _open_up(directory, dir_fd=dir_fd)
        shutil.rmtree(directory, dir_fd=dir_fd)


def make_directory(directory: Path, mode: int) -> None:
    """Create the one directory `directory`, which must not exist, at exactly `mode`."""
    os.mkdir(directory, 0o700)
    os.chmod(directory, mode)


def remove_file(path: Path) -> None:
    """Remove the one file `path`, which the caller has verified it may remove."""
    os.unlink(path)


def remove_empty_directory(directory: Path) -> None:
    """Remove `directory`, which must be empty."""
    os.rmdir(directory)
