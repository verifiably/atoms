"""Forward-spine failure boundaries."""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from atoms.chain.errors import ChainStateInvalid
from atoms.chain.model import ChainOutcome, SettledEntry, decode_entry
from atoms.coordinator.commands import run_transaction
from atoms.core.errors import PreconditionRefused
from atoms.core.recovery import TransactionState
from atoms.store.errors import MetadataStoreInvalid
from tests.coordinator.test_coordinator_commands import _durable_entries
from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of
from tests.fixtures.coordinator.coordinator_support import (
    AFTER,
    _enable_commands,
    _register,
    create_file_spec,
)


def _record(metadata_root: str):
    with sqlite3.connect(Path(metadata_root) / "atoms.db") as connection:
        return connection.execute(
            "SELECT state, registration_digest, settlement_digest FROM transaction_record"
        ).fetchone()


def test_full_checks_are_constant_across_batch_sizes(coordinator_on, monkeypatch) -> None:
    from atoms.core.effects import CreateFileNoClobber
    from atoms.core.spec import build_spec
    from atoms.store import connection as store_connection
    from atoms.store import records
    from tests.fixtures.coordinator.coordinator_support import ABSENT, POST

    events = []
    connect = store_connection._connect
    full_check = records.coherence_findings

    class TracedConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, statement, *parameters):
            cursor = self.connection.execute(statement, *parameters)
            if statement == records.UPDATE_JOURNAL_STATE:
                state, _, effect_id = parameters[0]
                events.append(("journal", (effect_id, state)))
            elif statement == "COMMIT":
                events.append(("commit", None))
            return cursor

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def check(location):
        def traced(connection, txid):
            events.append((location, txid))
            return full_check(connection, txid)

        return traced

    monkeypatch.setattr(
        store_connection, "_connect", lambda binding: TracedConnection(connect(binding))
    )
    monkeypatch.setattr(store_connection, "coherence_findings", check("write"))
    monkeypatch.setattr(records, "coherence_findings", check("read"))
    counts = []
    journal_full_checks = []
    for size in (2, 8):
        ingredients = coordinator_on()
        _enable_commands(ingredients, monkeypatch)
        backend, project_root, metadata_root, storage = ingredients
        (Path(project_root) / "d").mkdir()
        _register(ingredients, b"root", ())
        effects = [
            CreateFileNoClobber(effect_id=f"e{i}", path=f"d/{i}.txt", post=POST)
            for i in range(size)
        ]
        spec = build_spec(
            consumer_tag="test",
            intent_digest="sha256:" + "7" * 64,
            initial_surface={effect.path: ABSENT for effect in effects},
            final_surface={effect.path: POST for effect in effects},
            effects=effects,
        )

        events.clear()
        outcome = run_transaction(
            backend, project_root, metadata_root, storage, spec,
            DictPayloads({digest_of(AFTER): AFTER}),
        )

        assert outcome.outcome is ChainOutcome.COMMITTED
        assert _record(metadata_root) == (
            TransactionState.COMMITTED.value, outcome.registration, outcome.settlement
        )
        assert all((Path(project_root) / effect.path).read_bytes() == AFTER for effect in effects)
        committed_steps = []
        pending = []
        for event in events:
            if event[0] != "commit":
                pending.append(event)
                continue
            journals = [value for kind, value in pending if kind == "journal"]
            if journals:
                (step,) = journals
                committed_steps.append(step)
                journal_full_checks.extend(
                    step for kind, _ in pending if kind in ("write", "read")
                )
            pending.clear()
        assert committed_steps == [
            (f"e{i}", state) for i in range(size) for state in ("started", "done")
        ]
        counts.append(tuple(sum(kind == location for kind, _ in events)
                            for location in ("write", "read")))
        assert all(counts[-1])

    assert journal_full_checks == []
    assert counts[0] == counts[1]


