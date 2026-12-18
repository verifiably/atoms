"""Opening the store: creation, reopen, the pinned profile, and liveness."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Self

from atoms.core.assembly import AssemblyHalt, encode_assembly_halt
from atoms.core.canonical import canonical_json, from_canonical_json
from atoms.core.errors import CapabilityUnavailable, ProtocolError
from atoms.core.recovery.model import (
    CommitDecision,
    HaltDiagnostic,
    JournalState,
    RollbackResult,
    TransactionState,
)
from atoms.core.spec import TransactionSpec
from atoms.fs.binding import ProjectBinding
from atoms.store.errors import MetadataStoreInvalid, translated
from atoms.store.records import (
    DELETE_ACTIVE,
    INSERT_ACTIVE,
    INSERT_EFFECT,
    INSERT_RECORD,
    INSERT_ROOT_LIFECYCLE,
    INSERT_ROOT_OPERATION,
    SELECT_ACTIVE,
    SELECT_APPROVAL_EVIDENCE,
    SELECT_RECORD,
    UPDATE_ASSEMBLY_HALT,
    UPDATE_COMMITTED,
    UPDATE_HALT_DIAGNOSTIC,
    UPDATE_JOURNAL_STATE,
    UPDATE_REGISTRATION_DIGEST,
    UPDATE_ROLLBACK_RESULT,
    UPDATE_ROOT_LIFECYCLE_STATE,
    UPDATE_ROOT_OPERATION_PHASE,
    UPDATE_ROOT_OPERATION_SOURCE_SNAPSHOT,
    UPDATE_ROOT_OPERATION_TREE_PROOF,
    UPDATE_SETTLEMENT_DIGEST,
    UPDATE_STATE,
    RootLifecycleRow,
    RootOperationRow,
    StoredRecord,
    coherence_findings,
    encode_diagnostic,
    load_record,
    load_root_lifecycle,
    load_root_operation,
    referenced_digests,
    require_assembly_halt_binding,
    require_identifier,
    require_member,
    require_text,
)
from atoms.store.schema import (
    APPLICATION_ID,
    EXPECTED_CATALOG,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    variant_of,
)
from atoms.store.workspace import (
    Workspace,
    create_workspace,
    list_workspaces,
    remove_workspace,
    reopen_workspace,
)

if TYPE_CHECKING:
    from atoms.store.blobs import StagedBlob

DATABASE_NAME = "atoms.db"
SIDECAR_NAMES = ("atoms.db-wal", "atoms.db-shm", "atoms.db-journal")
DATABASE_ENTRIES = (DATABASE_NAME, *SIDECAR_NAMES)
MINIMUM_SQLITE = (3, 37, 0)
DATABASE_MODE = 0o600

_SET_USER_VERSION = f"PRAGMA user_version = {SCHEMA_VERSION}"
_SET_APPLICATION_ID = f"PRAGMA application_id = {APPLICATION_ID}"
_BEGIN_IMMEDIATE = "BEGIN IMMEDIATE"
_BEGIN_DEFERRED = "BEGIN"
_COMMIT = "COMMIT"
_ROLLBACK = "ROLLBACK"
_READ_APPLICATION_ID = "PRAGMA application_id"
_READ_USER_VERSION = "PRAGMA user_version"
_READ_JOURNAL_MODE = "PRAGMA journal_mode"
_SET_JOURNAL_MODE_WAL = "PRAGMA journal_mode = WAL"
_READ_COMPILE_OPTIONS = "PRAGMA compile_options"
_QUICK_CHECK = "PRAGMA quick_check"
_FOREIGN_KEY_CHECK = "PRAGMA foreign_key_check"
_READ_CATALOG = "SELECT type, name, tbl_name, sql FROM main.sqlite_schema"
_READ_TEMP_CATALOG = "SELECT 1 FROM temp.sqlite_schema LIMIT 1"
_READ_DATA_VERSION = "PRAGMA main.data_version"
_READ_MAIN_SCHEMA_VERSION = "PRAGMA main.schema_version"
_READ_TEMP_SCHEMA_VERSION = "PRAGMA temp.schema_version"
_SELECT_PROOF_STATE = (
    "SELECT state, halt_diagnostic IS NOT NULL FROM transaction_record WHERE txid = ?"
)

_CONNECTION_PRAGMAS: tuple[tuple[str, str, str, object], ...] = (
    ("synchronous", "PRAGMA synchronous = FULL", "PRAGMA synchronous", 2),
    ("foreign_keys", "PRAGMA foreign_keys = ON", "PRAGMA foreign_keys", 1),
    ("temp_store", "PRAGMA temp_store = MEMORY", "PRAGMA temp_store", 2),
    ("trusted_schema", "PRAGMA trusted_schema = OFF", "PRAGMA trusted_schema", 0),
)


def gate(binding: ProjectBinding) -> None:
    """The liveness gate.

    A connection that outlives its binding or its lock is a connection writing to a volume
    nothing holds. `binding.backend` calls `_require_active`, which raises ProtocolError
    when the binding is closed *or* when the lock was released before it
    (`binding.py:110`) -- the idiom approve_for_project already uses at `approval.py:116`.
    """
    backend = binding.backend
    del backend


def require_platform(binding: ProjectBinding) -> None:
    """Refuse a build that cannot supply the semantics the schema depends on."""
    if sqlite3.sqlite_version_info < MINIMUM_SQLITE:
        raise CapabilityUnavailable(
            f"STRICT tables require SQLite >= 3.37; this build is "
            f"{sqlite3.sqlite_version}"
        )
    if not os.path.isdir("/proc/self/fd"):
        raise CapabilityUnavailable(
            "/proc/self/fd is required to repair a database whose mode the umask reduced "
            "below readability; there is no path-based fallback"
        )
    del binding


def _compile_options(connection: sqlite3.Connection) -> frozenset[str]:
    with translated("reading compile options"):
        return frozenset(row[0] for row in connection.execute(_READ_COMPILE_OPTIONS))


def _require_temp_store_capable(connection: sqlite3.Connection) -> None:
    if "TEMP_STORE=0" in _compile_options(connection):
        raise CapabilityUnavailable(
            "this SQLite build reports TEMP_STORE=0, under which temp_store=MEMORY is "
            "inert and its read-back still reports success"
        )


def _preflight_entries(binding: ProjectBinding, *, require_absent: bool) -> dict[str, os.stat_result]:
    """fstatat each of the four entries, no-follow. Any symlink refuses."""
    seen: dict[str, os.stat_result] = {}
    for name in DATABASE_ENTRIES:
        try:
            info = os.stat(name, dir_fd=binding.metadata_root_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise MetadataStoreInvalid(
                f"{name} under metadata_root is not a regular file; a symlink there "
                "redirects SQLite's own recovery"
            )
        seen[name] = info
    if require_absent and seen:
        raise MetadataStoreInvalid(
            "cannot create a store beside surviving database entries "
            f"{sorted(seen)}; a sidecar with no database is an invalid store shape"
        )
    return seen


def publish_entry(binding: ProjectBinding, fd: int) -> None:
    """Contract: make the mode exact and the directory entry durable.

    SQLite did not create this entry, so nothing in its durability contract promises the
    entry survives power loss: a record could be durable inside a file the directory does
    not name. Every flush goes through the Backend, which is where F_FULLFSYNC lives on
    macOS.
    """
    gate(binding)
    backend = binding.backend
    backend.set_mode(fd, DATABASE_MODE)
    backend.flush_file(fd)
    backend.flush_directory(binding.metadata_root_fd)


def install_authorizer(connection: sqlite3.Connection) -> None:
    def authorize(action: int, *_rest: object) -> int:
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    connection.set_authorizer(authorize)


def apply_connection_profile(connection: sqlite3.Connection) -> None:
    """The connection-local half of the specification, read back one at a time.

    foreign_keys is per-connection and off by default, and journal_mode and foreign_keys
    both fail silently rather than raising -- a store running without them is a store
    whose durability and referential claims are false.
    """
    _require_temp_store_capable(connection)
    for name, setter, reader, expected in _CONNECTION_PRAGMAS:
        with translated(f"setting {name}"):
            connection.execute(setter)
        with translated(f"reading back {name}"):
            observed = connection.execute(reader).fetchone()[0]
        if observed != expected:
            raise CapabilityUnavailable(
                f"PRAGMA {name} would not take: asked for {expected!r}, got {observed!r}"
            )


def apply_persistent_profile(binding: ProjectBinding, connection: sqlite3.Connection) -> None:
    """The persistent half: the WAL transition, which rewrites the database file."""
    gate(binding)
    with translated("setting journal_mode"):
        mode = connection.execute(_SET_JOURNAL_MODE_WAL).fetchone()[0]
    if mode != "wal":
        raise CapabilityUnavailable(
            f"the volume would not accept WAL journalling; journal_mode is {mode!r}"
        )


def _execute_schema(connection: sqlite3.Connection) -> None:
    """Every DDL statement, one execute() each.

    Never executescript: it issues a COMMIT before running, which under
    isolation_level=None ends the transaction this is called inside -- measured,
    in_transaction goes True to False across the call while the application_id written
    before it stays durable.
    """
    for statement in SCHEMA_STATEMENTS:
        with translated("creating the schema"):
            connection.execute(statement)


def _connect(binding: ProjectBinding) -> sqlite3.Connection:
    connection = sqlite3.connect(
        binding.verified_metadata_path(DATABASE_NAME), isolation_level=None
    )
    install_authorizer(connection)
    return connection


def create_store(binding: ProjectBinding) -> sqlite3.Connection:
    """Contract: docs/protocol.md. Returns a connection to a completed store."""
    require_platform(binding)
    _preflight_entries(binding, require_absent=True)

    gate(binding)
    backend = binding.backend
    fd = backend.create_exclusive(
        binding.metadata_root_fd, DATABASE_NAME, DATABASE_MODE
    )
    try:
        publish_entry(binding, fd)
    finally:
        backend.close_fd(fd)

    connection = _connect(binding)
    try:
        apply_persistent_profile(binding, connection)
        apply_connection_profile(connection)
        initialize_schema(binding, connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    """Close whatever SQLite transaction is still open. **The package's one swallow.**

    Every explicit transaction in the package ends through this on its failing path --
    initialization here, the write transaction and the read transaction in the specification, and
    the specification reclamation -- so "every exit closes the SQLite transaction" is one function
    rather than four copies of a shape, and the COMMIT is inside the guarded region at
    all four sites.

    It returns instead of raising. Contract:  is explicit that the exit "rolls back
    whatever is still open on *any* failing path and re-raises the original exception,
    never masking it with the rollback's own", and the caller's bare `raise` is what
    leaves. There is nothing else it could do: the transaction is lost either way, and
    replacing the cause with the consequence is what makes a failure unreadable.

    `in_transaction` is read *inside* the try because on a connection something already
    closed it does not return False -- it raises `ProgrammingError: Cannot operate on a
    closed database`, measured. That is not hypothetical: `Store.close()` called inside
    a `with transaction()` body leaves exactly that state, and reading the flag outside
    the try would replace the `ProtocolError` the caller earned with pysqlite's.

    Task 13 permits `except sqlite3.DatabaseError` without a bare `raise` in this
    function and in no other, by name (criterion 43).
    """
    try:
        if connection.in_transaction:
            connection.execute(_ROLLBACK)
    except sqlite3.DatabaseError:
        return


def initialize_schema(binding: ProjectBinding, connection: sqlite3.Connection) -> None:
    """Contract: one explicit transaction, gated immediately before COMMIT.

    The COMMIT is inside the `try`, not after it: a COMMIT that fails leaves the
    transaction open (measured), and `create_store` would then close a connection with a
    half-initialized schema still uncommitted rather than rolled back.
    """
    with translated("beginning initialization"):
        connection.execute(_BEGIN_IMMEDIATE)
    try:
        _execute_schema(connection)
        with translated("stamping the schema version"):
            connection.execute(_SET_USER_VERSION)
        with translated("stamping the application id"):
            connection.execute(_SET_APPLICATION_ID)
        gate(binding)
        with translated("committing initialization"):
            connection.execute(_COMMIT)
    except BaseException:
        _rollback_quietly(connection)
        raise


class Verdict(Enum):
    COMPLETED = "completed"
    RESUMABLE = "resumable"


def repair_unpublished(binding: ProjectBinding) -> None:
    """Contract: re-run the specification before SQLite is involved at all.

    Ordering this after classification made it unreachable: at 0o400 SQLite falls back to
    a read-only open, so the classification reads succeed and the first write of the
    resume fails 'attempt to write a readonly database'; at 0o000 nothing opens at all.
    Three failures, one cause -- the repair was issued from a position that could no
    longer carry it out.

    O_PATH is the only open that succeeds at mode 0o000, and fchmod on it fails EBADF, so
    the chmod goes through /proc/self/fd. That is race-free for the reason it exists: the
    descriptor pins the inode step 1 stat'd, so nothing between the two can substitute a
    symlink or a different file.

    The gate sits **immediately before the chmod**, not before the O_PATH open. The open
    is not a mutation, and gating in front of it would prove the lease was held when the
    repair began rather than when it changed a mode -- the specification exact complaint about a
    single gate at the front of an operation, in miniature.
    """
    backend = binding.backend
    backend.repair_entry_mode(
        binding.metadata_root_fd,
        DATABASE_NAME,
        DATABASE_MODE,
        before_change=lambda: gate(binding),
    )
    fd = backend.open_existing(
        binding.metadata_root_fd,
        DATABASE_NAME,
        read_write=True,
        nofollow=True,
    )
    try:
        publish_entry(binding, fd)
    finally:
        backend.close_fd(fd)


def _integrity_findings(connection: sqlite3.Connection) -> tuple[str, ...]:
    with translated("running quick_check"):
        quick = tuple(row[0] for row in connection.execute(_QUICK_CHECK))
    with translated("running foreign_key_check"):
        foreign = tuple(str(row) for row in connection.execute(_FOREIGN_KEY_CHECK))
    return tuple(finding for finding in quick if finding != "ok") + foreign


def _catalog(connection: sqlite3.Connection) -> frozenset[tuple[str, str, str, str | None]]:
    with translated("reading the catalog"):
        rows = connection.execute(_READ_CATALOG).fetchall()
    return frozenset(
        (kind, name, tbl, None if sql is None else sql.rstrip().rstrip(";"))
        for kind, name, tbl, sql in rows
    )


def classify(connection: sqlite3.Connection) -> Verdict:
    """Identity, version, and schema -- from reads alone."""
    with translated("reading application_id"):
        application_id = connection.execute(_READ_APPLICATION_ID).fetchone()[0]
    with translated("reading user_version"):
        user_version = connection.execute(_READ_USER_VERSION).fetchone()[0]
    catalog = _catalog(connection)

    if application_id == APPLICATION_ID:
        if user_version == 2:
            raise MetadataStoreInvalid(
                "this is a pre-lifecycle version-2 store; normal open never "
                "migrates it. migrate_root_to_lifecycle_v3 is its only "
                "transition to this build's schema"
            )
        if user_version == 3:
            raise MetadataStoreInvalid(
                "version 3 requires explicit upgrade with migrate_root_to_store_v4"
            )
        if user_version != SCHEMA_VERSION:
            raise MetadataStoreInvalid(
                f"incompatible store version {user_version}; this build knows "
                f"{SCHEMA_VERSION}. A newer store is not corrupt -- it is unreadable by "
                "this build -- and both mean stop, do not interpret this"
            )
        if catalog != EXPECTED_CATALOG:
            missing = EXPECTED_CATALOG - catalog
            extra = catalog - EXPECTED_CATALOG
            raise MetadataStoreInvalid(
                f"schema does not match version {SCHEMA_VERSION}: missing "
                f"{sorted(name for _k, name, _t, _s in missing)}, unexpected "
                f"{sorted(name for _k, name, _t, _s in extra)}"
            )
        return Verdict.COMPLETED

    if application_id == 0 and user_version == 0 and not catalog:
        return Verdict.RESUMABLE

    if application_id == 0:
        raise MetadataStoreInvalid(
            "version zero with a non-empty schema is not an initialization this engine "
            f"interrupted: user_version={user_version}, {len(catalog)} schema objects"
        )
    raise MetadataStoreInvalid(
        f"application_id {application_id} is not this engine's ({APPLICATION_ID})"
    )


def open_database(binding: ProjectBinding) -> sqlite3.Connection:
    """Contract: steps 1 through 6."""
    require_platform(binding)
    seen = _preflight_entries(binding, require_absent=False)
    if DATABASE_NAME not in seen:
        raise MetadataStoreInvalid(
            f"{DATABASE_NAME} is absent under metadata_root; "
            f"surviving entries {sorted(seen)}"
        )
    if seen[DATABASE_NAME].st_size == 0:
        repair_unpublished(binding)

    connection = _connect(binding)
    try:
        verdict = classify(connection)
        if verdict is Verdict.RESUMABLE:
            apply_persistent_profile(binding, connection)
            apply_connection_profile(connection)
            initialize_schema(binding, connection)
        else:
            with translated("reading journal_mode"):
                mode = connection.execute(_READ_JOURNAL_MODE).fetchone()[0]
            if mode != "wal":
                raise MetadataStoreInvalid(
                    f"a completed store must already be in WAL; this one reports "
                    f"{mode!r}. Converting it would rewrite a database on a guess"
                )
            apply_connection_profile(connection)
        findings = _integrity_findings(connection)
        if findings:
            raise MetadataStoreInvalid(
                "integrity check failed: " + "; ".join(findings)
            )
    except BaseException:
        connection.close()
        raise
    return connection


def reopen_store(binding: ProjectBinding) -> sqlite3.Connection:
    """Alias naming the caller's intent; `open_database` is the shared implementation."""
    return open_database(binding)


