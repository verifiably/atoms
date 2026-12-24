"""Killable the transaction coordinator transaction child used by the crash matrix."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import sys
from typing import cast

from atoms.coordinator import root
from atoms.coordinator.commands import run_transaction
from atoms.core.errors import TransactionHalted
from atoms.fs.backend import Backend
from atoms.fs.linux import LinuxBackend
from atoms.fs.lock import acquire_project_lock
from atoms.store.connection import Store, _StoreTransaction
from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of
from tests.fixtures.coordinator.coordinator_child import STORAGE
from tests.fixtures.coordinator.coordinator_support import (
    AFTER,
    create_file_spec,
    delete_spec,
    directory_spec,
    move_spec,
    replace_spec,
)
from tests.fs_support import KillingBackend, RecordingBackend, build_test_allowlist


def _spec(name: str):
    return {
        "create": create_file_spec,
        "replace": replace_spec,
        "delete": delete_spec,
        "move": move_spec,
        "mkdir": directory_spec,
    }[name]()


def _payloads(name: str) -> DictPayloads:
    return DictPayloads(
        {digest_of(AFTER): AFTER} if name in {"create", "replace", "mkdir"} else {}
    )


def _patcher():
    """A `MonkeyPatch` for the scenario-mode halves that need one (`setup_clean`'s
    allowlist, `transact_caught`'s failure injection).

    Imported and constructed only where used: importing `pytest` costs ~0.1 s, and every
    kill-matrix child pays it once per spawn -- across the kill matrix that is minutes of
    process startup for an object those children never build. Nothing undoes the patch;
    the process exits.
    """
    import pytest

    return pytest.MonkeyPatch()


def _configure_store_cut(config: dict, events: list[str]) -> None:
    cut = config.get("store_cut")
    if cut is None:
        return
    seen = 0
    if cut == "after":
        transaction = Store.transaction

        @contextlib.contextmanager
        def after(self):
            nonlocal seen
            with transaction(self) as txn:
                yield txn
            seen += 1
            events.append("commit")
            if seen == config["countdown"]:
                os.kill(os.getpid(), signal.SIGKILL)

        Store.transaction = after
        return

    barrier = _StoreTransaction._run_barrier

    def before(self):
        nonlocal seen
        seen += 1
        events.append("commit")
        if cut == "before" and seen == config["countdown"]:
            os.kill(os.getpid(), signal.SIGKILL)
        return barrier(self)

    _StoreTransaction._run_barrier = before


def _cut_staging_mode(config: dict, project_root: str):
    """Interrupt the actual final chmod of the effect, even for a zero-byte build."""
    from pathlib import Path

    from tests.fixtures.store.store_support import file_state

    os.umask(0o022)
    payload = bytes.fromhex(config["staged_payload"])
    post = file_state(payload)
    spec = (
        create_file_spec(post) if config["variant"] == "create"
        else replace_spec(post, file_state(b"before", config["pre_mode"]))
    )
    set_mode = LinuxBackend.set_mode

    def interrupt(self, fd, mode):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path.parent == Path(project_root) / "d" and path.name.endswith(".e1.staging"):
            assert mode == post.mode and os.pread(fd, len(payload) + 1, 0) == payload
            if config["mode_cut"] == "after":
                set_mode(self, fd, mode)
            os.kill(os.getpid(), signal.SIGKILL)
        set_mode(self, fd, mode)

    LinuxBackend.set_mode = interrupt
    return spec, DictPayloads({digest_of(payload): payload})


def main(project_root: str, metadata_root: str) -> int:
    config = json.loads(os.environ["ATOMS_EXECUTE_CONFIG"])
    raw = LinuxBackend()
    events: list[str] = []
    with acquire_project_lock(raw, metadata_root) as probe:
        root.CERTIFIED_ALLOWLIST = build_test_allowlist(
            probe, project_root, STORAGE
        )
    if config.get("recover"):
        _configure_store_cut(config, events)
        halted = False
        try:
            with root._recovery_lease(
                raw, project_root, metadata_root, STORAGE
            ):
                pass
        except TransactionHalted:
            halted = True
        with sqlite3.connect(os.path.join(metadata_root, "atoms.db")) as connection:
            row = connection.execute(
                "SELECT state, halt_diagnostic FROM transaction_record "
                "WHERE txid = (SELECT txid FROM active)"
            ).fetchone()
        output: dict = {"halted": halted, "active": row}
        if config.get("store_cut") == "record":
            output["events"] = events
        print(json.dumps(output))
        return 0
    if "umask" in config:
        from atoms.coordinator import execute

        apply_directory = execute.create_directory.apply

        def under_umask(*args, **kwargs):
            previous = os.umask(config["umask"])
            try:
                return apply_directory(*args, **kwargs)
            finally:
                os.umask(previous)

        execute.create_directory.apply = under_umask
    # Scenario mode: the spec, the payloads, the seed world and -- when the
    # whole cell is placed in this process -- the root registration all come from
    # `tests.exerciser`, so the child runs the same scenario the in-process exerciser
    # does rather than a second, drifting copy of it.
    #
    # Registration parity matters and is not automatic: in `variant` mode the PARENT
    # registers the root (`test_coordinator_kill_matrix._prepare`) before spawning, and
    # this child only transacts. `setup` is what asks the child to do the bootstrap half
    # itself, and it does so by calling `exerciser.setup_clean` -- the same function
    # `run_clean` and the persistence-cut recorder call -- never by re-spelling
    # `register_root` here, which is exactly how the two setups would drift apart.
    entry = None
    if "scenario" in config:
        from tests.exerciser import scenario as exerciser_scenario

        entry = exerciser_scenario(config["scenario"])
    recorder = None
    if config.get("record"):
        recorder = RecordingBackend(raw, events)
        backend = cast(Backend, recorder)
    elif "method" in config:
        backend = cast(
            Backend,
            KillingBackend(
                raw, method=config["method"], countdown=config["countdown"]
            ),
        )
    else:
        backend = raw
    ingredients = (backend, project_root, metadata_root, STORAGE)
    if entry is not None and config.get("setup"):
        from tests.exerciser import setup_clean

        setup_clean(entry, ingredients, _patcher())
    _configure_store_cut(config, events)

    result: dict = {"events": events}
    if entry is not None and entry.inject_failure is not None:
        # Erratum 1: the injected failure lands the rollback DURABLY and only then
        # propagates. `transact_caught` catches exactly that exception and reads the
        # canonical projection back; nothing here synthesizes a `TransactionOutcome` for
        # a transaction that never returned one. Its return value IS the projection --
        # already read through a fresh binding -- so the `projection` config key is
        # honoured from it rather than by opening the store a second time.
        from tests.exerciser import transact_caught

        projection = transact_caught(entry, ingredients, _patcher())
        result["outcome"] = None
        if config.get("projection"):
            result["projection"] = projection
    else:
        if "mode_cut" in config:
            spec, payloads = _cut_staging_mode(config, project_root)
        else:
            spec = entry.build_spec() if entry is not None else _spec(config["variant"])
            payloads = entry.payloads() if entry is not None else _payloads(config["variant"])
        outcome = run_transaction(
            backend, project_root, metadata_root, STORAGE, spec, payloads
        )
        result["outcome"] = outcome.outcome.value
        if config.get("projection"):
            from tests.persistence_cut.synthetic import durable_projection

            result["projection"] = durable_projection(
                project_root, metadata_root, STORAGE, root.CERTIFIED_ALLOWLIST
            )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