def test_large_registrations_decode_once_while_chain_scans_reread(
    coordinator_on, monkeypatch
) -> None:
    from hashlib import sha256

    from atoms.chain import inspect, model, read
    from atoms.coordinator import commands
    from atoms.core.effects import CreateFileNoClobber
    from atoms.core.spec import build_spec
    from tests.fixtures.coordinator.coordinator_support import ABSENT, POST

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    root = Path(project_root)
    (root / "d").mkdir()
    _register(ingredients, b"root", ())

    canonical_parses: Counter[str] = Counter()
    reads: Counter[str] = Counter()
    decode = model._decode_obj
    read_leaf = inspect.read_leaf
    scan_directory = inspect.scan_chain_directory
    scanned_leaves: list[str] = []
    scans: list[frozenset[str]] = []
    submit_scans: list[tuple[frozenset[str], ...]] = []

    def count_decode(raw):
        result = decode(raw)
        if type(result[1]) is model.RegisteredEntry:
            canonical_parses[result[1].txid] += 1
        return result

    def count_read(backend, chain_fd, name):
        scanned_leaves.append(name)
        data = read_leaf(backend, chain_fd, name)
        if data is not None and 65_536 < len(data) <= 524_288:
            reads[name] += 1
        return data

    def count_scan(backend, chain_fd):
        expected = sorted(os.listdir(chain_fd))
        scanned_leaves.clear()
        result = scan_directory(backend, chain_fd)
        assert scanned_leaves == expected
        scans.append(frozenset(scanned_leaves))
        return result

    monkeypatch.setattr(model, "_decode_obj", count_decode)
    monkeypatch.setattr(commands, "_scan_chain_directory", count_scan)
    monkeypatch.setattr(read, "scan_chain_directory", count_scan)
    monkeypatch.setattr(inspect, "read_leaf", count_read)
    outcomes = []
    for batch in range(3):
        paths = [f"d/{sha256(f'{batch}:{index}'.encode()).hexdigest()}" for index in range(256)]
        spec = build_spec(
            consumer_tag="test",
            intent_digest="sha256:" + "7" * 64,
            initial_surface=dict.fromkeys(paths, ABSENT),
            final_surface=dict.fromkeys(paths, POST),
            effects=[
                CreateFileNoClobber(effect_id=f"e{index}", path=path, post=POST)
                for index, path in enumerate(paths)
            ],
            registered_paths=paths,
        )
        outcome = run_transaction(
            backend, project_root, metadata_root, storage, spec,
            DictPayloads({digest_of(AFTER): AFTER}),
        )
        assert outcome.outcome is ChainOutcome.COMMITTED
        assert all((root / path).read_bytes() == AFTER for path in paths)
        outcomes.append(outcome)
        submit_scans.append(tuple(scans))
        scans.clear()

    submit_reads = reads.copy()
    inspection = commands.inspect_chain_detached(backend, project_root)
    assert type(inspection) is inspect.WellFormedChain
    assert inspection.pending == ()
    assert len(inspection.entries) == 7
    assert inspection.tip == outcomes[-1].settlement
    history = frozenset((inspection.genesis_digest,))
    for outcome, observed_scans in zip(outcomes, submit_scans, strict=True):
        registered = history | {outcome.registration}
        settled = registered | {outcome.settlement}
        # Compare the pre-registration, registered and settled scan groups.
        assert observed_scans == (history,) * 5 + (registered,) * 2 + (settled,) * 3
        history = settled
    assert scans == [history]
    assert [submit_reads[outcome.registration] for outcome in outcomes] == [25, 15, 5]
    assert [reads[outcome.registration] for outcome in outcomes] == [26, 16, 6]
    assert [canonical_parses[outcome.txid] for outcome in outcomes] == [1, 1, 1]


def test_unregistered_root_refuses_before_a_transaction_write(
    coordinator_on, leased, monkeypatch
) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    with leased(ingredients):
        pass
    database = Path(metadata_root) / "atoms.db"
    before = database.read_bytes()

    with pytest.raises(PreconditionRefused):
        run_transaction(
            backend,
            project_root,
            metadata_root,
            storage,
            create_file_spec(),
            DictPayloads({digest_of(AFTER): AFTER}),
        )

    assert database.read_bytes() == before
    assert _record(metadata_root) is None


