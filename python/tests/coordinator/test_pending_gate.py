"""The post-recovery pending gate."""

from __future__ import annotations

from pathlib import Path

import pytest

from atoms.chain.errors import PendingUnresolved
from atoms.chain.inspect import WellFormedChain
from atoms.chain.model import RegisteredEntry, SettledEntry, decode_entry
from atoms.coordinator.commands import (
    append_intent,
    capture_states,
    ensure_files,
    inspect_chain,
    inspect_chain_detached,
    read_chain,
    register_root,
    run_transaction,
)
from atoms.core.fingerprint import DirectoryState
from atoms.core.scratch import CHAIN_LEAF
from atoms.fs.linux import LinuxBackend
from tests.coordinator.test_coordinator_commands import _durable_entries
from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of, state_of
from tests.fixtures.coordinator.coordinator_support import (
    AFTER,
    _enable_commands,
    _register,
    create_file_spec,
)


def _durable_genesis_digest(project_root: str) -> str:
    """The genesis entry's digest, read from the durable chain leaves."""
    from atoms.chain.model import GenesisEntry

    for name, payload in _durable_entries(project_root).items():
        if type(decode_entry(payload)[1]) is GenesisEntry:
            return name
    raise AssertionError("no durable genesis entry")


def _unsettle(project_root: str) -> tuple[str, str]:
    """Remove the settlement leaf by hand, leaving evidence-starved pending work."""
    registration: tuple[str, str] | None = None
    settlement: str | None = None
    for name, payload in _durable_entries(project_root).items():
        entry = decode_entry(payload)[1]
        if type(entry) is RegisteredEntry:
            registration = (entry.txid, name)
        elif type(entry) is SettledEntry:
            settlement = name
    assert registration is not None and settlement is not None
    (Path(project_root) / CHAIN_LEAF / settlement).unlink()
    return registration


def _run(ingredients):
    backend, project_root, metadata_root, storage = ingredients
    return run_transaction(
        backend,
        project_root,
        metadata_root,
        storage,
        create_file_spec(),
        DictPayloads({digest_of(AFTER): AFTER}),
    )


def test_the_mutators_refuse_an_unsettled_chain(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())
    _run(ingredients)
    pending = _unsettle(project_root)

    # A completed register retry answers from its retained operation record
    # without touching the chain, so the pending gate
    # holds for the mutators that enter through the registered root.
    genesis = _durable_genesis_digest(project_root)
    assert (
        register_root(backend, project_root, metadata_root, storage, b"root", ())
        == genesis
    )
    with pytest.raises(PendingUnresolved):
        append_intent(backend, project_root, metadata_root, storage, b"an intent")
    with pytest.raises(PendingUnresolved):
        _run(ingredients)
    with pytest.raises(PendingUnresolved):
        ensure_files(
            backend, project_root, metadata_root, storage, (("ensured", state_of(AFTER)),),
            DictPayloads({digest_of(AFTER): AFTER}),
        )
    assert not (Path(project_root) / "ensured").exists()

    view = read_chain(backend, project_root, metadata_root, storage)
    inspected = inspect_chain(backend, project_root, metadata_root, storage)
    detached = inspect_chain_detached(LinuxBackend(), project_root)
    captured = capture_states(backend, project_root, ("d",))

    assert view.tip == pending[1]
    assert type(inspected) is WellFormedChain and inspected.pending == (pending,)
    assert type(detached) is WellFormedChain and detached.pending == (pending,)
    assert [path for path, _ in captured] == ["d"]
    assert type(captured[0][1]) is DirectoryState


def test_a_settled_chain_admits_the_commands(coordinator_on, monkeypatch) -> None:
    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    genesis = _register(ingredients, b"root", ())
    _run(ingredients)

    assert (
        register_root(backend, project_root, metadata_root, storage, b"root", ())
        == genesis
    )
    assert append_intent(backend, project_root, metadata_root, storage, b"an intent")
    assert ensure_files(
        backend, project_root, metadata_root, storage, (("ensured", state_of(AFTER)),),
        DictPayloads({digest_of(AFTER): AFTER}),
    ) == ("ensured",)
    assert read_chain(backend, project_root, metadata_root, storage).tip
    inspected = inspect_chain(backend, project_root, metadata_root, storage)
    assert type(inspected) is WellFormedChain and inspected.pending == ()
    assert type(inspect_chain_detached(LinuxBackend(), project_root)) is WellFormedChain
    assert capture_states(backend, project_root, ("d",))


def test_the_gate_is_post_recovery_and_admits_an_interrupted_transaction(
    coordinator_on, monkeypatch
) -> None:
    """Contract: a registration recovery can still settle is not evidence-starved."""
    from atoms.coordinator import execute
    from atoms.core.recovery import CommitDecision, TransactionState

    ingredients = coordinator_on()
    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    (Path(project_root) / "d").mkdir()
    _register(ingredients, b"root", ())
    finalize_commit = execute.finalize_commit
    armed = True

    def cut_once(lease, approved, table, chain_fd):
        nonlocal armed
        if not armed:
            return finalize_commit(lease, approved, table, chain_fd)
        armed = False
        with lease._store.transaction() as txn:
            txn.set_commit_decision(approved.txid, CommitDecision.COMMITTED)
            txn.set_transaction_state(approved.txid, TransactionState.COMMITTED)
        raise RuntimeError("cut after committed")

    monkeypatch.setattr(execute, "finalize_commit", cut_once)
    with pytest.raises(RuntimeError, match="cut after committed"):
        _run(ingredients)

    detached = inspect_chain_detached(LinuxBackend(), project_root)
    assert type(detached) is WellFormedChain and len(detached.pending) == 1

    assert append_intent(backend, project_root, metadata_root, storage, b"an intent")

    inspected = inspect_chain(backend, project_root, metadata_root, storage)
    assert type(inspected) is WellFormedChain and inspected.pending == ()