_STORE_TOKEN = object()


def _data_version(connection: sqlite3.Connection) -> int:
    with translated("reading the store data version"):
        return connection.execute(_READ_DATA_VERSION).fetchone()[0]


def _schema_versions(connection: sqlite3.Connection) -> tuple[int, int]:
    with translated("reading the main store schema version"):
        main = connection.execute(_READ_MAIN_SCHEMA_VERSION).fetchone()[0]
    with translated("reading the temporary store schema version"):
        temp = connection.execute(_READ_TEMP_SCHEMA_VERSION).fetchone()[0]
    return main, temp


@dataclass(frozen=True, slots=True)
class _JournalProof:
    """A fully checked record and the private connection's in-lock counters."""

    txid: str
    connection: sqlite3.Connection
    data_version: int
    schema_versions: tuple[int, int]
    total_changes: int

    def matches_start(self, connection: sqlite3.Connection) -> bool:
        return (
            self.connection is connection
            and self.total_changes == connection.total_changes
            and self.data_version == _data_version(connection)
            and self.schema_versions == _schema_versions(connection)
        )


def _seed_journal_proof(connection: sqlite3.Connection, txid: str) -> _JournalProof | None:
    with translated("reading journal proof record state"):
        row = connection.execute(_SELECT_PROOF_STATE, (txid,)).fetchone()
    if row is None or row[1] or row[0] in {
        TransactionState.HALTED.value,
        TransactionState.COMMITTED.value,
        TransactionState.ROLLED_BACK.value,
    }:
        return None
    if _catalog(connection) != EXPECTED_CATALOG:
        return None
    with translated("reading the temporary catalog"):
        temporary_object = connection.execute(_READ_TEMP_CATALOG).fetchone()
    if temporary_object is not None:
        return None
    return _JournalProof(
        txid, connection, _data_version(connection), _schema_versions(connection),
        connection.total_changes,
    )