def test_substrate_invalid_failure_preserves_the_applying_record(
    coordinator_on, monkeypatch
) -> None:
    from atoms.coordinator import execute

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())

    def fail(*args, **kwargs):
        raise ChainStateInvalid("injected chain failure")

    monkeypatch.setattr(execute.create_file, "apply", fail)
    with pytest.raises(ChainStateInvalid, match="injected chain failure"):
        run_transaction(
            backend,
            project_root,
            metadata_root,
            storage,
            create_file_spec(),
            DictPayloads({digest_of(AFTER): AFTER}),
        )

    state, registration, settlement = _record(metadata_root)
    assert state == TransactionState.APPLYING.value
    assert registration is not None
    assert settlement is None
    assert not any(
        type(decode_entry(value)[1]) is SettledEntry
        for value in _durable_entries(project_root).values()
    )


def test_caught_rollback_uses_one_observation_universe(
    coordinator_on, monkeypatch
) -> None:
    from atoms.coordinator import execute

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())
    constructed = 0
    original = execute.Observation

    class CountingObservation(original):
        def __init__(self, backend):
            nonlocal constructed
            constructed += 1
            super().__init__(backend)

    def fail(*args, **kwargs):
        raise RuntimeError("injected forward failure")

    monkeypatch.setattr(execute, "Observation", CountingObservation)
    monkeypatch.setattr(execute.create_file, "apply", fail)
    with pytest.raises(RuntimeError, match="injected forward failure"):
        run_transaction(
            backend,
            project_root,
            metadata_root,
            storage,
            create_file_spec(),
            DictPayloads({digest_of(AFTER): AFTER}),
        )

    # Holds for this mkdir-free spec only: the forward mkdir path constructs its own
    # per-publication Observation (the persistence-cut model engine fix), which would make this 2.
    assert constructed == 1
    state, registration, settlement = _record(metadata_root)
    assert state == TransactionState.ROLLED_BACK.value
    assert registration is not None and settlement is not None


def test_exception_after_registration_publication_is_backfilled_before_rollback(
    coordinator_on, monkeypatch
) -> None:
    from atoms.coordinator import execute

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())
    append = execute.append_entry
    armed = True

    def append_then_fail(*args, **kwargs):
        nonlocal armed
        digest = append(*args, **kwargs)
        if armed:
            armed = False
            raise RuntimeError("cut after registration publication")
        return digest

    monkeypatch.setattr(execute, "append_entry", append_then_fail)
    with pytest.raises(RuntimeError, match="cut after registration publication"):
        run_transaction(
            backend,
            project_root,
            metadata_root,
            storage,
            create_file_spec(),
            DictPayloads({digest_of(AFTER): AFTER}),
        )

    state, registration, settlement = _record(metadata_root)
    assert state == TransactionState.ROLLED_BACK.value
    assert registration is not None and settlement is not None
    settled = [
        decode_entry(value)[1] for value in _durable_entries(project_root).values()
    ]
    assert any(
        type(entry) is SettledEntry and entry.outcome is ChainOutcome.ROLLED_BACK
        for entry in settled
    )


def test_schema_refuses_applying_when_registration_binding_is_dropped(
    coordinator_on, monkeypatch
) -> None:
    from atoms.store.connection import _StoreTransaction

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())
    monkeypatch.setattr(
        _StoreTransaction, "set_registration_digest", lambda self, txid, digest: None
    )

    with pytest.raises(MetadataStoreInvalid):
        run_transaction(
            backend,
            project_root,
            metadata_root,
            storage,
            create_file_spec(),
            DictPayloads({digest_of(AFTER): AFTER}),
        )

    state, registration, settlement = _record(metadata_root)
    assert state == TransactionState.PREPARED.value
    assert registration is None and settlement is None
