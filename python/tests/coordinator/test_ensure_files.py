"""Create-only placement through the public, lease-held command."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from pathlib import Path

import pytest

from atoms.chain.errors import PendingUnresolved
from atoms.chain.inspect import WellFormedChain
from atoms.coordinator import commands, execute
from atoms.coordinator.effects.common import EffectMismatch
from atoms.coordinator.root import _writable_recovery_lease
from atoms.core.errors import (
    PreconditionRefused,
    ProjectApprovalRefused,
    ProtocolError,
    SpecValidationError,
)
from atoms.core.recovery import CommitDecision, TransactionState
from atoms.fs import resolve
from atoms.fs.backend import Backend
from atoms.fs.linux import LinuxBackend
from atoms.fs.volume import StorageProfile
from atoms.store.connection import Store
from tests.coordinator.test_coordinator_commands import _durable_entries
from tests.coordinator.test_pending_gate import _run, _unsettle
from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of, state_of
from tests.fixtures.coordinator.coordinator_support import _enable_commands, _register
from tests.fixtures.coordinator.lifecycle_support import _cold_copy

ONE = "a/b/one"
TWO = "c/d/two"
FIRST = b"first"
SECOND = b"second"
RootArgs = tuple[Backend, str, str, StorageProfile]


def _root(coordinator_on, monkeypatch, *, nested=False) -> RootArgs:
    backend, project, metadata, storage = coordinator_on()
    if nested:
        metadata = str(Path(project) / "metadata")
    args = backend, project, metadata, storage
    _enable_commands(args, monkeypatch)
    _register(args, b"root", ())
    return args


def _ensure(args: RootArgs, *files: tuple[str, bytes]):
    items = tuple((path, state_of(data)) for path, data in files)
    return commands.ensure_files(*args, items, DictPayloads({digest_of(data): data for _, data in files}))


def _no_workspace(metadata: str) -> None:
    for name in ("staging", "work"):
        assert list((Path(metadata) / name).iterdir()) == []


def _historical_id_without_workspace(args: RootArgs) -> str:
    (Path(args[1]) / "d").mkdir()
    txid = _run(args).txid
    with _writable_recovery_lease(*args) as lease:
        store = lease._store
        with store.reopen_workspace(txid) as workspace:
            store.remove_workspace(workspace)
        assert store.read_record(txid) is not None
    _no_workspace(args[2])
    return txid


def test_fresh_items_are_created_whole_in_order(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    assert _ensure(args, (TWO, SECOND), (ONE, FIRST)) == (TWO, ONE)
    for path, data in ((ONE, FIRST), (TWO, SECOND)):
        file = Path(args[1]) / path
        assert file.read_bytes() == data
        assert stat.S_IMODE(file.stat().st_mode) == 0o644


def test_present_matching_items_create_nothing(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    assert _ensure(args, (ONE, FIRST), (TWO, SECOND)) == (ONE, TWO)
    assert _ensure(args, (ONE, FIRST), (TWO, SECOND)) == ()


@pytest.mark.parametrize("flush_parent", ["staging", "work"])
def test_acquisition_flush_failure_removes_both_workspaces(
    coordinator_on, monkeypatch, flush_parent
):
    args = _root(coordinator_on, monkeypatch)
    parent = (Path(args[2]) / flush_parent).stat()
    flush = LinuxBackend.flush_directory
    failure = OSError(errno.EIO, "workspace parent flush failed")
    failed = False

    def fail_once(self, fd):
        nonlocal failed
        if not failed and os.path.samestat(os.fstat(fd), parent):
            failed = True
            raise failure
        flush(self, fd)

    monkeypatch.setattr(LinuxBackend, "flush_directory", fail_once)
    with pytest.raises(OSError) as caught:
        _ensure(args, (ONE, FIRST))
    assert caught.value is failure
    _no_workspace(args[2])
    assert not (Path(args[1]) / ONE).exists()
    assert _ensure(args, (ONE, FIRST)) == (ONE,)


def test_second_workspace_mkdir_failure_preserves_the_foreign_occupant(
    coordinator_on, monkeypatch
):
    args = _root(coordinator_on, monkeypatch)
    metadata = Path(args[2])
    work = (metadata / "work").stat()
    mkdir = LinuxBackend.mkdir_child
    foreign = None

    def foreign_mkdir(self, fd, name, mode):
        nonlocal foreign
        if os.path.samestat(os.fstat(fd), work):
            foreign = metadata / "work" / name
            foreign.mkdir()
        mkdir(self, fd, name, mode)

    monkeypatch.setattr(LinuxBackend, "mkdir_child", foreign_mkdir)
    with pytest.raises(FileExistsError):
        _ensure(args, (ONE, FIRST))
    assert foreign is not None and foreign.is_dir()
    assert list((metadata / "staging").iterdir()) == []
    assert not (Path(args[1]) / ONE).exists()


def test_ensure_refuses_when_all_id_attempts_hit_retained_history(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    historical = _historical_id_without_workspace(args)
    monkeypatch.setattr(commands, "_new_txid", lambda: historical)

    with pytest.raises(PreconditionRefused, match="no usable.*ID"):
        _ensure(args, (ONE, FIRST))
    _no_workspace(args[2])
    assert not (Path(args[1]) / ONE).exists()


def test_a_present_file_is_not_compared_by_mode(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    _ensure(args, (ONE, FIRST))
    file = Path(args[1]) / ONE
    file.chmod(0o444)
    assert _ensure(args, (ONE, FIRST)) == ()
    assert stat.S_IMODE(file.stat().st_mode) == 0o444


def test_partly_present_list_creates_only_the_missing(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    _ensure(args, (TWO, SECOND))
    assert _ensure(args, (ONE, FIRST), (TWO, SECOND)) == (ONE,)


def test_an_empty_file_and_a_three_mebibyte_file(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    large = bytes(range(256)) * (3 * 1024 * 1024 // 256)
    files = ((ONE, b""), (TWO, large))
    assert _ensure(args, *files) == (ONE, TWO)
    assert (Path(args[1]) / ONE).read_bytes() == b""
    assert (Path(args[1]) / TWO).read_bytes() == large
    assert _ensure(args, *files) == ()


@pytest.mark.parametrize("occupant", [b"sixbyt", b"different length"], ids=["hash", "length"])
def test_existing_mismatch_refuses_and_leaves_the_file(coordinator_on, monkeypatch, occupant):
    args = _root(coordinator_on, monkeypatch)
    root = Path(args[1])
    _ensure(args, (TWO, occupant))
    with pytest.raises(commands.EnsureRefused) as caught:
        _ensure(args, (ONE, FIRST), (TWO, SECOND), ("unreached/leaf", b"later"))
    assert caught.value.path == TWO
    assert caught.value.reason is commands.EnsureRefusal.EXISTING_MISMATCH
    assert (root / ONE).read_bytes() == FIRST
    assert (root / TWO).read_bytes() == occupant
    assert not (root / "unreached").exists()


@pytest.mark.parametrize("kind", ["directory", "symlink", "fifo", "bucket-file", "hardlink"])
def test_wrong_kind_or_second_link_refuses(coordinator_on, monkeypatch, kind):
    args = _root(coordinator_on, monkeypatch)
    root = Path(args[1])
    target = root / ONE
    if kind == "bucket-file":
        target.parent.parent.mkdir()
        target.parent.write_bytes(FIRST)
    else:
        target.parent.mkdir(parents=True)
        if kind == "directory":
            target.mkdir()
        elif kind == "symlink":
            target.symlink_to("missing")
        elif kind == "fifo":
            os.mkfifo(target)
        else:
            target.write_bytes(FIRST)
            (root / "other").hardlink_to(target)
    with pytest.raises(commands.EnsureRefused) as caught:
        _ensure(args, (ONE, FIRST))
    assert caught.value.path == ONE
    assert caught.value.reason is commands.EnsureRefusal.NOT_REGULAR
    if kind == "hardlink":
        assert target.read_bytes() == (root / "other").read_bytes() == FIRST
        assert target.stat().st_nlink == 2
    elif kind == "bucket-file":
        assert target.parent.read_bytes() == FIRST


def test_a_payload_that_is_not_the_declared_bytes_refuses(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    with pytest.raises(commands.EnsureRefused) as caught:
        commands.ensure_files(*args, ((ONE, state_of(FIRST)),), DictPayloads({digest_of(FIRST): SECOND}))
    assert caught.value.reason is commands.EnsureRefusal.PAYLOAD_MISMATCH
    assert not (Path(args[1]) / ONE).exists()
    _no_workspace(args[2])


def test_an_unsettled_chain_refuses_with_its_targets_untouched(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    root = Path(args[1])
    (root / "d").mkdir()
    _run(args)
    _unsettle(args[1])

    def unexpected_workspace(*_):
        pytest.fail("ensure_files created a workspace before checking pending work")

    monkeypatch.setattr(Store, "create_workspace", unexpected_workspace)
    with pytest.raises(PendingUnresolved):
        _ensure(args, (ONE, FIRST))
    assert not (root / "a").exists()


@pytest.mark.parametrize("target", ["metadata", "metadata/undeclared/file"])
def test_a_target_at_or_beneath_a_nested_metadata_root_refuses(coordinator_on, monkeypatch, target):
    args = _root(coordinator_on, monkeypatch, nested=True)
    with pytest.raises(ProjectApprovalRefused, match="metadata root"):
        _ensure(args, (target, FIRST))
    assert not (Path(args[2]) / "undeclared").exists()
    _no_workspace(args[2])


@pytest.mark.parametrize("mounted", ["a", ONE], ids=["ancestor", "leaf"])
def test_a_component_or_leaf_on_another_mount_refuses(coordinator_on, monkeypatch, mounted):
    args = _root(coordinator_on, monkeypatch)
    root = Path(args[1])
    (root / ONE).parent.mkdir(parents=True)
    (root / ONE).write_bytes(FIRST)
    identity = (root / mounted).stat().st_ino
    read_mount_id = resolve.read_mount_id

    def mount_id(fd):
        real = read_mount_id(fd)
        return real + (os.fstat(fd).st_ino == identity)

    open_child_directory = LinuxBackend.open_child_directory

    def open_child(self, fd, name):
        if mounted == "a" and name == "a":
            # Model openat2's RESOLVE_NO_XDEV refusal at the traversal boundary.
            raise OSError(errno.EXDEV, "mount boundary")
        return open_child_directory(self, fd, name)

    monkeypatch.setattr(resolve, "read_mount_id", mount_id)
    monkeypatch.setattr(LinuxBackend, "open_child_directory", open_child)
    with pytest.raises(ProjectApprovalRefused, match="mount"):
        _ensure(args, (ONE, FIRST))
    assert (root / ONE).read_bytes() == FIRST


@pytest.mark.parametrize("target", [ONE, "/absolute", "bad//path", "bad/.#~reserved/leaf"])
def test_malformed_scratch_and_duplicate_paths_refuse_before_any_write(coordinator_on, monkeypatch, target):
    args = _root(coordinator_on, monkeypatch)
    root = Path(args[1])
    before = (sorted(p.name for p in root.iterdir()), _durable_entries(args[1]))
    with pytest.raises(SpecValidationError):
        _ensure(args, (ONE, FIRST), (target, FIRST))
    assert (sorted(p.name for p in root.iterdir()), _durable_entries(args[1])) == before
    _no_workspace(args[2])


def test_a_root_that_is_not_writable_refuses(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    project, metadata = _cold_copy(args, monkeypatch, "ensure")
    with pytest.raises(PreconditionRefused, match="writability"):
        _ensure((args[0], project, metadata, args[3]), (ONE, FIRST))
    assert not (Path(project) / "a").exists()


@pytest.mark.parametrize("occupant", [FIRST, SECOND], ids=["matching", "different"])
def test_a_file_appearing_at_the_path_before_publish_is_verified_not_replaced(coordinator_on, monkeypatch, occupant):
    args = _root(coordinator_on, monkeypatch)
    transfer = LinuxBackend.transfer_noclobber

    def occupy(self, src_fd, src, dst_fd, dst):
        if dst == "one":
            (Path(args[1]) / ONE).write_bytes(occupant)
        return transfer(self, src_fd, src, dst_fd, dst)

    monkeypatch.setattr(LinuxBackend, "transfer_noclobber", occupy)
    if occupant == FIRST:
        assert _ensure(args, (ONE, FIRST)) == ()
    else:
        with pytest.raises(commands.EnsureRefused) as caught:
            _ensure(args, (ONE, FIRST))
        assert caught.value.reason is commands.EnsureRefusal.EXISTING_MISMATCH
    assert (Path(args[1]) / ONE).read_bytes() == occupant
    _no_workspace(args[2])


def test_a_published_file_replaced_before_readback_fails(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    transfer = LinuxBackend.transfer_noclobber

    def replace(self, src_fd, src, dst_fd, dst):
        transfer(self, src_fd, src, dst_fd, dst)
        if dst == "one":
            target = Path(args[1]) / ONE
            target.unlink()
            target.write_bytes(FIRST)

    monkeypatch.setattr(LinuxBackend, "transfer_noclobber", replace)
    with pytest.raises(EffectMismatch, match="verify_identity"):
        _ensure(args, (ONE, FIRST))


def test_the_call_adds_no_chain_entry_on_a_quiet_root(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    before = _durable_entries(args[1])
    assert _ensure(args, (ONE, FIRST)) == (ONE,)
    assert _durable_entries(args[1]) == before


def test_recovery_on_entry_may_append_but_the_call_adds_nothing_of_its_own(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    (Path(args[1]) / "d").mkdir()

    def cut(lease, approved, table, chain_fd):
        with lease._store.transaction() as txn:
            txn.set_commit_decision(approved.txid, CommitDecision.COMMITTED)
            txn.set_transaction_state(approved.txid, TransactionState.COMMITTED)
        raise RuntimeError("cut after committed")

    with monkeypatch.context() as fault:
        fault.setattr(execute, "finalize_commit", cut)
        with pytest.raises(RuntimeError, match="cut after committed"):
            _run(args)
    pending = commands.inspect_chain_detached(LinuxBackend(), args[1])
    assert type(pending) is WellFormedChain and len(pending.pending) == 1
    before = _durable_entries(args[1])
    assert _ensure(args, (ONE, FIRST)) == (ONE,)
    after = _durable_entries(args[1])
    assert before.items() <= after.items()
    assert len(after) == len(before) + 1
    settled = commands.inspect_chain_detached(LinuxBackend(), args[1])
    assert type(settled) is WellFormedChain and settled.pending == ()


def test_one_lease_per_call(coordinator_on, monkeypatch):
    args = _root(coordinator_on, monkeypatch)
    original = commands._writable_recovery_lease
    entries = 0

    @contextlib.contextmanager
    def counted(*lease_args):
        nonlocal entries
        entries += 1
        with original(*lease_args) as lease:
            yield lease

    monkeypatch.setattr(commands, "_writable_recovery_lease", counted)
    assert _ensure(args, (ONE, FIRST), (TWO, SECOND)) == (ONE, TWO)
    assert entries == 1


@pytest.mark.parametrize("present", [False, True])
def test_invalid_creation_mode_refuses_before_opening_or_creating_target(
    coordinator_on, monkeypatch, present
):
    args = _root(coordinator_on, monkeypatch)
    target = Path(args[1]) / ONE
    if present:
        _ensure(args, (ONE, FIRST))
    backend, project, metadata, storage = args
    with pytest.raises(SpecValidationError):
        commands.ensure_files(
            backend, project, metadata, storage,
            ((ONE, state_of(FIRST, 0o100644)),),
            DictPayloads({digest_of(FIRST): FIRST}),
        )
    if present:
        assert target.read_bytes() == FIRST
    else:
        assert not target.exists()
    _no_workspace(metadata)


def test_invalid_staging_write_propagates_protocol_error_without_transfer(
    coordinator_on, monkeypatch
):
    args = _root(coordinator_on, monkeypatch)
    transfers_after_stall: list[tuple[str, str]] = []
    published: list[tuple[str, str]] = []
    stalled = False
    real_write = LinuxBackend.write
    real_transfer = LinuxBackend.transfer_noclobber

    def stall_staging_write(self, fd, data):
        nonlocal stalled
        if data == FIRST:
            stalled = True
            return 0
        return real_write(self, fd, data)

    def record_transfer(self, src_fd, src, dst_fd, dst):
        if stalled:
            transfers_after_stall.append((src, dst))
        if dst == "one":
            published.append((src, dst))
        return real_transfer(self, src_fd, src, dst_fd, dst)

    monkeypatch.setattr(LinuxBackend, "write", stall_staging_write)
    monkeypatch.setattr(LinuxBackend, "transfer_noclobber", record_transfer)
    with pytest.raises(ProtocolError, match="valid forward step"):
        _ensure(args, (ONE, FIRST))
    assert stalled is True
    assert transfers_after_stall == []
    assert published == []
    assert not (Path(args[1]) / ONE).exists()
    _no_workspace(args[2])