class _StoreTransaction:
    """The only object that can write a record row.

    Every method verifies that this object is the store's current active transaction and
    that it is not spent. A retained object must not be able to write into a later
    transaction, and 'the caller should not do that' is not the same as 'the caller
    cannot'.
    """

    __slots__ = (
        "_journal_proof", "_journal_write", "_mutations", "_poisoned_by", "_promoted",
        "_spent", "_store", "_touched",
    )

    def __init__(
        self,
        store: Store,
        journal_proof: _JournalProof | None = None,
        *,
        _construction_token: object | None = None,
    ) -> None:
        if _construction_token is not _STORE_TOKEN:
            raise TypeError("transactions are created only by Store.transaction()")
        self._store = store
        self._spent = False
        self._touched: set[str] = set()
        self._promoted: dict[str, set[str]] = {}
        self._poisoned_by: BaseException | None = None
        self._journal_proof = journal_proof
        self._journal_write: str | None = None
        self._mutations = 0

    def _require_current(self) -> Store:
        """Liveness first, then ownership -- the order is the diagnostic.

        A store closed inside its own transaction body spends this object *and* closes
        the connection, so both checks would fire; reporting "spent" would name the
        symptom and hide the cause. `_require_live` names the cause.
        """
        store = self._store
        store._require_live()
        if self._spent:
            raise ProtocolError(
                "this transaction is spent; obtain a new one from Store.transaction()"
            )
        if store._active_transaction is not self:
            raise ProtocolError(
                "this transaction is not the store's current active transaction"
            )
        return store

    def _poison(self, cause: BaseException) -> None:
        """Record that a mutating method failed after SQLite may already have written.

        First cause wins: the one that broke the transaction explains it better than
        whatever the caller did next.
        """
        if self._poisoned_by is None:
            self._poisoned_by = cause

    def _require_not_poisoned(self) -> None:
        cause = self._poisoned_by
        if cause is not None:
            raise ProtocolError(
                "this transaction is poisoned: a write raised "
                f"{type(cause).__name__} and was caught inside the transaction block. "
                "SQLite rolls back the failing statement, not the transaction, so "
                "whatever ran before it is still there; committing would make a "
                "partial write durable"
            ) from cause

    @contextmanager
    def _mutating(self) -> Iterator[Store]:
        """Every public method of this class runs its work inside this.

        Two rules in one place instead of thirteen: the object is the store's current
        transaction, and a failure poisons what is left. Task 13 asserts every public
        method opens with it, so the rule is checked rather than remembered.
        """
        store = self._require_current()
        self._mutations += 1
        try:
            yield store
        except BaseException as caught:
            self._poison(caught)
            raise

    def _spend(self) -> None:
        self._spent = True

    def _run_barrier(self) -> _JournalProof | None:
        store = self._require_current()
        connection = store._connection
        proof = self._journal_proof
        if (
            proof is not None
            and self._mutations == 1
            and self._journal_write == proof.txid
            and proof.connection is connection
            and connection.total_changes == proof.total_changes + 1
            and _schema_versions(connection) == proof.schema_versions
        ):
            # The checked schema and one-row journal update preserve the prior findings.
            store._require_live()
            return replace(proof, total_changes=connection.total_changes)
        for txid in sorted(self._touched):
            store._require_live()
            findings = coherence_findings(store._connection, txid)
            if findings:
                raise ProtocolError(
                    f"the record for txid {txid!r} would not be coherent: "
                    + "; ".join(findings)
                )
        for txid, promoted in sorted(self._promoted.items()):
            with translated("reading a promoted blob's record before commit"):
                row = store._connection.execute(SELECT_RECORD, (txid,)).fetchone()
            referenced = (
                set()
                if row is None
                else {
                    digest
                    for digest, _byte_len in referenced_digests(from_canonical_json(row[0]))
                }
            )
            unreferenced = sorted(promoted - referenced)
            if unreferenced:
                raise ProtocolError(
                    f"this transaction promoted digests the record for txid {txid!r} "
                    "does not reference: "
                    + ", ".join(unreferenced)
                    + ". A committed blob row with no reference is invisible to both "
                    "reclaimers and would be stranded permanently"
                )

        if len(self._touched) == 1:
            return _seed_journal_proof(connection, next(iter(self._touched)))
        return None

    def promote_staging(
        self, workspace: Workspace, manifest: tuple[StagedBlob, ...]
    ) -> None:
        with self._mutating() as store:
            from atoms.store.blobs import promote_staging

            promote_staging(store, workspace, manifest)
            self._touched.add(workspace.txid)
            self._promoted.setdefault(workspace.txid, set()).update(
                entry.digest for entry in manifest
            )

    def insert_record(
        self, txid: str, spec: TransactionSpec, *, approval_evidence: str
    ) -> None:
        with self._mutating() as store:
            require_identifier("txid", txid)
            if type(spec) is not TransactionSpec:
                raise ProtocolError(
                    f"spec must be exactly TransactionSpec, got {type(spec).__name__}"
                )
            with translated("inserting a transaction record"):
                store._connection.execute(
                    INSERT_RECORD,
                    (
                        txid,
                        canonical_json(spec),
                        TransactionState.PREPARED.value,
                        CommitDecision.UNCOMMITTED.value,
                        require_text("approval_evidence", approval_evidence),
                    ),
                )
            for effect in spec.effects:
                with translated("inserting an effect row"):
                    store._connection.execute(
                        INSERT_EFFECT,
                        (txid, effect.effect_id, variant_of(effect).value,
                         JournalState.PENDING.value),
                    )
            self._touched.add(txid)

    def _set_column(self, statement: str, txid: str, value: object) -> None:
        with self._mutating() as store:
            require_identifier("txid", txid)
            with translated("updating a record"):
                cursor = store._connection.execute(statement, (value, txid))
            if cursor.rowcount != 1:
                raise ProtocolError(
                    f"no transaction_record row for txid {txid!r}"
                )
            self._touched.add(txid)

    def set_transaction_state(self, txid: str, state: TransactionState) -> None:
        with self._mutating():
            self._set_column(
                UPDATE_STATE, txid, require_member("state", state, TransactionState)
            )

    def set_commit_decision(self, txid: str, decision: CommitDecision) -> None:
        with self._mutating():
            self._set_column(
                UPDATE_COMMITTED, txid, require_member("decision", decision, CommitDecision)
            )

    def set_rollback_result(self, txid: str, result: RollbackResult) -> None:
        with self._mutating():
            self._set_column(
                UPDATE_ROLLBACK_RESULT, txid, require_member("result", result, RollbackResult)
            )

    def set_halt_diagnostic(self, txid: str, diagnostic: HaltDiagnostic) -> None:
        with self._mutating():
            if type(diagnostic) is not HaltDiagnostic:
                raise ProtocolError(
                    f"diagnostic must be exactly HaltDiagnostic, got "
                    f"{type(diagnostic).__name__}"
                )
            self._set_column(UPDATE_HALT_DIAGNOSTIC, txid, encode_diagnostic(diagnostic))

    def set_registration_digest(self, txid: str, digest: str) -> None:
        with self._mutating():
            self._set_column(
                UPDATE_REGISTRATION_DIGEST,
                txid,
                require_text("registration digest", digest),
            )

    def set_settlement_digest(self, txid: str, digest: str) -> None:
        with self._mutating():
            self._set_column(
                UPDATE_SETTLEMENT_DIGEST,
                txid,
                require_text("settlement digest", digest),
            )

    def set_assembly_halt(self, txid: str, halt: AssemblyHalt) -> None:
        with self._mutating() as store:
            if type(halt) is not AssemblyHalt:
                raise ProtocolError(
                    f"halt must be exactly AssemblyHalt, got {type(halt).__name__}"
                )
            require_identifier("txid", txid)
            with translated("reading an assembly halt's record binding"):
                row = store._connection.execute(
                    SELECT_APPROVAL_EVIDENCE, (txid,)
                ).fetchone()
            if row is None:
                raise ProtocolError(
                    f"no transaction_record row for txid {txid!r}"
                )
            require_assembly_halt_binding(txid, row[0], halt)
            self._set_column(UPDATE_ASSEMBLY_HALT, txid, encode_assembly_halt(halt))

    def set_journal_state(self, txid: str, effect_id: str, state: JournalState) -> None:
        with self._mutating() as store:
            require_identifier("txid", txid)
            require_identifier("effect_id", effect_id)
            value = require_member("state", state, JournalState)
            changes_before = store._connection.total_changes
            with translated("updating a journal state"):
                cursor = store._connection.execute(
                    UPDATE_JOURNAL_STATE, (value, txid, effect_id)
                )
            if cursor.rowcount != 1:
                raise ProtocolError(
                    f"no effect row for txid {txid!r} effect_id {effect_id!r}"
                )
            self._touched.add(txid)
            if store._connection.total_changes == changes_before + 1:
                self._journal_write = txid

    def insert_root_operation(
        self,
        operation_id: str,
        kind: str,
        request_json: str,
        request_hash: str,
    ) -> None:
        with self._mutating() as store:
            require_text("request_json", request_json)
            with translated("recording a root operation"):
                store._connection.execute(
                    INSERT_ROOT_OPERATION,
                    (operation_id, kind, request_json, request_hash),
                )

    def insert_root_lifecycle(
        self, state: str, machine_id: str, root_path: str, origin: str
    ) -> None:
        with self._mutating() as store:
            require_text("root_path", root_path)
            with translated("stamping the root lifecycle"):
                store._connection.execute(
                    INSERT_ROOT_LIFECYCLE,
                    (state, machine_id, root_path, origin),
                )

    def set_root_lifecycle_state(self, state: str) -> None:
        with self._mutating() as store:
            with translated("transitioning the root lifecycle"):
                cursor = store._connection.execute(
                    UPDATE_ROOT_LIFECYCLE_STATE, (state,)
                )
            if cursor.rowcount != 1:
                raise ProtocolError("no root lifecycle row to transition")

    def set_root_operation_phase(self, phase: str) -> None:
        with self._mutating() as store:
            with translated("advancing the root operation phase"):
                cursor = store._connection.execute(
                    UPDATE_ROOT_OPERATION_PHASE, (phase,)
                )
            if cursor.rowcount != 1:
                raise ProtocolError("no root operation row to advance")

    def set_root_operation_source_snapshot(self, source_snapshot_json: str) -> None:
        with self._mutating() as store:
            with translated("storing the source snapshot proof"):
                cursor = store._connection.execute(
                    UPDATE_ROOT_OPERATION_SOURCE_SNAPSHOT, (source_snapshot_json,)
                )
            if cursor.rowcount != 1:
                raise ProtocolError("no root operation row for the snapshot proof")

    def set_root_operation_tree_proof(
        self, destination_snapshot_json: str, genesis_digest: str | None
    ) -> None:
        with self._mutating() as store:
            with translated("storing the tree-durable proof"):
                cursor = store._connection.execute(
                    UPDATE_ROOT_OPERATION_TREE_PROOF,
                    (destination_snapshot_json, genesis_digest),
                )
            if cursor.rowcount != 1:
                raise ProtocolError("no root operation row for the tree proof")

    def set_active(self, txid: str | None) -> None:
        with self._mutating() as store:
            if txid is None:
                with translated("clearing the active transaction"):
                    store._connection.execute(DELETE_ACTIVE)
                return
            require_identifier("txid", txid)
            with translated("setting the active transaction"):
                store._connection.execute(INSERT_ACTIVE, (txid,))
            self._touched.add(txid)


