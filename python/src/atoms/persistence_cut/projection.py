"""The store and the chain of a recovered world, read back through one fresh binding.

The one module of the subpackage that builds the audited facade and binds a volume, with
an allowlist its caller supplies; nothing else belongs here.

A known bound, deliberate: `inspect` projects the **last** `transaction_record` row only.
Every synthetic scenario records exactly one transaction, so the last row is the
transaction.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from atoms.chain.model import RegisteredEntry, SettledEntry
from atoms.chain.read import validate_chain
from atoms.core.scratch import CHAIN_LEAF
from atoms.fs.audit import AuditedBackend
from atoms.fs.binding import bind_project_volume
from atoms.fs.lock import acquire_project_lock
from atoms.fs.platform import select_backend
from atoms.store.connection import open_store


def _record_txids(metadata_root: Path) -> tuple[str, ...]:
    """Every durable `transaction_record` txid, read outside the lock.

    `Store` exposes `read_record(txid)`/`read_active()` but no listing, and a cell whose
    recovery detached the record still needs its txid to project. Read directly.
    """
    db_path = Path(metadata_root) / "atoms.db"
    if not db_path.exists():
        return ()
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT txid FROM transaction_record ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    return tuple(row[0] for row in rows)


def _chain_facts(backend, binding) -> dict:
    """Validate the chain and pair its registrations with its settlements (the specification
    "chain registration/settlement ... asserted by separate end-to-end checks", the
    thing the recovery model deliberately does not model). Reuses `atoms.chain.read.validate_chain`, so
    a linearization, digest-name, or foreign-leaf fault raises from production code."""
    try:
        chain_fd = backend.open_child_directory(binding.project_root_fd, CHAIN_LEAF)
    except FileNotFoundError:
        return {"present": False, "failures": (), "entries": 0, "survivors": 0}
    try:
        validated = validate_chain(backend, chain_fd)
    finally:
        backend.close_fd(chain_fd)

    registrations = {
        digest: entry.txid
        for digest, entry in validated.entries
        if type(entry) is RegisteredEntry
    }
    failures: list[str] = []
    settlements: dict[str, str] = {}
    for digest, entry in validated.entries:
        if type(entry) is not SettledEntry:
            continue
        settlements[digest] = entry.txid
        if entry.registration not in registrations:
            failures.append(
                f"settlement {digest} names registration {entry.registration}, "
                "which is not a durable chain entry"
            )
        elif registrations[entry.registration] != entry.txid:
            failures.append(
                f"settlement {digest} for txid {entry.txid} pairs with a registration "
                f"for txid {registrations[entry.registration]}"
            )
    return {
        "present": True,
        "failures": tuple(failures),
        "entries": len(validated.entries),
        "survivors": len(validated.survivors),
        "registrations": registrations,
        "settlements": settlements,
    }


def inspect(project_root: Path, metadata_root: Path, storage, allowlist) -> dict:
    """The canonical durable projection plus the facts the recovery model does not model, read through
    ONE fresh binding: the record's projection with its `halt_diagnostic`, the chain, the
    workspace slots, and the unindexed blobs.

    One binding, not three: the project lock is exclusive, so a chain read taken under
    its own lock could not describe the same instant as the projection, and three lock
    acquisitions per cell would triple the sweep's cost for no added truth.
    """
    txids = _record_txids(metadata_root)
    backend = AuditedBackend(
        select_backend(), project_root=str(project_root), metadata_root=str(metadata_root)
    )
    with acquire_project_lock(backend, str(metadata_root)) as lock, bind_project_volume(
        str(project_root), lock, allowlist=allowlist, storage=storage
    ) as binding, open_store(binding) as store:
        records = {txid: store.read_record(txid) for txid in txids}
        active = store.read_active()
        workspaces = store.list_workspaces()
        unindexed = store.list_unindexed_blobs()
        chain = _chain_facts(binding.backend, binding)

    record = records[txids[-1]] if txids else None
    projection = (
        None
        if record is None
        else (
            record.state,
            record.committed,
            record.rollback_result,
            record.halt_diagnostic,
            record.journals,
            active is not None,
        )
    )
    return {
        "txid": None if record is None else record.txid,
        "record": record,
        "projection": projection,
        "active": active is not None,
        "workspaces": workspaces,
        "unindexed_blobs": unindexed,
        "chain": chain,
    }
