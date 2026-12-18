"""Root lifecycle: fail-closed writer state, binding, serviceability grant, and v2 migration.

Contract: docs/protocol.md#root-lifecycle (approved at
`b1469f4`). Tier 1 covers the writer-state half — the grant carrier, the
host/root binding, the closed five-value union, and the writability gate in
front of every cooperative mutator. Tier 3 covers `grant_read_serviceability`
and `migrate_root_to_lifecycle_v3`. Copy and fork commands live in
`test_copy_fork_commands.py`.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from atoms.chain.errors import PendingUnresolved
from atoms.coordinator.commands import (
    LifecycleState,
    append_intent,
    read_lifecycle_state,
)
from atoms.core.errors import CapabilityUnavailable, PreconditionRefused
from atoms.fs.volume import DurabilityAllowlist
from tests.fixtures.coordinator.coordinator_support import _enable_commands, _register
from tests.fixtures.coordinator.lifecycle_support import (
    GENESIS,
    _cold_copy,
    _copy_targets,
    _cut,
    _grant,
    _replicate,
    _seed_source,
    _uncut,
)

_OTHER_MACHINE = "f" * 32


def _read_state(ingredients) -> LifecycleState:
    backend, project_root, metadata_root, storage = ingredients
    return read_lifecycle_state(backend, project_root, metadata_root, storage)


def _interrupt_before_grant(ingredients, monkeypatch) -> None:
    """Fabricate the recorded-operation/durable-genesis/no-grant window.

    The cut is the completion seam itself: everything before the final
    lifecycle/complete transaction has run for real — claim, stamp, baseline,
    genesis, tree proof — so the residue is exactly what a crash there leaves.
    """
    from atoms.coordinator import lifecycle

    real = lifecycle._complete_root_operation

    class Interrupted(BaseException):
        pass

    def cut(*args, **kwargs):
        raise Interrupted("cut before the grant")

    monkeypatch.setattr(lifecycle, "_complete_root_operation", cut)
    with pytest.raises(Interrupted):
        _register(ingredients, GENESIS, ())
    monkeypatch.setattr(lifecycle, "_complete_root_operation", real)


def _metadata_entries(metadata_root: str) -> dict[str, tuple[int, int, str]]:
    """Every entry under the metadata root with size, mtime, and content hash."""
    observed: dict[str, tuple[int, int, str]] = {}
    for directory, directories, files in os.walk(metadata_root):
        directories.sort()
        for name in sorted(files):
            full = Path(directory) / name
            info = full.lstat()
            observed[os.path.relpath(full, metadata_root)] = (
                info.st_size,
                info.st_mtime_ns,
                hashlib.sha256(full.read_bytes()).hexdigest(),
            )
    return observed


def test_fresh_register_root_reads_writable(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    digest = _register(ingredients, GENESIS, ())
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    assert _read_state(ingredients) is LifecycleState.WRITABLE


def test_interrupted_registration_matching_retry_grants(
    coordinator_on, monkeypatch
) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _interrupt_before_grant(ingredients, monkeypatch)
    assert _read_state(ingredients) is LifecycleState.READ_ONLY_UNSERVICEABLE

    digest = _register(ingredients, GENESIS, ())
    assert _read_state(ingredients) is LifecycleState.WRITABLE
    # The retry completed the recorded operation rather than re-minting: the
    # digest is the interrupted attempt's own durable genesis.
    assert digest == _register(ingredients, GENESIS, ())


def test_bare_reregistration_over_an_existing_genesis_never_grants(
    coordinator_on, monkeypatch
) -> None:
    import shutil

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _register(ingredients, GENESIS, ())
    _backend, _project_root, metadata_root, _storage = ingredients
    shutil.rmtree(metadata_root)

    assert _read_state(ingredients) is LifecycleState.METADATA_LESS
    with pytest.raises(
        PreconditionRefused, match="no local initialization operation"
    ):
        _register(ingredients, GENESIS, ())
    assert _read_state(ingredients) is LifecycleState.METADATA_LESS


def test_metadata_less_tree_reads_metadata_less(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    assert _read_state(ingredients) is LifecycleState.METADATA_LESS


def test_host_delta_reads_binding_mismatched(coordinator_on, monkeypatch) -> None:
    from atoms.coordinator import lifecycle

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _register(ingredients, GENESIS, ())
    monkeypatch.setattr(
        lifecycle, "_read_machine_identity", lambda: _OTHER_MACHINE
    )
    assert _read_state(ingredients) is LifecycleState.BINDING_MISMATCHED


def test_path_delta_reads_binding_mismatched(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _register(ingredients, GENESIS, ())
    backend, project_root, metadata_root, storage = ingredients
    moved = project_root + "-moved"
    os.rename(project_root, moved)
    assert (
        read_lifecycle_state(backend, moved, metadata_root, storage)
        is LifecycleState.BINDING_MISMATCHED
    )


def test_lifecycle_union_has_exactly_five_members() -> None:
    assert {member.value for member in LifecycleState} == {
        "writable",
        "read-only-serviceable",
        "read-only-unserviceable",
        "metadata-less",
        "binding-mismatched",
    }
    assert len(LifecycleState) == 5


def test_nonwritable_mutation_refuses_before_recovery(
    coordinator_on, monkeypatch
) -> None:
    from atoms.coordinator import root as root_module

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _interrupt_before_grant(ingredients, monkeypatch)

    recovery_calls: list[str] = []
    monkeypatch.setattr(
        root_module,
        "resolve",
        lambda *args, **kwargs: recovery_calls.append("resolve"),
    )
    monkeypatch.setattr(
        root_module,
        "reclaim_probe_survivors",
        lambda *args, **kwargs: recovery_calls.append("reclaim"),
    )
    backend, project_root, metadata_root, storage = ingredients
    with pytest.raises(
        PreconditionRefused,
        match="read-only-unserviceable.*does not grant writability",
    ):
        append_intent(backend, project_root, metadata_root, storage, b"intent")
    assert recovery_calls == []


def test_writable_pending_root_reaches_pending_unresolved(
    coordinator_on, monkeypatch
) -> None:
    from atoms.coordinator.commands import run_transaction
    from tests.coordinator.test_pending_gate import _unsettle
    from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of
    from tests.fixtures.coordinator.coordinator_support import AFTER, create_file_spec

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, GENESIS, ())
    run_transaction(
        backend,
        project_root,
        metadata_root,
        storage,
        create_file_spec(),
        DictPayloads({digest_of(AFTER): AFTER}),
    )
    _unsettle(project_root)

    assert _read_state(ingredients) is LifecycleState.WRITABLE
    # The lifecycle gate passes — the grant stands — and the refusal is the
    # chain's own, which is the ordering the gate-precedence rows rely on.
    with pytest.raises(PendingUnresolved):
        append_intent(backend, project_root, metadata_root, storage, b"intent")


def test_read_only_lifecycle_open_cannot_write_sqlite_or_sidecars(
    coordinator_on, monkeypatch
) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _register(ingredients, GENESIS, ())
    _backend, _project_root, metadata_root, _storage = ingredients

    before = _metadata_entries(metadata_root)
    assert "atoms.db-wal" not in before and "atoms.db-shm" not in before
    assert _read_state(ingredients) is LifecycleState.WRITABLE
    after = _metadata_entries(metadata_root)
    assert after == before


@pytest.mark.parametrize(
    "different_field, value",
    [
        ("kernel_identifier", "other-kernel"),
        ("backend_revision", "other-backend"),
        ("durability_features", ("incompat=0xdead",)),
    ],
)
def test_lifecycle_refusal_lists_observed_and_certified_tuples(
    coordinator_on, monkeypatch, different_field, value
) -> None:
    from atoms.coordinator import root

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _register(ingredients, GENESIS, ())
    assert _read_state(ingredients) is LifecycleState.WRITABLE
    (observed,) = root.CERTIFIED_ALLOWLIST.entries
    near_miss = replace(
        observed,
        configuration=replace(observed.configuration, **{different_field: value}),
        certification_ref="a/near-miss.json",
    )
    other = replace(near_miss, certification_ref="z/other.json")
    monkeypatch.setattr(
        root, "CERTIFIED_ALLOWLIST", DurabilityAllowlist(frozenset({other, near_miss}))
    )

    _, _, metadata_root, _ = ingredients
    before = _metadata_entries(metadata_root)
    with pytest.raises(CapabilityUnavailable) as caught:
        _read_state(ingredients)
    assert _metadata_entries(metadata_root) == before
    message = str(caught.value)
    assert f"{different_field}={getattr(observed.configuration, different_field)!r}" in message
    assert f"{different_field}={value!r}" in message
    assert message.index("a/near-miss.json") < message.index("z/other.json")
    assert "obtain and review crash-certification evidence" in message


def test_v2_store_reads_read_only_unserviceable(coordinator_on, monkeypatch) -> None:
    """An exact pre-lifecycle store: bookkeeping exists, but no grant does."""
    from tests.fixtures.coordinator.lifecycle_support import fabricate_v2_store

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _backend, _project_root, metadata_root, _storage = ingredients
    fabricate_v2_store(metadata_root)
    assert _read_state(ingredients) is LifecycleState.READ_ONLY_UNSERVICEABLE


def test_normal_store_open_refuses_v2_and_names_the_migration(
    coordinator_on, monkeypatch
) -> None:
    from tests.fixtures.coordinator.lifecycle_support import fabricate_v2_store

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    fabricate_v2_store(metadata_root)
    with pytest.raises(
        PreconditionRefused, match="migrate_root_to_lifecycle_v3"
    ):
        _register(ingredients, GENESIS, ())
    # The mutator gate refuses first, in the gate's own words: a v2 store
    # holds bookkeeping but no grant.
    with pytest.raises(
        PreconditionRefused, match="read-only-unserviceable.*does not grant"
    ):
        append_intent(backend, project_root, metadata_root, storage, b"intent")


def test_operation_row_without_lifecycle_row_is_invalid(
    coordinator_on, monkeypatch
) -> None:
    """The atomic pair, broken by hand: a raw write, never a cooperative state."""
    from atoms.store.errors import MetadataStoreInvalid
    from tests.fixtures.coordinator.lifecycle_support import fabricate_current_store

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    _backend, _project_root, metadata_root, _storage = ingredients
    database = fabricate_current_store(metadata_root)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO root_operation (singleton, operation_id, kind, phase,"
            " request_json, request_hash) VALUES (0, ?, 'register', 'recorded',"
            " '{}', ?)",
            ("a" * 32, "b" * 64),
        )
    with pytest.raises(MetadataStoreInvalid):
        _read_state(ingredients)



# --- Tier 3: serviceability grant and the v2 migration ---


def test_grant_refuses_a_writable_root(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    with pytest.raises(PreconditionRefused, match="writable"):
        _grant(backend, project_root, metadata_root, storage)


def test_grant_refuses_a_binding_mismatched_root(coordinator_on, monkeypatch) -> None:
    from atoms.coordinator import lifecycle

    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _copy_targets(ingredients, "grantbind")
    _replicate(ingredients, dest_root, dest_metadata)
    monkeypatch.setattr(lifecycle, "_read_machine_identity", lambda: _OTHER_MACHINE)
    with pytest.raises(PreconditionRefused, match="mismatch"):
        _grant(backend, dest_root, dest_metadata, storage)


def test_grant_refuses_a_root_claim_residue(coordinator_on, monkeypatch) -> None:
    import shutil

    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _cold_copy(ingredients, monkeypatch, "grantclaim")
    # A raw copy taken before claim removal carries the reserved leaf.
    (Path(dest_root) / ".#~root-claim").write_bytes(b"{}")
    with pytest.raises(PreconditionRefused, match="claim|residue"):
        _grant(backend, dest_root, dest_metadata, storage)
    shutil.rmtree(dest_metadata, ignore_errors=True)


def test_grant_refuses_a_chain_staging_survivor(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _cold_copy(ingredients, monkeypatch, "grantstage")
    (Path(dest_root) / ".#~chain" / ".#~stage").write_bytes(b"staged bytes")
    with pytest.raises(PreconditionRefused, match="staging|survivor"):
        _grant(backend, dest_root, dest_metadata, storage)


def test_grant_refuses_an_incomplete_operation(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _copy_targets(ingredients, "grantincomplete")
    cut = _cut(monkeypatch, "_copy_tree")
    with pytest.raises(cut):
        _replicate(ingredients, dest_root, dest_metadata)
    _uncut(monkeypatch, "_copy_tree")
    with pytest.raises(PreconditionRefused, match="incomplete|operation"):
        _grant(backend, dest_root, dest_metadata, storage)


def test_grant_refuses_exact_v2(coordinator_on, monkeypatch) -> None:
    from tests.fixtures.coordinator.lifecycle_support import fabricate_v2_store

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    fabricate_v2_store(metadata_root)
    with pytest.raises(PreconditionRefused, match="version 2|v2|migrate"):
        _grant(backend, project_root, metadata_root, storage)


def test_grant_creates_bookkeeping_for_a_metadata_less_root(
    coordinator_on, monkeypatch
) -> None:
    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _cold_copy(ingredients, monkeypatch, "grantcold")
    assert (
        read_lifecycle_state(backend, dest_root, dest_metadata, storage)
        is LifecycleState.METADATA_LESS
    )
    _grant(backend, dest_root, dest_metadata, storage)
    assert (
        read_lifecycle_state(backend, dest_root, dest_metadata, storage)
        is LifecycleState.READ_ONLY_SERVICEABLE
    )


def test_grant_is_idempotent_on_read_only_serviceable(
    coordinator_on, monkeypatch
) -> None:
    from atoms.fs import binding as binding_module
    from atoms.store import connection as connection_module

    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, _project_root, _metadata_root, storage = ingredients
    dest_root, dest_metadata = _cold_copy(ingredients, monkeypatch, "grantidem")
    _grant(backend, dest_root, dest_metadata, storage)

    def trapped(*args, **kwargs):
        raise AssertionError("the already-serviceable grant took a writable path")

    monkeypatch.setattr(binding_module, "bind_project_volume", trapped)
    monkeypatch.setattr(connection_module, "open_store", trapped)
    from atoms.coordinator import root as root_module

    monkeypatch.setattr(root_module, "bind_project_volume", trapped)
    monkeypatch.setattr(root_module, "open_store", trapped)
    monkeypatch.setattr(root_module, "reclaim_probe_survivors", trapped)
    monkeypatch.setattr(root_module, "resolve", trapped)

    before = _metadata_entries(dest_metadata)
    _grant(backend, dest_root, dest_metadata, storage)
    assert _metadata_entries(dest_metadata) == before
    assert (
        read_lifecycle_state(backend, dest_root, dest_metadata, storage)
        is LifecycleState.READ_ONLY_SERVICEABLE
    )


def _migrate(backend, root: str, metadata_root: str, storage) -> None:
    from atoms.coordinator.commands import migrate_root_to_lifecycle_v3

    migrate_root_to_lifecycle_v3(backend, root, metadata_root, storage)


def _fabricated_v2_vintage(ingredients, monkeypatch) -> None:
    """A pre-lifecycle vintage: a registered chain beside an exact v2 store.

    Fabricated by registering under the current engine, then rewriting the
    carrier back to the frozen v2 shape with raw sqlite — the only writer a
    pre-lifecycle store could have had is not this build.
    """
    import shutil

    from tests.fixtures.coordinator.lifecycle_support import fabricate_v2_store

    _seed_source(ingredients, monkeypatch)
    _backend, _project_root, metadata_root, _storage = ingredients
    shutil.rmtree(metadata_root)
    fabricate_v2_store(metadata_root)
    Path(metadata_root, "lock").touch(mode=0o600)


def test_migration_authorized_success_grants_with_a_fresh_binding(
    coordinator_on, monkeypatch
) -> None:
    ingredients = coordinator_on()
    _fabricated_v2_vintage(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    assert (
        read_lifecycle_state(backend, project_root, metadata_root, storage)
        is LifecycleState.READ_ONLY_UNSERVICEABLE
    )
    _migrate(backend, project_root, metadata_root, storage)
    assert (
        read_lifecycle_state(backend, project_root, metadata_root, storage)
        is LifecycleState.WRITABLE
    )
    with sqlite3.connect(Path(metadata_root) / "atoms.db") as connection:
        origin, machine_id = connection.execute(
            "SELECT origin, machine_id FROM root_lifecycle"
        ).fetchone()
    assert origin == "migration-v2"
    assert len(machine_id) == 32
    # A no-write exact retry of the matching migration origin succeeds.
    _migrate(backend, project_root, metadata_root, storage)


def test_migration_refuses_a_metadata_less_root(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    with pytest.raises(PreconditionRefused, match="metadata"):
        _migrate(backend, project_root, metadata_root, storage)


def test_migration_refuses_a_binding_mismatch(coordinator_on, monkeypatch) -> None:
    from atoms.coordinator import lifecycle

    ingredients = coordinator_on()
    _seed_source(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    monkeypatch.setattr(lifecycle, "_read_machine_identity", lambda: _OTHER_MACHINE)
    with pytest.raises(PreconditionRefused, match="mismatch"):
        _migrate(backend, project_root, metadata_root, storage)


def _insert_rollback(connection, journal, *, active=True):
    from atoms.core.canonical import canonical_json
    from tests.fixtures.store.store_support import APPROVAL_EVIDENCE, one_effect_spec

    connection.execute(
        "INSERT INTO transaction_record "
        "(txid, spec_json, state, committed, registration_digest, approval_evidence) "
        "VALUES ('t', ?, 'rolling_back', 'uncommitted', ?, ?)",
        (canonical_json(one_effect_spec()), "c" * 64, APPROVAL_EVIDENCE),
    )
    connection.execute("INSERT INTO effect VALUES ('t', 'e1', 'create_directory', ?)", (journal,))
    if active:
        connection.execute("INSERT INTO active VALUES (0, 't')")


@pytest.mark.parametrize("journal", ["undo_started", "undone"])
def test_v2_migration_preserves_ambiguous_evidence(coordinator_on, monkeypatch, journal):
    ingredients = coordinator_on()
    _fabricated_v2_vintage(ingredients, monkeypatch)
    metadata = ingredients[2]
    with closing(sqlite3.connect(Path(metadata, "atoms.db"))) as db, db:
        _insert_rollback(db, journal)
    before = _metadata_entries(metadata)
    with pytest.raises(PreconditionRefused, match="inspection"):
        _migrate(*ingredients)
    assert _metadata_entries(metadata) == before


@pytest.mark.parametrize("damage", ["missing-effect", "orphan", "catalog", "evidence"])
def test_v2_migration_rejects_damage_before_ambiguity(coordinator_on, monkeypatch, damage):
    from atoms.store.errors import MetadataStoreInvalid

    ingredients = coordinator_on()
    _fabricated_v2_vintage(ingredients, monkeypatch)
    metadata = ingredients[2]
    with closing(sqlite3.connect(Path(metadata, "atoms.db"))) as db, db:
        _insert_rollback(db, "undone")
        if damage == "missing-effect":
            db.execute("DELETE FROM effect")
        elif damage == "orphan":
            db.execute("INSERT INTO effect VALUES ('missing','e2','create_directory','pending')")
        elif damage == "catalog":
            db.execute("CREATE TABLE extra(x)")
        else:
            db.execute("DROP TRIGGER trg_evidence_write_once")
            db.execute("UPDATE transaction_record SET approval_evidence = '{}'")
            from atoms.store.schema import V2_SCHEMA_STATEMENTS

            db.execute(next(
                sql for sql in V2_SCHEMA_STATEMENTS
                if sql.startswith("CREATE TRIGGER trg_evidence_write_once")
            ))
    before = _metadata_entries(metadata)
    with pytest.raises(MetadataStoreInvalid):
        _migrate(*ingredients)
    assert _metadata_entries(metadata) == before


@pytest.mark.parametrize("version", [2, 3])
def test_migration_admission_distinguishes_history_from_active(version):
    from atoms.coordinator import lifecycle
    from atoms.store import schema

    statements = schema.V2_SCHEMA_STATEMENTS if version == 2 else schema.V3_SCHEMA_STATEMENTS
    with closing(sqlite3.connect(":memory:")) as db:
        for statement in statements:
            db.execute(statement)
        db.execute(f"PRAGMA application_id = {schema.APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {version}")
        if version == 3:
            db.execute(
                "INSERT INTO root_lifecycle VALUES (0, 'writable', ?, '/project', 'migration-v2')",
                ("a" * 32,),
            )
        _insert_rollback(db, "undone", active=False)
        lifecycle._validate_migration_source(db, version)
        db.execute("INSERT INTO active VALUES (0, 't')")
        with pytest.raises(PreconditionRefused, match="inspection"):
            lifecycle._validate_migration_source(db, version)
        db.execute("UPDATE effect SET journal_state='pending'")
        lifecycle._validate_migration_source(db, version)


def _v3(ingredients, monkeypatch, *, grant=True):
    from atoms.coordinator import lifecycle
    from tests.fixtures.coordinator.lifecycle_support import fabricate_v3_store

    _enable_commands(ingredients, monkeypatch)
    _, root, metadata, _ = ingredients
    path = fabricate_v3_store(metadata)
    Path(metadata, "lock").touch(mode=0o600)
    if grant:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "INSERT INTO root_lifecycle VALUES (0, 'writable', ?, ?, 'migration-v2')",
                (lifecycle._read_machine_identity(), os.path.realpath(root)),
            )
    return path


@pytest.mark.parametrize("operation", ["read_lifecycle_state", "inspect_chain", "read_path_state",
                                        "migrate_root_to_lifecycle_v3", "open"])
def test_v3_requires_explicit_upgrade(coordinator_on, monkeypatch, operation):
    from atoms.coordinator import commands
    from atoms.store.connection import classify
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    path = _v3(args, monkeypatch)
    before = _metadata_entries(args[2])
    with pytest.raises(MetadataStoreInvalid, match="migrate_root_to_store_v4"):
        if operation == "open":
            with closing(sqlite3.connect(f"file:{path}?immutable=1", uri=True)) as db:
                classify(db)
        elif operation == "read_path_state":
            commands.read_path_state(*args, path="x")
        else:
            getattr(commands, operation)(*args)
    assert _metadata_entries(args[2]) == before


def _upgrade(*args):
    from atoms.coordinator.commands import migrate_root_to_store_v4

    migrate_root_to_store_v4(*args)


def _vintage(args, monkeypatch, version):
    if version == 3:
        return _v3(args, monkeypatch)
    _fabricated_v2_vintage(args, monkeypatch)
    return Path(args[2], "atoms.db")


def _insert_history(db, projected="pending"):
    from atoms.core.canonical import canonical_json
    from atoms.core.recovery import EffectJournalState, JournalState
    from atoms.store.records import encode_diagnostic
    from tests.fixtures.store.store_support import (
        APPROVAL_EVIDENCE,
        matching_diagnostic,
        one_effect_spec,
    )

    diagnostic = replace(
        matching_diagnostic("e1"),
        projected_journals=(EffectJournalState("e1", JournalState(projected)),),
    )
    db.execute(
        "INSERT INTO transaction_record "
        "(txid,spec_json,state,committed,registration_digest,approval_evidence,halt_diagnostic) "
        "VALUES ('history',?,'halted','uncommitted',?,?,?)",
        (canonical_json(one_effect_spec()), "d" * 64, APPROVAL_EVIDENCE, encode_diagnostic(diagnostic)),
    )
    db.execute("INSERT INTO effect VALUES ('history','e1','create_directory','pending')")


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("label", ["preserving", "preserved"])
@pytest.mark.parametrize("ambiguous", [False, True])
def test_historical_projected_marker_is_damage(coordinator_on, monkeypatch, version, label, ambiguous):
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    path = _vintage(args, monkeypatch, version)
    with closing(sqlite3.connect(path)) as db, db:
        _insert_history(db, label)
        if ambiguous:
            _insert_rollback(db, "undone")
    before = _metadata_entries(args[2])
    with pytest.raises(MetadataStoreInvalid, match="historical journal"):
        (_migrate if version == 2 else _upgrade)(*args)
    assert _metadata_entries(args[2]) == before


@pytest.mark.parametrize("shape", ["zero-byte", "empty-wal"])
def test_upgrade_rejects_pre_stamp_database_without_writing(coordinator_on, monkeypatch, shape):
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    _enable_commands(args, monkeypatch)
    path = Path(args[2], "atoms.db")
    if shape == "zero-byte":
        path.touch()
    else:
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    before = _metadata_entries(args[2])
    assert _read_state(args) is LifecycleState.METADATA_LESS
    with pytest.raises(MetadataStoreInvalid):
        _upgrade(*args)
    assert _metadata_entries(args[2]) == before


@pytest.mark.parametrize("case", [
    "absent", "empty", "lock", "no-lock", "v2", "no-grant", "host", "path",
    "foreign", "catalog", "wal", "journal", "uncertified", "undo_started", "undone",
    "delete-mode", "incomplete-pair",
])
def test_upgrade_refusal_is_read_only(coordinator_on, monkeypatch, case):
    from atoms.coordinator import lifecycle, root
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    metadata = Path(args[2])
    error, message = PreconditionRefused, None
    if case == "v2":
        _vintage(args, monkeypatch, 2)
        message = "migrate_root_to_lifecycle_v3"
    elif case in {"absent", "empty", "lock"}:
        _enable_commands(args, monkeypatch)
        if case != "lock":
            (metadata / "lock").unlink()
        if case == "absent":
            metadata.rmdir()
    else:
        path = _v3(args, monkeypatch, grant=case not in {"no-grant", "incomplete-pair"})
        if case == "no-lock":
            (metadata / "lock").unlink()
            error = MetadataStoreInvalid
        elif case == "host":
            monkeypatch.setattr(lifecycle, "_read_machine_identity", lambda: "f" * 32)
        elif case == "path":
            args = (args[0], coordinator_on()[1], *args[2:])
        elif case == "uncertified":
            monkeypatch.setattr(root, "CERTIFIED_ALLOWLIST", DurabilityAllowlist(frozenset()))
            error = CapabilityUnavailable
        elif case in {"journal", "wal"}:
            Path(f"{path}-{case}").write_bytes(b"unsafe")
            error = MetadataStoreInvalid
        elif case in {"undo_started", "undone"}:
            with closing(sqlite3.connect(path)) as db, db:
                _insert_rollback(db, case)
            message = "inspection"
        elif case != "no-grant":
            error = MetadataStoreInvalid
            with closing(sqlite3.connect(path)) as db, db:
                db.execute({
                    "foreign": "PRAGMA application_id = 17",
                    "catalog": "CREATE TABLE stray(x)",
                    "delete-mode": "PRAGMA journal_mode = DELETE",
                    "incomplete-pair": "INSERT INTO root_operation VALUES "
                    "(0,'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','register','recorded',"
                    "'{}','" + hashlib.sha256(b"{}").hexdigest() + "',NULL,NULL,NULL)",
                }[case])
    before = _metadata_entries(str(metadata))
    with pytest.raises(error, match=message):
        _upgrade(*args)
    assert metadata.exists() == (case != "absent")
    assert _metadata_entries(str(metadata)) == before


def _logical(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("PRAGMA user_version").fetchone()[0], tuple(db.iterdump())


@pytest.mark.parametrize("version", [2, 3])
def test_migration_is_atomic_at_every_catalog_cut(coordinator_on, monkeypatch, version):
    from atoms.coordinator import lifecycle
    from atoms.store.connection import classify

    args = coordinator_on()
    path = _vintage(args, monkeypatch, version)
    migrate = _migrate if version == 2 else _upgrade
    with closing(sqlite3.connect(path)) as db, db:
        _insert_history(db)
        _insert_rollback(db, "done")
    original = path.read_bytes()
    before = _logical(path)
    tree = _metadata_entries(args[1])
    real = lifecycle._execute_migration_statement
    trace = []

    def recording(db, sql, *params):
        trace.append(sql)
        return real(db, sql, *params)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_execute_migration_statement", recording)
        migrate(*args)
    assert trace[-1] == "COMMIT"
    assert any(sql.startswith("INSERT INTO effect") for sql in trace)
    assert sum("EXCEPT" in sql for sql in trace) == 2
    upgraded = _logical(path)
    assert upgraded[0] == 4
    with closing(sqlite3.connect(path)) as db:
        classify(db)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    for table in ("effect", "transaction_record", "active", "root_operation", "root_lifecycle"):
        if version == 2 and table.startswith("root_"):
            continue
        def inserts(snapshot, table=table):
            return [s for s in snapshot[1] if s.startswith(f'INSERT INTO "{table}"')]
        assert inserts(before) == inserts(upgraded)

    class Cut(BaseException):
        pass

    for index in range(len(trace)):
        path.write_bytes(original)
        seen = []

        def cutting(db, sql, *params, index=index, seen=seen):
            if len(seen) == index:
                raise Cut
            seen.append(sql)
            return real(db, sql, *params)

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "_execute_migration_statement", cutting)
            with pytest.raises(Cut):
                migrate(*args)
        assert _logical(path) == before
        assert _metadata_entries(args[1]) == tree
        migrate(*args)
        assert _logical(path) == upgraded
    after = _metadata_entries(args[2])
    monkeypatch.setattr(lifecycle, "_open_writable_store", lambda *_: pytest.fail("retry wrote"))
    migrate(*args)
    assert _metadata_entries(args[2]) == after
    assert _metadata_entries(args[1]) == tree


@pytest.mark.parametrize("incomplete", [False, True])
def test_upgrade_never_grants_or_completes(coordinator_on, monkeypatch, incomplete):
    from atoms.coordinator import lifecycle

    args = coordinator_on()
    path = _v3(args, monkeypatch, grant=False)
    with closing(sqlite3.connect(path)) as db, db:
        if incomplete:
            db.execute(
                "INSERT INTO root_operation VALUES (0,?,'register','recorded','{}',?,NULL,NULL,NULL)",
                ("a" * 32, hashlib.sha256(b"{}").hexdigest()),
            )
            state, origin = "read-only-unserviceable", "register"
        else:
            state, origin = "read-only-serviceable", "read-serviceability"
        db.execute("INSERT INTO root_lifecycle VALUES (0,?,?,?,?)",
                   (state, lifecycle._read_machine_identity(), os.path.realpath(args[1]), origin))
    before = _logical(path)
    _upgrade(*args)
    assert _read_state(args).value == state
    assert [s for s in before[1] if s.startswith("INSERT")] == [
        s for s in _logical(path)[1] if s.startswith("INSERT")
    ]
    _upgrade(*args)


@pytest.mark.parametrize("change", ["remove", "replace", "new-rollback"])
def test_upgrade_rechecks_before_ddl(coordinator_on, monkeypatch, change):
    from atoms.coordinator import lifecycle
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    path = _v3(args, monkeypatch)
    real = lifecycle._open_writable_store

    def changed(metadata):
        if change == "new-rollback":
            with closing(sqlite3.connect(path)) as db, db:
                _insert_rollback(db, "undone")
        else:
            saved = path.rename(path.with_suffix(".saved"))
            if change == "replace":
                path.write_bytes(saved.read_bytes())
        return real(metadata)

    monkeypatch.setattr(lifecycle, "_open_writable_store", changed)
    with pytest.raises(PreconditionRefused if change == "new-rollback" else MetadataStoreInvalid):
        _upgrade(*args)
    if change == "remove":
        assert not path.exists()
    else:
        assert _logical(path)[0] == 3


@pytest.mark.parametrize("version", [2, 3])
def test_migration_pins_unlinked_source_through_writer_open(coordinator_on, monkeypatch, version):
    from atoms.coordinator import lifecycle
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    path = _vintage(args, monkeypatch, version)
    real = lifecycle._open_writable_store
    original = path.stat()

    def replace_unlinked(metadata):
        contents = path.read_bytes()
        path.unlink()
        path.write_bytes(contents)
        with closing(sqlite3.connect(path)) as db, db:
            _insert_rollback(db, "done")
        return real(metadata)

    monkeypatch.setattr(lifecycle, "_open_writable_store", replace_unlinked)
    with pytest.raises(MetadataStoreInvalid, match="replaced"):
        (_migrate if version == 2 else _upgrade)(*args)
    assert not os.path.samestat(original, path.stat())
    assert _logical(path)[0] == version


@pytest.mark.parametrize("version", [2, 3])
def test_migration_retry_requires_wal_without_writing(coordinator_on, monkeypatch, version):
    from atoms.coordinator import lifecycle
    from atoms.store.errors import MetadataStoreInvalid

    args = coordinator_on()
    path = _vintage(args, monkeypatch, version)
    migrate = _migrate if version == 2 else _upgrade
    migrate(*args)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    before = _metadata_entries(args[2])
    monkeypatch.setattr(lifecycle, "_open_writable_store", lambda *_: pytest.fail("retry wrote"))
    with pytest.raises(MetadataStoreInvalid, match="WAL"):
        migrate(*args)
    assert _metadata_entries(args[2]) == before