class Store:
    """The durable metadata store as a mechanism.

    Owns the connection and closes it in close(). Borrows the binding's metadata_root
    descriptor and never closes it -- that stays the capability backend's.
    """

    __slots__ = (
        "_active_transaction",
        "_binding",
        "_closed",
        "_connection",
        "_journal_proof",
        "_workspaces",
    )

    def __init__(
        self,
        binding: ProjectBinding,
        connection: sqlite3.Connection,
        *,
        _construction_token: object | None = None,
    ) -> None:
        if _construction_token is not _STORE_TOKEN:
            raise TypeError("Store values are created only by open_store")
        self._binding = binding
        self._connection = connection
        self._closed = False
        self._active_transaction: _StoreTransaction | None = None
        self._journal_proof: _JournalProof | None = None
        self._workspaces: set[Workspace] = set()

    def _require_live(self) -> None:
        if self._closed:
            raise ProtocolError("this Store is closed")
        gate(self._binding)

    def _require_no_transaction(self) -> None:
        if self._active_transaction is not None:
            raise ProtocolError(
                "a write transaction is already open on this store; each lease step "
                "uses one barrier, and a nested BEGIN would mean two callers each "
                "believe they own the boundary"
            )

    @contextmanager
    def _read_transaction(self) -> Iterator[sqlite3.Connection]:
        self._require_live()
        if self._active_transaction is not None:
            raise ProtocolError(
                "a public read while this store owns a write transaction would report as "
                "durable a row a rollback erases"
            )
        with translated("beginning a read"):
            self._connection.execute(_BEGIN_DEFERRED)
        try:
            yield self._connection
            with translated("ending a read"):
                self._connection.execute(_ROLLBACK)
        except BaseException:
            _rollback_quietly(self._connection)
            raise

    def read_record(self, txid: str) -> StoredRecord | None:
        require_identifier("txid", txid)
        with self._read_transaction() as connection:
            record = load_record(connection, txid)
        self._require_live()
        return record

    def read_active(self) -> StoredRecord | None:
        with self._read_transaction() as connection:
            with translated("reading the active transaction"):
                row = connection.execute(SELECT_ACTIVE).fetchone()
            record = None if row is None else load_record(connection, row[0])
        self._require_live()
        return record

    def read_root_lifecycle(self) -> RootLifecycleRow | None:
        with self._read_transaction() as connection:
            row = load_root_lifecycle(connection)
        self._require_live()
        return row

    def read_root_operation(self) -> RootOperationRow | None:
        with self._read_transaction() as connection:
            row = load_root_operation(connection)
        self._require_live()
        return row

    @contextmanager
    def transaction(self) -> Iterator[_StoreTransaction]:
        proof, self._journal_proof = self._journal_proof, None
        self._require_live()
        self._require_no_transaction()
        with translated("beginning a transaction"):
            self._connection.execute(_BEGIN_IMMEDIATE)
        txn = None
        try:
            if proof is not None and not proof.matches_start(self._connection):
                proof = None
            txn = _StoreTransaction(self, proof, _construction_token=_STORE_TOKEN)
            self._active_transaction = txn
            yield txn
            txn._require_not_poisoned()
            # Re-assert ownership *before* the barrier reads anything. A body that
            # called `store.close()` gets here with the connection already closed, and
            # without this the first thing to notice would be the COMMIT, raising
            # `sqlite3.ProgrammingError` -- which the specification says a caller must never have to
            # interpret. `_require_current` names the real condition instead.
            txn._require_current()
            successor = txn._run_barrier()
            gate(self._binding)
            with translated("committing"):
                self._connection.execute(_COMMIT)
            # Another writer can commit as soon as the lock is released. Publish the
            # in-lock sample so the next BEGIN can detect that intervening commit.
            self._journal_proof = successor
        except BaseException:
            # A failed COMMIT is why the helper
            # tests state rather than this being an `else:` branch -- a failed COMMIT
            # leaves the transaction OPEN (measured: `in_transaction` is still true
            # afterwards and the next BEGIN IMMEDIATE raises "cannot start a
            # transaction within a transaction"), so a store that spent its transaction
            # object and cleared its slot on that path would refuse every later
            # transaction, reporting a caller error for a condition it created itself.
            _rollback_quietly(self._connection)
            raise
        finally:
            if txn is not None:
                txn._spend()
            self._active_transaction = None

    def close(self) -> None:
        """Idempotent, and exempt from the liveness gate.

        A store whose binding died must still be closable: gating close would strand the
        connection it holds, which is the opposite of what the gate is for.
        """
        if self._closed:
            return
        self._closed = True
        self._journal_proof = None
        txn = self._active_transaction
        if txn is not None:
            _rollback_quietly(self._connection)
            txn._spend()
            self._active_transaction = None
        for workspace in tuple(self._workspaces):
            workspace.close()
        self._connection.close()

    def create_workspace(self, txid: str) -> Workspace:
        return create_workspace(self, txid)

    def reopen_workspace(self, txid: str) -> Workspace:
        return reopen_workspace(self, txid)

    def list_workspaces(self) -> tuple[str, ...]:
        return list_workspaces(self)

    def remove_workspace(self, workspace: Workspace) -> None:
        remove_workspace(self, workspace)

    def open_blob(self, digest: str) -> int:
        from atoms.store.blobs import open_blob

        return open_blob(self, digest)

    def list_unindexed_blobs(self) -> tuple[str, ...]:
        from atoms.store.blobs import list_unindexed_blobs

        return list_unindexed_blobs(self)

    def remove_unindexed_blob(self, digest: str) -> None:
        from atoms.store.blobs import remove_unindexed_blob

        remove_unindexed_blob(self, digest)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def open_store(binding: ProjectBinding) -> Store:
    """Create the store if `atoms.db` is absent, otherwise reopen it."""
    require_platform(binding)
    try:
        os.stat(DATABASE_NAME, dir_fd=binding.metadata_root_fd, follow_symlinks=False)
    except FileNotFoundError:
        connection = create_store(binding)
    else:
        connection = open_database(binding)
    return Store(binding, connection, _construction_token=_STORE_TOKEN)
