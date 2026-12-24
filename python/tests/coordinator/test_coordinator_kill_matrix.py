"""Fresh-process SIGKILL convergence across executor barriers."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from atoms.coordinator.commands import register_root
from atoms.fs.linux import LinuxBackend
from tests.fixtures.coordinator.coordinator_child import STORAGE
from tests.fixtures.coordinator.coordinator_support import _enable_commands

ROOT = Path(__file__).resolve().parents[2]

BACKEND_CUTS = (
    ("replace-exchange", "replace", "exchange", "f.txt->.#~", 0),
    ("create-transfer", "create", "transfer_noclobber", ".staging->f.txt", 0),
    ("delete-transfer", "delete", "transfer_noclobber", "f.txt->.#~", 0),
    ("move-anchor", "move", "link_anchor", "source.txt->.#~", 0),
    ("move-transfer", "move", "transfer_noclobber", "source.txt->destination.txt", 0),
    ("mkdir-transfer", "mkdir", "transfer_noclobber", "->d", 0),
    ("registration-chain", "create", "transfer_noclobber", ".#~stage->", 1),
    ("settlement-chain", "create", "transfer_noclobber", ".#~stage->", 2),
)

STORE_BARRIERS = (
    "prepared",
    "registration-binding",
    "applying",
    "e1-started",
    "e1-done",
    "applied",
    "committed",
    "settlement-binding",
    "detach",
)


def _roots(ext4_volume: Path, name: str) -> tuple[Path, Path]:
    project = ext4_volume / f"project-{name}"
    metadata = ext4_volume / f"metadata-{name}"
    project.mkdir()
    return project, metadata


def _prepare(project: Path, metadata: Path, variant: str, monkeypatch) -> None:
    backend = LinuxBackend()
    ingredients = (backend, str(project), str(metadata), STORAGE)
    _enable_commands(ingredients, monkeypatch)
    if variant == "mkdir":
        pass
    else:
        directory = project / "d"
        directory.mkdir()
        if variant in {"replace", "delete"}:
            (directory / "f.txt").write_bytes(b"before")
        elif variant == "move":
            (directory / "source.txt").write_bytes(b"before")
    register_root(backend, str(project), str(metadata), STORAGE, b"root", ())


def _child(project: Path, metadata: Path, config: dict, *, killed=False):
    completed = subprocess.run(
        [sys.executable, "-m", "tests.fixtures.coordinator.execute_child", str(project), str(metadata)],
        cwd=ROOT,
        env={
            "PATH": os.defpath,
            "HOME": str(project.parent),
            "ATOMS_EXECUTE_CONFIG": json.dumps(config),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if killed:
        assert completed.returncode == -signal.SIGKILL
        return {}
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _recover(project: Path, metadata: Path, config: dict | None = None) -> dict:
    """One recovery in a fresh process. `config` reaches the child as
    `ATOMS_COORDINATOR_CONFIG`; the kill matrix passes none, and the persistence-cut
    placement arm passes the keys it needs (`projection`, `torn_blobs`)."""
    environment = {"PATH": os.defpath, "HOME": str(project.parent)}
    if config is not None:
        environment["ATOMS_COORDINATOR_CONFIG"] = json.dumps(config)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.fixtures.coordinator.coordinator_child",
            str(project),
            str(metadata),
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _world(project: Path) -> dict[str, tuple[str, bytes | None]]:
    found = {}
    for path in sorted(project.rglob("*")):
        relative = path.relative_to(project)
        if relative.parts[0] == ".#~chain":
            continue
        if path.is_dir():
            found[str(relative)] = ("directory", None)
        elif path.is_file():
            found[str(relative)] = ("file", path.read_bytes())
        else:
            found[str(relative)] = ("other", None)
    return found


class Rehearsals:
    """Memoized rehearsal recordings, keyed by the child's whole configuration.

    A rehearsal runs the variant to completion under the recording backend and returns
    its event stream; the cases then choose a cut site in that stream and kill a fresh
    child there. The stream depends on nothing but the configuration the child is given
    (`variant`, `store_cut`, `umask`, ...), so the parametrized cases that share one
    configuration -- both `side`s of every barrier, all nine store barriers, every
    backend cut of one variant -- are asking for the same recording. The first request
    launches it; the rest read the same immutable tuple.

    Only the rehearsal is memoized. Every killed child and both fresh-process recoveries
    in `_assert_terminal` are the convergence property itself and run for every case.
    """

    def __init__(self, launch: Callable[[dict], Sequence[str]]) -> None:
        self._launch = launch
        self._events: dict[str, tuple[str, ...]] = {}

    def __call__(self, config: dict) -> tuple[str, ...]:
        key = json.dumps(config, sort_keys=True)
        events = self._events.get(key)
        if events is None:
            events = tuple(self._launch(config))
            self._events[key] = events
        return events


def _assert_terminal(
    project: Path,
    metadata: Path,
    variant: str,
    *,
    committed: bool,
    expected: dict | None = None,
) -> None:
    """Recover twice and require convergence on the expected terminal world.

    `expected` names that world directly, for a caller whose scenario is not one of the
    five single-effect kill-matrix variants the table below spells out: the exerciser's
    compound scenarios (`tests/conftest.py`'s `exerciser_kill_matrix`) observe their two
    terminal worlds -- the seeded one and the rehearsal's finished one -- instead of
    hardcoding a surface. Everything else about the contract is the same for both
    callers, which is why they share this function rather than forking it. (`variant` is
    then used only to look the world up, so it goes unread on the `expected` path.)

    The torn-blob assertion is explicit rather than inherited from a child crash: a
    durable `blob` row whose file is missing used to kill `coordinator_child`, and the
    persistence-cut placement arm needs that tolerated for *reconstructed* worlds. It is
    now gated off by default there, and asserted here, so the loudness stays exactly
    where it was earned.
    """
    first = _recover(project, metadata)
    world = _world(project)
    second = _recover(project, metadata)
    assert second == first
    assert not first["halted"], first
    assert _world(project) == world
    assert first["lease"]["active"] is None
    assert None not in first["durable"]["blobs"].values(), first["durable"]["blobs"]
    if expected is not None:
        assert world == expected
        return
    expected = {
        "create": {"d": ("directory", None), **({"d/f.txt": ("file", b"after")} if committed else {})},
        "replace": {"d": ("directory", None), "d/f.txt": ("file", b"after" if committed else b"before")},
        "delete": {"d": ("directory", None), **({} if committed else {"d/f.txt": ("file", b"before")})},
        "move": {"d": ("directory", None), ("d/destination.txt" if committed else "d/source.txt"): ("file", b"before")},
        "mkdir": ({"d": ("directory", None), "d/f.txt": ("file", b"after")} if committed else {}),
    }[variant]
    assert world == expected


def _effect_event_indexes(events: Sequence[str], method: str, variant: str) -> list[int]:
    commits = [index for index, event in enumerate(events) if event == "commit"]
    windows = [(commits[3], commits[4])]
    if variant == "mkdir":
        windows.append((commits[5], commits[6]))
    return [
        index
        for start, stop in windows
        for index in range(start + 1, stop)
        if events[index].startswith(method)
    ]


def test_rehearsals_are_memoized_by_the_whole_configuration() -> None:
    """One launch per distinct child configuration, however many cases ask for it.

    The key is the whole configuration, not a chosen subset: `{"record": True,
    "variant": "create"}` and the same with `store_cut="record"` produce different
    streams (the second interleaves `commit` events), and `umask` changes the mkdir
    scaffold's recorded repairs. Equal configurations are equal however their keys are
    ordered, and the memoized events are an immutable tuple, so a case cannot edit the
    evidence every later case reads.
    """
    launched: list[dict] = []

    def launch(config: dict) -> list[str]:
        launched.append(dict(config))
        return [f"{key}={config[key]}" for key in sorted(config)]

    rehearse = Rehearsals(launch)
    base = {"record": True, "variant": "mkdir", "umask": 0o022}
    first = rehearse(base)
    assert isinstance(first, tuple)
    assert rehearse(dict(base)) is first
    assert rehearse({"umask": 0o022, "variant": "mkdir", "record": True}) is first
    assert launched == [base]

    for changed in (
        {**base, "umask": 0o777},
        {**base, "variant": "create"},
        {**base, "store_cut": "record", "countdown": 10_000},
        {"record": True, "variant": "mkdir"},
    ):
        assert rehearse(changed) is not first, changed
        assert rehearse(changed) == tuple(launch(changed)), changed
    assert len(launched) == 9, "one real launch per distinct configuration"


@pytest.mark.parametrize(
    ("variant", "method"),
    [
        (variant, method)
        for variant in ("create", "replace", "delete", "move", "mkdir")
        for method in ("flush_file", "flush_directory")
        if method == "flush_directory" or variant in {"create", "replace", "mkdir"}
    ],
)
@pytest.mark.parametrize("side", ["before", "after"])
def test_every_forward_effect_flush_barrier_converges(
    ext4_volume, monkeypatch, rehearsals, variant, method, side
) -> None:
    events = rehearsals(
        {
            "record": True,
            "variant": variant,
            "store_cut": "record",
            "countdown": 10_000,
        }
    )
    targets = _effect_event_indexes(events, method, variant)
    assert targets
    for ordinal, target in enumerate(targets):
        countdown = sum(
            event.startswith(method) for event in events[: target + 1]
        )
        project, metadata = _roots(
            ext4_volume, f"flush-{variant}-{method}-{side}-{ordinal}"
        )
        _prepare(project, metadata, variant, monkeypatch)
        _child(
            project,
            metadata,
            {
                "variant": variant,
                "method": method,
                "countdown": countdown if side == "before" else -countdown,
            },
            killed=True,
        )
        _assert_terminal(project, metadata, variant, committed=False)


@pytest.mark.parametrize("side", ["before", "after"])
def test_every_chain_append_barrier_converges(
    ext4_volume, monkeypatch, rehearsals, side
) -> None:
    events = rehearsals({"record": True, "variant": "create"})
    transfers = [
        index
        for index, event in enumerate(events)
        if event.startswith("transfer_noclobber:.#~stage->")
    ]
    assert len(transfers) == 2
    for append_index, transfer in enumerate(transfers):
        create = max(
            index
            for index in range(transfer)
            if events[index] == "create_exclusive:.#~stage"
        )
        flush_file = max(
            index
            for index in range(create, transfer)
            if events[index] == "flush_file"
        )
        flush_directory = next(
            index
            for index in range(transfer + 1, len(events))
            if events[index] == "flush_directory"
        )
        for site, target in (
            ("create", create),
            ("file-fsync", flush_file),
            ("transfer", transfer),
            ("directory-fsync", flush_directory),
        ):
            method = events[target].partition(":")[0]
            countdown = sum(
                event.startswith(method) for event in events[: target + 1]
            )
            project, metadata = _roots(
                ext4_volume,
                f"chain-{append_index}-{site}-{side}",
            )
            _prepare(project, metadata, "create", monkeypatch)
            _child(
                project,
                metadata,
                {
                    "variant": "create",
                    "method": method,
                    "countdown": countdown if side == "before" else -countdown,
                },
                killed=True,
            )
            _assert_terminal(
                project,
                metadata,
                "create",
                committed=append_index == 1,
            )


@pytest.mark.parametrize("umask", [0o022, 0o777], ids=["umask-022", "umask-777"])
@pytest.mark.parametrize("cut", ["before-repair", "after-repair"])
def test_mkdir_scaffold_cuts_follow_the_survivors_mode(
    ext4_volume, monkeypatch, rehearsals, umask, cut
) -> None:
    method = "mkdir_child" if cut == "before-repair" else "repair_entry_mode"
    events = rehearsals({"record": True, "variant": "mkdir", "umask": umask})
    matches = [index for index, event in enumerate(events) if event.startswith(method)]
    assert matches
    chosen = matches[-1]
    countdown = sum(event.startswith(method) for event in events[: chosen + 1])

    project, metadata = _roots(ext4_volume, f"mkdir-cut-{cut}-{umask:o}")
    _prepare(project, metadata, "mkdir", monkeypatch)
    _child(
        project,
        metadata,
        {
            "variant": "mkdir",
            "method": method,
            "countdown": -countdown,
            "umask": umask,
        },
        killed=True,
    )
    if cut == "before-repair" and umask == 0o777:
        first = _child(project, metadata, {"recover": True})
        second = _child(project, metadata, {"recover": True})
        assert first == second
        assert first["halted"] is True
        assert first["active"][0] == "halted"
    else:
        _assert_terminal(project, metadata, "mkdir", committed=False)


@pytest.mark.parametrize(
    ("name", "variant", "method", "selector", "selection"),
    BACKEND_CUTS,
    ids=[case[0] for case in BACKEND_CUTS],
)
@pytest.mark.parametrize("side", ["before", "after"])
def test_backend_and_chain_barrier_cuts_converge(
    ext4_volume,
    monkeypatch,
    rehearsals,
    name,
    variant,
    method,
    selector,
    selection,
    side,
) -> None:
    events = rehearsals({"record": True, "variant": variant})
    matches = [
        index
        for index, event in enumerate(events)
        if event.startswith(method)
        and selector in event
        and (
            name != "mkdir-transfer"
            or (
                event.rpartition(":")[2].startswith(".#~")
                and event.rpartition(":")[2].endswith(".e1.work->d")
            )
        )
    ]
    assert matches and len(matches) >= selection, [
        event for event in events if event.startswith(method)
    ]
    chosen = matches[selection - 1] if selection else matches[-1]
    countdown = sum(event.startswith(method) for event in events[: chosen + 1])

    project, metadata = _roots(ext4_volume, f"cut-{name}-{side}")
    _prepare(project, metadata, variant, monkeypatch)
    _child(
        project,
        metadata,
        {
            "variant": variant,
            "method": method,
            "countdown": countdown if side == "before" else -countdown,
        },
        killed=True,
    )
    _assert_terminal(
        project,
        metadata,
        variant,
        committed=name == "settlement-chain",
    )


@pytest.mark.parametrize("barrier", STORE_BARRIERS)
@pytest.mark.parametrize("side", ["before", "after"])
def test_store_commit_barrier_cuts_converge(
    ext4_volume, monkeypatch, rehearsals, barrier, side
) -> None:
    index = STORE_BARRIERS.index(barrier) + 1
    events = rehearsals(
        {
            "variant": "create",
            "store_cut": "record",
            "countdown": 10_000,
        }
    )
    assert events == ("commit",) * len(STORE_BARRIERS)

    project, metadata = _roots(ext4_volume, f"store-cut-{barrier}-{side}")
    _prepare(project, metadata, "create", monkeypatch)
    _child(
        project,
        metadata,
        {"variant": "create", "store_cut": side, "countdown": index},
        killed=True,
    )
    committed = index >= (8 if side == "before" else 7)
    _assert_terminal(project, metadata, "create", committed=committed)


def _copy_store(metadata: Path, scratch: Path) -> Path:
    scratch.mkdir()
    for name in ("atoms.db", "atoms.db-wal", "atoms.db-shm"):
        source = metadata / name
        if source.exists():
            shutil.copy2(source, scratch / name)
    return scratch / "atoms.db"


def _inspect_copied_store(metadata: Path, scratch: Path) -> tuple[str | None, list[tuple[str, str]]]:
    """Read durable transaction and journal rows from a copy so live WAL files stay untouched."""
    with contextlib.closing(sqlite3.connect(_copy_store(metadata, scratch))) as connection:
        row = connection.execute(
            "SELECT txid, state FROM transaction_record "
            "WHERE txid = (SELECT txid FROM active)"
        ).fetchone()
        if row is None:
            return None, []
        txid, state = row
        journals = connection.execute(
            "SELECT effect_id, journal_state FROM effect WHERE txid = ? ORDER BY effect_id",
            (txid,),
        ).fetchall()
    return state, [(effect_id, journal) for effect_id, journal in journals]


@pytest.mark.parametrize(
    ("cut_name", "recovery_cut_side", "recovery_commit_index", "expect_dir_present"),
    [
        ("after-e1-undo-started", "after", 2, True),
        ("before-e1-undone", "before", 3, False),
    ],
    ids=["after-e1-undo-started", "before-e1-undone"],
)
def test_interrupted_recovery_at_undo_started_before_pending_converges(
    ext4_volume,
    monkeypatch,
    cut_name,
    recovery_cut_side,
    recovery_commit_index,
    expect_dir_present,
) -> None:
    """SIGKILL during recovery while e1 is UNDO_STARTED and e2 is PENDING still converges."""
    project, metadata = _roots(ext4_volume, f"recovery-undo-pending-{cut_name}")
    _prepare(project, metadata, "mkdir", monkeypatch)
    # Forward mkdir commits: 1 prepared, 2 registration-binding, 3 applying,
    # 4 e1-started, 5 e1-done (e2 remains PENDING).
    _child(
        project,
        metadata,
        {"variant": "mkdir", "store_cut": "after", "countdown": 5},
        killed=True,
    )
    forward_state, forward_journals = _inspect_copied_store(
        metadata, ext4_volume / f"inspect-forward-{cut_name}"
    )
    assert forward_state == "applying"
    assert forward_journals == [("e1", "done"), ("e2", "pending")]
    assert (project / "d").is_dir()

    # Recovery commits: 1 rolling_back, 2 e1->undo_started, [rmdir d], 3 e1->undone, ...
    _child(
        project,
        metadata,
        {
            "recover": True,
            "store_cut": recovery_cut_side,
            "countdown": recovery_commit_index,
        },
        killed=True,
    )
    recovery_state, recovery_journals = _inspect_copied_store(
        metadata, ext4_volume / f"inspect-recovery-{cut_name}"
    )
    assert recovery_state == "rolling_back"
    assert recovery_journals == [("e1", "undo_started"), ("e2", "pending")]
    assert (project / "d").is_dir() is expect_dir_present

    _assert_terminal(project, metadata, "mkdir", committed=False)


@pytest.mark.parametrize("variant", ["create", "replace"])
@pytest.mark.parametrize("diverge", [False, True])
def test_interrupted_partial_staging(ext4_volume, monkeypatch, rehearsals, variant, diverge):
    """Kill before the first payload write and again just after UNDO_STARTED."""
    events = rehearsals({
        "record": True, "variant": variant, "store_cut": "record", "countdown": 10_000,
    })
    target, = _effect_event_indexes(events, "write", variant)
    name = f"partial-{variant}-{diverge}"
    project, metadata = _roots(ext4_volume, name)
    _prepare(project, metadata, variant, monkeypatch)
    before = _world(project)
    _child(project, metadata, {
        "variant": variant, "method": "write", "countdown": events[:target + 1].count("write"),
    }, killed=True)
    stage, = (project / "d").glob(".#~*.e1.staging")
    assert stage.read_bytes() == b""
    # Keep one real empty survivor and model a short first write for replacement.
    partial = b"af" if variant == "replace" else b""
    if partial:
        stage.write_bytes(partial)
    _child(project, metadata, {"recover": True, "store_cut": "after", "countdown": 2}, killed=True)
    assert _inspect_copied_store(metadata, ext4_volume / f"{name}-cut") == (
        "rolling_back", [("e1", "undo_started")]
    )
    assert stage.read_bytes() == partial
    if diverge:
        stage.write_bytes(b"xx")
        assert _recover(project, metadata)["halted"]
        assert _world(project) == {**before, str(stage.relative_to(project)): ("file", b"xx")}
        return

    _assert_terminal(project, metadata, variant, committed=False, expected=before)
    with contextlib.closing(sqlite3.connect(metadata / "atoms.db")) as db:
        assert db.execute("SELECT state, rollback_result FROM transaction_record").fetchall() == [
            ("rolled_back", "restored")
        ]


def _preservation_record(metadata: Path, scratch: Path, txid: str | None = None):
    from atoms.store.records import load_record

    with contextlib.closing(sqlite3.connect(_copy_store(metadata, scratch))) as db:
        active = db.execute("SELECT txid FROM active").fetchall()
        if txid is None:
            ((txid,),) = active
            assert isinstance(txid, str)
        else:
            assert active == []
        record = load_record(db, txid)
        assert record is not None
        return record


@pytest.mark.parametrize("side,index,journal,staged", [
    ("after", 2, "preserving", True),
    ("before", 3, "preserving", False),
    ("after", 3, "preserved", False),
])
def test_interrupted_preservation_survives_process_death(
    ext4_volume, monkeypatch, rehearsals, side, index, journal, staged
):
    from atoms.chain.model import ChainOutcome, RegisteredEntry, SettledEntry
    from atoms.coordinator.commands import WellFormedChain, inspect_chain_detached
    from atoms.core.recovery import EffectJournalState, JournalState, RollbackResult, TransactionState
    from atoms.core.scratch import scratch_leaf
    from tests.fixtures.coordinator.coordinator_support import AFTER, POST

    events = rehearsals({
        "record": True, "variant": "create", "store_cut": "record", "countdown": 10_000,
    })
    method = "transfer_noclobber"
    target, = [n for n in _effect_event_indexes(events, method, "create")
               if ".staging->f.txt" in events[n]]
    countdown = sum(event.startswith(method) for event in events[:target + 1])
    name = f"preservation-{side}-{index}"
    project, metadata = _roots(ext4_volume, name)
    _prepare(project, metadata, "create", monkeypatch)
    _child(project, metadata, {
        "variant": "create", "method": method, "countdown": countdown,
    }, killed=True)
    forward = _preservation_record(metadata, ext4_volume / f"{name}-forward")
    txid = forward.txid
    assert forward.state is TransactionState.APPLYING
    assert forward.journals == (EffectJournalState("e1", JournalState.STARTED),)
    live = project / "d/f.txt"
    stage = live.parent / scratch_leaf(txid, "e1", "staging")
    assert not live.exists()
    assert stage.read_bytes() == AFTER
    assert stage.stat().st_mode & 0o7777 == POST.mode

    with live.open("xb") as held:
        held.write(AFTER)
        held.flush()
        os.fchmod(held.fileno(), POST.mode)
        os.fsync(held.fileno())
        assert not os.path.samestat(stage.stat(), os.fstat(held.fileno()))
        _child(project, metadata, {
            "recover": True, "store_cut": side, "countdown": index,
        }, killed=True)
        cut = _preservation_record(metadata, ext4_volume / f"{name}-cut")
        assert cut.txid == txid and cut.state is TransactionState.ROLLING_BACK
        assert cut.rollback_result is None
        assert cut.journals == (EffectJournalState("e1", JournalState(journal)),)
        assert stage.exists() is staged
        if staged:
            assert stage.read_bytes() == AFTER
        assert os.path.samestat(live.stat(), os.fstat(held.fileno()))

        def recover_once(attempt):
            report = _recover(project, metadata)
            assert report["lease"] is not None, report
            assert report["lease"]["active"] is None
            # The retained transaction owns its workspace slots. Both must be empty.
            assert report["lease"]["workspaces"] == [txid]
            for parent in ("work", "staging"):
                slot = metadata / parent / txid
                assert not slot.exists() or not any(slot.iterdir())
            assert report["lease"]["unindexed_blobs"] == []
            assert os.path.samestat(live.stat(), os.fstat(held.fileno()))
            assert live.stat().st_mode & 0o7777 == POST.mode
            assert _world(project) == {"d": ("directory", None), "d/f.txt": ("file", AFTER)}
            assert not stage.exists()
            record = _preservation_record(metadata, ext4_volume / f"{name}-{attempt}", txid)
            assert record.state is TransactionState.ROLLED_BACK
            assert record.rollback_result is RollbackResult.EXTERNAL_DRIFT_PRESERVED
            assert record.journals == (EffectJournalState("e1", JournalState.PRESERVED),)
            chain = inspect_chain_detached(LinuxBackend(), str(project))
            assert type(chain) is WellFormedChain
            assert not chain.pending
            registrations = [(digest, entry.txid) for digest, entry in chain.entries
                             if type(entry) is RegisteredEntry]
            assert registrations == [(record.registration_digest, txid)]
            assert record.registration_digest is not None
            settlements = [(digest, entry) for digest, entry in chain.entries
                           if type(entry) is SettledEntry]
            assert settlements == [(
                record.settlement_digest,
                SettledEntry(txid, record.registration_digest, ChainOutcome.ROLLED_BACK),
            )]
            return record, chain.entries

        first = recover_once(1)
        assert recover_once(2) == first


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("variant,payload,pre_mode,blocker", [
    ("create", b"after", 0o644, None),
    ("create", b"", 0o644, None),
    ("create", b"after", 0o644, b"other"),
    ("create", b"after", 0o644, b"after"),
    ("replace", b"after", 0o644, None),
    ("replace", b"", 0o644, None),
    ("replace", b"before", 0o644, None),
    ("replace", b"before", 0o600, None),
])
def test_interrupted_full_staging(ext4_volume, monkeypatch, side, variant, payload, pre_mode, blocker):
    project, metadata = _roots(ext4_volume, "chmod")
    _prepare(project, metadata, variant, monkeypatch)
    live = project / "d/f.txt"
    if variant == "replace":
        live.chmod(pre_mode)
    _child(project, metadata, {
        "variant": variant, "mode_cut": side, "staged_payload": payload.hex(), "pre_mode": pre_mode,
    }, killed=True)
    stage, = live.parent.glob(".#~*.e1.staging")
    assert stage.read_bytes() == payload
    assert stage.stat().st_mode & 0o7777 == (0o600 if side == "before" else 0o644)
    if blocker is not None:
        with live.open("xb") as target:
            target.write(blocker)
            os.fchmod(target.fileno(), 0o644)
    protected = live.stat() if live.exists() else None
    expected = _world(project)
    del expected[str(stage.relative_to(project))]
    _child(project, metadata, {"recover": True, "store_cut": "after", "countdown": 2}, killed=True)
    journal = "preserving" if blocker is not None else "undo_started"
    assert _inspect_copied_store(metadata, ext4_volume / "cut") == ("rolling_back", [("e1", journal)])
    assert stage.read_bytes() == payload
    _assert_terminal(project, metadata, variant, committed=False, expected=expected)
    if protected is not None:
        assert os.path.samestat(live.stat(), protected)
        assert live.stat().st_mode == protected.st_mode
    with contextlib.closing(sqlite3.connect(metadata / "atoms.db")) as db:
        result = "restored" if blocker is None else "external_drift_preserved"
        assert db.execute("SELECT state, rollback_result FROM transaction_record").fetchall() == [
            ("rolled_back", result)
        ]
