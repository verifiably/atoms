"""Recording one consumer act: one root under cut, bystanders excluded, refusals raised."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

import pytest

import atoms.persistence_cut.workload as workload_module
from atoms.coordinator import execute
from atoms.fs.lock import acquire_project_lock
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    CutRoot,
    Recording,
    RecordingRefused,
    Workload,
    WorkspaceRefused,
    allocate_workspace,
    record,
)
from atoms.persistence_cut import workspace as workspace_module
from atoms.persistence_cut.judge import world_digest, world_tree
from atoms.persistence_cut.recorder import (
    BYSTANDER,
    ROOT,
    UNDECLARED,
    Origin,
    RecordingCutBackend,
    RootUnderCutBackend,
    snapshot_seed,
)
from atoms.persistence_cut.sabotage import Sabotage
from atoms.persistence_cut.state import durable_state
from atoms.persistence_cut.stream import DB_FAMILY, Commit, Mutation, Seed, Stream
from atoms.persistence_cut.workspace import DirectoryIdentity, held_directories
from atoms.store.connection import Store
from tests.persistence_cut import publisher

VARIANTS = ("clean", "known-halts")
FILES = {"a.txt": b"alpha", "b.txt": b"beta", "c.txt": b"gamma"}
NEXT = "next"

_SHARED = "the caller's own value"
# A descriptor the engine opened itself and only hands the backend to close (path
# resolution observes an entry through one).
_ELSEWHERE = ("<not opened through the backend>", 0)

_OPENERS = frozenset(
    {
        "open_child_directory",
        "open_directory_handle",
        "open_existing",
        "open_regular_nofollow",
        "create_exclusive",
        "create_or_open",
    }
)
_MUTATORS = frozenset(
    {
        "create_exclusive",
        "mkdir_child",
        "symlink_child",
        "unlink_child",
        "rmdir_child",
        "transfer_noclobber",
        "exchange",
        "link_anchor",
        "write",
        "set_mode",
        "set_marker_xattr",
        "repair_entry_mode",
    }
)


class SeamLog:
    """A backend beneath the recorder that notes every call reaching it as `(method,
    path, opening)`: the path its descriptor was opened at and the number of that
    opening, which tells two descriptors on one file apart. It is what really passed the
    seam, whatever the stream kept."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._open: dict[int, tuple[str, int]] = {}
        self._openings = 0
        self.calls: list[tuple[str, str, int]] = []

    def _opened(self, fd: int, path: str) -> tuple[str, int]:
        self._openings += 1
        self._open[fd] = (path, self._openings)
        return self._open[fd]

    def __getattr__(self, name: str):
        method = getattr(self._inner, name)

        def call(*args, **kwargs):
            result = method(*args, **kwargs)
            if name == "open_root":
                seen = self._opened(result, args[0])
            elif name in _OPENERS:
                seen = self._opened(result, f"{self._open[args[0]][0]}/{args[1]}")
            elif name == "close_fd":
                seen = self._open.pop(args[0], _ELSEWHERE)
            else:
                seen = self._open.get(args[0], _ELSEWHERE)
            self.calls.append((name, *seen))
            return result

        return call

    def named(self) -> list[tuple[str, str]]:
        return [(name, path) for name, path, _opening in self.calls]


def _seeded(volume: Path, variant: publisher.Variant):
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant=variant)
    return workspace, root, bystander


def _stand_in(workspace, root, bystander, *, variant: publisher.Variant, act=None) -> Workload:
    def publish(backend):
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant=variant)

    return Workload(
        name=f"stand-in-{variant}",
        workspace=workspace,
        root=root,
        bystanders=(bystander,),
        act=publish if act is None else act,
    )


def _record(workload: Workload, *, backend=None, sabotage=None) -> Recording:
    # A patcher made for this one call: `record` undoes all of it before returning.
    return record(
        workload,
        backend=select_backend() if backend is None else backend,
        patcher=pytest.MonkeyPatch(),
        sabotage=sabotage,
    )


def _txids(root: CutRoot) -> list[str]:
    database = root.metadata_root / "atoms.db"
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return [row[0] for row in connection.execute("SELECT txid FROM transaction_record ORDER BY rowid")]


def _refused_before_the_act(workload_for, match: str) -> None:
    """`record` refuses a placement before the act runs or anything is patched."""
    ran: list[str] = []
    transaction = Store.transaction

    with pytest.raises(RecordingRefused, match=match):
        _record(workload_for(lambda backend: ran.append("ran")))

    assert ran == []
    assert Store.transaction is transaction


# --- the stand-in, in both variants ------------------------------------------------


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_seed_holds_an_earlier_settled_transaction(ext4_volume, variant):
    _workspace, root, bystander = _seeded(ext4_volume, variant)

    assert len(_txids(root)) == 1
    assert _txids(bystander) == []
    assert stat.S_IMODE((root.project_root / publisher.SEED_FILE).stat().st_mode) == publisher.FILE_MODE[variant]
    # The clean seed publishes no pointer, so the act creates it; the known-halts seed
    # publishes the one the act replaces.
    assert publisher.read_pointer(root) == (None if variant == "clean" else publisher.SEED_POINTER)


@pytest.mark.parametrize(("variant", "mode"), [("clean", 0o600), ("known-halts", 0o644)])
def test_the_stand_in_publishes_its_files_and_pointer_at_the_variants_mode(ext4_volume, variant, mode):
    workspace, root, bystander = _seeded(ext4_volume, variant)
    before = {child.name for child in root.project_root.iterdir()}

    _record(_stand_in(workspace, root, bystander, variant=variant))

    assert publisher.read_pointer(root) == NEXT
    assert stat.S_IMODE((root.project_root / publisher.POINTER).stat().st_mode) == mode
    published = {child.name for child in root.project_root.iterdir()} - before
    created = [name for name in published if (root.project_root / name).is_dir()]
    assert len(created) == 1, "one directory the act creates"
    assert published - {publisher.POINTER} == {created[0], "b.txt", "c.txt"}
    run = root.project_root / created[0]
    assert [child.name for child in run.iterdir()] == ["a.txt"]
    for path, content in ((run / "a.txt", b"alpha"), (root.project_root / "b.txt", b"beta")):
        assert path.read_bytes() == content
        assert stat.S_IMODE(path.stat().st_mode) == mode


def test_the_created_directory_takes_a_name_new_on_every_run(ext4_volume):
    names = []
    for _ in range(2):
        workspace, root, bystander = _seeded(ext4_volume, "known-halts")
        before = {child.name for child in root.project_root.iterdir()}
        _record(_stand_in(workspace, root, bystander, variant="known-halts"))
        # The seed already holds the engine's chain directory; the act adds one more.
        names.extend(
            child.name
            for child in root.project_root.iterdir()
            if child.is_dir() and child.name not in before
        )

    assert len(names) == 2
    assert names[0] != names[1]


def test_read_pointer_enters_a_lease_before_it_reads(ext4_volume, monkeypatch):
    _workspace, root, _bystander = _seeded(ext4_volume, "known-halts")
    entered = []
    enter = publisher._enter_lease

    def entering(backend, entered_root):
        enter(backend, entered_root)
        entered.append(entered_root)
        # Whatever the lease entry leaves is what the reader must see.
        (root.project_root / publisher.POINTER).write_text("after the lease", encoding="utf-8")

    monkeypatch.setattr(publisher, "_enter_lease", entering)

    assert publisher.read_pointer(root) == "after the lease"
    assert entered == [root]


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_stand_in_holds_the_roots_lock_before_and_after_its_transaction(ext4_volume, variant):
    workspace, root, bystander = _seeded(ext4_volume, variant)
    log = SeamLog(select_backend())

    _record(_stand_in(workspace, root, bystander, variant=variant), backend=log)

    lock = f"{root.metadata_root}/lock"
    project = str(root.project_root)
    holds: list[tuple[int, int]] = []
    acquired: dict[int, int] = {}
    writes = []
    for index, (name, path, opening) in enumerate(log.calls):
        if path == lock and name == "lock_exclusive":
            acquired[opening] = index
        elif path == lock and name == "close_fd" and opening in acquired:
            # The hold ends when the descriptor that took the lock closes, not when a
            # second descriptor on the lock file does.
            holds.append((acquired.pop(opening), index))
        elif name in _MUTATORS and (path == project or path.startswith(project + "/")):
            writes.append(index)
    assert not acquired, "a lock descriptor was never closed"
    assert writes, "the transaction wrote nothing into the project root"
    first, last = writes[0], writes[-1]
    enclosing = [hold for hold in holds if hold[0] < first and last < hold[1]]
    assert len(enclosing) == 1, "one hold encloses the whole transaction"
    assert [hold for hold in holds if hold[1] < first], "no hold released before the transaction"
    assert [hold for hold in holds if last < hold[0]], "no hold taken after the transaction"


# --- what a recording carries --------------------------------------------------------


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_act_is_recorded_once_between_the_live_seed_and_final_worlds(ext4_volume, variant):
    workspace, root, bystander = _seeded(ext4_volume, variant)
    seed_world = world_digest(root.project_root, root.metadata_root)
    runs = []

    def act(backend):
        runs.append(backend)
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant=variant)

    workload = _stand_in(workspace, root, bystander, variant=variant, act=act)
    recording = _record(workload)

    assert len(runs) == 1
    assert recording.workload is workload
    assert recording.error is None
    assert recording.first_cut == 1
    seed = recording.stream.events[0]
    assert type(seed) is Seed
    assert recording.seed_digest == seed.world_digest == seed_world
    assert recording.final_digest == world_digest(root.project_root, root.metadata_root)
    assert recording.final_digest == recording.stream.final_world_digest
    assert recording.final_digest != recording.seed_digest
    assert [commit.label for commit in recording.stream.commits()].count("prepared") == 1


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_txid_is_the_acts_own_and_not_the_seeds(ext4_volume, variant):
    workspace, root, bystander = _seeded(ext4_volume, variant)
    earlier = _txids(root)
    assert len(earlier) == 1, "the seed holds one earlier settled transaction"

    recording = _record(_stand_in(workspace, root, bystander, variant=variant))

    assert recording.txid not in earlier
    assert recording.txid == recording.result.txid  # type: ignore[attr-defined]
    assert _txids(root) == [*earlier, recording.txid]


@pytest.mark.parametrize(
    ("variant", "kinds"),
    [
        ("clean", {"CreateDirectory", "CreateFileNoClobber"}),
        ("known-halts", {"CreateDirectory", "CreateFileNoClobber", "ReplaceFile"}),
    ],
)
def test_effect_kinds_list_the_stand_ins_kinds(ext4_volume, variant, kinds):
    workspace, root, bystander = _seeded(ext4_volume, variant)

    recording = _record(_stand_in(workspace, root, bystander, variant=variant))

    assert recording.effect_kinds == frozenset(kinds)


def test_the_recording_holds_the_identities_of_both_root_directories(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    expected = tuple(
        DirectoryIdentity(info.st_dev, info.st_ino)
        for info in (root.project_root.lstat(), root.metadata_root.lstat())
    )

    recording = _record(_stand_in(workspace, root, bystander, variant="clean"))

    assert recording.root_identities == expected
    assert held_directories(workspace) == {
        root.project_root: expected[0],
        root.metadata_root: expected[1],
    }


def test_an_error_the_act_raises_after_its_transaction_is_kept(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    failure = RuntimeError("the consumer's own error")

    def act(backend):
        publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")
        raise failure

    recording = _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    assert recording.error is failure
    assert recording.result is None
    assert recording.txid == _txids(root)[-1]


# --- bystanders (D3) ---------------------------------------------------------------


def _root_tree_tokens(stream) -> set[int]:
    """Every token that was ever an object of the root under cut's two trees."""
    tokens = set(stream.roots.values())
    for (parent, _name), token in stream.seed_entries.items():
        assert parent in tokens, "the seed walk names a parent before its children"
        tokens.add(token)
    for event in stream.events:
        if type(event) is not Mutation:
            continue
        for unit in event.units:
            if unit.key[0] == "entry" and unit.key[1] in tokens and unit.object_token is not None:
                tokens.add(unit.object_token)
    return tokens


@pytest.mark.parametrize("variant", VARIANTS)
def test_bystander_lease_traffic_is_absent_from_the_stream(ext4_volume, variant):
    workspace, root, bystander = _seeded(ext4_volume, variant)
    log = SeamLog(select_backend())

    recording = _record(_stand_in(workspace, root, bystander, variant=variant), backend=log)

    # The bystander really was entered through the seam: its lock taken, its probe
    # directory written.
    probe = f"{bystander.metadata_root}/probe"
    assert ("lock_exclusive", f"{bystander.metadata_root}/lock") in log.named()
    assert any(
        name in _MUTATORS and (path == probe or path.startswith(probe + "/"))
        for name, path in log.named()
    )
    # None of it reached the stream: no bystander object was ever given a token...
    stream = recording.stream
    for directory in (bystander.project_root, bystander.metadata_root, Path(probe)):
        info = directory.lstat()
        assert (info.st_dev, info.st_ino) not in stream.identity, directory
    # ...and no key pending at any cut concerns anything outside the root under cut.
    tokens = _root_tree_tokens(stream)
    pending_cuts = 0
    for cut in range(len(stream.events) + 1):
        pending = stream.pending_before(cut)
        pending_cuts += bool(pending)
        assert all(key[1] in tokens for key in pending), (cut, sorted(pending, key=repr))
    assert pending_cuts, "nothing was ever pending: the check compared nothing"


def test_the_root_under_cuts_own_probe_traffic_stays_in_the_stream(ext4_volume):
    # A leaf name decides nothing: the root under cut has a probe directory and a lock
    # too, and its own lease entries are part of the act.
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    recording = _record(_stand_in(workspace, root, bystander, variant="clean"))

    stream = recording.stream
    info = (root.metadata_root / "probe").lstat()
    probe = stream.identity[(info.st_dev, info.st_ino)]
    assert any(
        type(event) is Mutation and any(unit.key[:2] == ("entry", probe) for unit in event.units)
        for event in stream.events
    )


def test_a_descriptors_origin_is_where_it_was_opened_until_it_is_closed(ext4_volume):
    _workspace, root, bystander = _seeded(ext4_volume, "clean")
    inner = select_backend()
    stream = Stream()
    snapshot_seed(str(root.project_root), str(root.metadata_root), stream)
    router = RootUnderCutBackend(
        RecordingCutBackend(inner, stream),
        inner,
        root=(root.project_root, root.metadata_root),
        bystanders=[(bystander.project_root, bystander.metadata_root)],
    )

    root_fd = router.open_root(str(root.metadata_root))
    lock_fd = router.open_existing(root_fd, "lock")
    bystander_fd = router.open_root(str(bystander.metadata_root))
    probe_fd = router.open_child_directory(bystander_fd, "probe")
    try:
        assert router.origin(root_fd) == Origin(ROOT, str(root.metadata_root))
        assert router.origin(lock_fd) == Origin(ROOT, f"{root.metadata_root}/lock")
        assert router.origin(bystander_fd) == Origin(BYSTANDER, str(bystander.metadata_root))
        assert router.origin(probe_fd) == Origin(BYSTANDER, f"{bystander.metadata_root}/probe", probe=True)
        # A detached descriptor is still closed through the backend, by the same owner.
        router.detach_fd(lock_fd)
        assert router.origin(lock_fd).owner == ROOT
    finally:
        for fd in (probe_fd, bystander_fd, lock_fd, root_fd):
            router.close_fd(fd)
    assert router.origin(lock_fd).owner == UNDECLARED
    assert router.violations == []


def test_a_bystander_that_receives_a_non_probe_mutation_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        fd = backend.open_root(str(bystander.project_root))
        try:
            backend.close_fd(backend.create_exclusive(fd, "written-by-the-act", 0o600))
        finally:
            backend.close_fd(fd)
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    with pytest.raises(RecordingRefused, match=r"bystander.*create_exclusive"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


def test_creating_a_bystanders_lock_file_is_lock_traffic(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    lock = bystander.metadata_root / "lock"
    lock.unlink()

    def act(backend):
        # Lease entry opens a lock that exists; the creating acquisition is what makes a
        # root's lock file the first time the root is locked.
        with acquire_project_lock(backend, str(bystander.metadata_root)):
            pass
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    recording = _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    assert recording.error is None
    assert lock.is_file(), "the acquisition did not create the bystander's lock file"


def test_opening_a_bystanders_existing_file_is_no_mutation(ext4_volume):
    """`create_or_open` on a file that is there creates nothing."""
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    (bystander.project_root / "notes").write_bytes(b"already here")

    def act(backend):
        fd = backend.open_root(str(bystander.project_root))
        try:
            backend.close_fd(backend.create_or_open(fd, "notes", 0o600))
        finally:
            backend.close_fd(fd)
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    recording = _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    assert recording.error is None
    assert (bystander.project_root / "notes").read_bytes() == b"already here"


def test_a_write_to_a_bystanders_lock_file_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        root_fd = backend.open_root(str(bystander.metadata_root))
        try:
            lock_fd = backend.open_existing(root_fd, "lock", read_write=True)
            try:
                backend.write(lock_fd, b"not lock traffic")
            finally:
                backend.close_fd(lock_fd)
        finally:
            backend.close_fd(root_fd)
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    with pytest.raises(RecordingRefused, match=r"bystander.*/lock: write"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


def test_a_mutation_outside_every_declared_root_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    undeclared = workspace.path / "undeclared"
    undeclared.mkdir()

    def act(backend):
        fd = backend.open_root(str(undeclared))
        try:
            backend.mkdir_child(fd, "written-by-the-act", 0o700)
        finally:
            backend.close_fd(fd)
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    with pytest.raises(RecordingRefused, match=r"undeclared.*mkdir_child"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


def test_a_commit_on_the_bystanders_store_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        outcome = publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")
        # The same act again, with the two roots' places exchanged: a transaction on the
        # bystander.
        publisher.publish(backend, bystander, root, {"d.txt": b"delta"}, None, variant="clean")
        return outcome

    with pytest.raises(RecordingRefused, match=r"store other than the root's.*bystander-metadata"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


# --- how many transactions (section 6.3) -----------------------------------------------


def test_an_act_that_commits_nothing_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        publisher._enter_lease(backend, root)

    with pytest.raises(RecordingRefused, match="committed no transaction"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


def test_an_act_that_fails_before_any_transaction_is_refused_with_its_error(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    failure = RuntimeError("the consumer's own error")

    def act(backend):
        raise failure

    with pytest.raises(RecordingRefused, match="committed no transaction") as refused:
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    assert refused.value.__cause__ is failure


def test_a_refusal_names_every_reason_found(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        # Two faults in one act: a bystander written, and no transaction on the root.
        fd = backend.open_root(str(bystander.project_root))
        try:
            backend.close_fd(backend.create_exclusive(fd, "written-by-the-act", 0o600))
        finally:
            backend.close_fd(fd)

    with pytest.raises(
        RecordingRefused, match=r"bystander.*create_exclusive.*; the act committed no transaction"
    ):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))


@pytest.mark.parametrize("variant", VARIANTS)
def test_a_publisher_that_writes_the_pointer_in_an_earlier_transaction_is_refused(ext4_volume, variant):
    workspace, root, bystander = _seeded(ext4_volume, variant)

    def act(backend):
        publisher.publish(backend, root, bystander, {}, NEXT, variant=variant)
        return publisher.publish(backend, root, bystander, FILES, None, variant=variant)

    with pytest.raises(RecordingRefused, match="committed 2 transactions"):
        _record(_stand_in(workspace, root, bystander, variant=variant, act=act))


# --- placement (D2) ------------------------------------------------------------------


def test_a_root_outside_the_workspace_is_refused(ext4_volume):
    _workspace, root, bystander = _seeded(ext4_volume, "clean")
    another = allocate_workspace(ext4_volume)

    def workload_for(act):
        return Workload("outside", another, root, (bystander,), act)

    _refused_before_the_act(workload_for, "outside the workspace")


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_spelled_with_a_step_back_out_of_the_workspace_is_refused(ext4_volume, which):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    (ext4_volume / "outside").mkdir()
    directories = {"project_root": root.project_root, "metadata_root": root.metadata_root}
    # The spelling starts inside the workspace; the directory it names does not lie in it.
    directories[which] = Path(f"{root.project_root}/../../outside")

    def workload_for(act):
        return Workload("stepping out", workspace, CutRoot(**directories), (bystander,), act)

    _refused_before_the_act(workload_for, "not an absolute, normalised path")


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_the_workspace_itself_is_not_a_root_inside_it(ext4_volume, which):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    directories = {"project_root": root.project_root, "metadata_root": root.metadata_root}
    directories[which] = workspace.path

    def workload_for(act):
        return Workload("the workspace itself", workspace, CutRoot(**directories), (bystander,), act)

    _refused_before_the_act(workload_for, "not strictly inside")


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_that_is_a_symbolic_link_is_refused(ext4_volume, which):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    directories = {"project_root": root.project_root, "metadata_root": root.metadata_root}
    alias = workspace.path / "alias"
    os.symlink(directories[which], alias)
    directories[which] = alias

    def workload_for(act):
        return Workload("linked", workspace, CutRoot(**directories), (bystander,), act)

    _refused_before_the_act(workload_for, "symbolic link")


def test_a_root_reached_through_a_linked_directory_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    real = workspace.path / "real"
    real.mkdir()
    (real / "root").mkdir()
    (real / "root-metadata").mkdir()
    os.symlink(real, workspace.path / "via")
    linked = CutRoot(workspace.path / "via" / "root", workspace.path / "via" / "root-metadata")

    def workload_for(act):
        return Workload("through a link", workspace, linked, (), act)

    _refused_before_the_act(workload_for, "symbolic link")


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
@pytest.mark.parametrize("inside_of", ["project_root", "metadata_root"])
def test_a_bystander_inside_the_root_is_refused(ext4_volume, which, inside_of):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    nested = getattr(root, inside_of) / "nested"
    nested.mkdir()
    directories = {"project_root": bystander.project_root, "metadata_root": bystander.metadata_root}
    directories[which] = nested

    def workload_for(act):
        return Workload("inside", workspace, root, (CutRoot(**directories),), act)

    _refused_before_the_act(workload_for, "inside the root under cut")


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_bystander_around_the_root_is_refused(ext4_volume, which):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    directories = {"project_root": bystander.project_root, "metadata_root": bystander.metadata_root}
    directories[which] = workspace.path

    def workload_for(act):
        return Workload("around", workspace, root, (CutRoot(**directories),), act)

    _refused_before_the_act(workload_for, "around the root under cut")


def test_a_bystander_that_is_the_roots_own_directory_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def workload_for(act):
        return Workload(
            "the same", workspace, root, (CutRoot(bystander.project_root, root.metadata_root),), act
        )

    _refused_before_the_act(workload_for, "is the root under cut's own")


@pytest.mark.parametrize("inner", ["project_root", "metadata_root"])
def test_a_root_whose_own_directories_are_nested_is_refused(ext4_volume, inner):
    """A rebuild removes each of the two directories, so neither may hold the other."""
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    outer = root.metadata_root if inner == "project_root" else root.project_root
    nested = outer / "nested"
    nested.mkdir()
    directories = {"project_root": outer, "metadata_root": outer, inner: nested}

    def workload_for(act):
        return Workload("nested", workspace, CutRoot(**directories), (bystander,), act)

    _refused_before_the_act(workload_for, "metadata directory .* lies (inside|around) the root under cut")


def test_a_bystander_linked_into_the_root_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    nested = root.project_root / "nested"
    nested.mkdir()
    alias = workspace.path / "alias"
    os.symlink(nested, alias)

    def workload_for(act):
        return Workload("linked in", workspace, root, (CutRoot(alias, bystander.metadata_root),), act)

    _refused_before_the_act(workload_for, "inside the root under cut")


def test_a_workspace_this_process_did_not_allocate_is_refused(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    aside = ext4_volume / "moved-aside"
    os.rename(workspace.path, aside)
    shutil.copytree(aside, workspace.path, symlinks=True)
    ran = []

    with pytest.raises(WorkspaceRefused, match="not the directory"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=lambda backend: ran.append("ran")))

    assert ran == []


def test_a_refused_recording_keeps_no_directory_open(ext4_volume, monkeypatch):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    opened: list[int] = []
    hold = workspace_module._hold

    def noting(directory):
        found = hold(directory)
        opened.append(found.descriptor)
        return found

    monkeypatch.setattr(workspace_module, "_hold", noting)
    still_open: list[bool] = []

    def act(backend):
        still_open.extend(os.fstat(descriptor).st_nlink > 0 for descriptor in opened)

    with pytest.raises(RecordingRefused, match="committed no transaction"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    assert still_open == [True] * 4, "the root's and the bystander's directories were not held during the act"
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    assert held_directories(workspace) == {}


def test_a_refused_recording_leaves_an_earlier_one_of_the_same_root_held(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    _record(_stand_in(workspace, root, bystander, variant="clean"))
    held = held_directories(workspace)

    with pytest.raises(RecordingRefused, match="committed no transaction"):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=lambda backend: None))

    assert held_directories(workspace) == held and set(held) == {root.project_root, root.metadata_root}
    assert workspace.discard() == (bystander.project_root, bystander.metadata_root)


# --- project files that share the store's names ------------------------------------------


@pytest.mark.parametrize("name", DB_FAMILY)
def test_a_seeded_project_file_named_like_the_stores_database_is_in_every_world(ext4_volume, name):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    (root.project_root / name).write_bytes(b"the consumer's own")

    recording = _record(_stand_in(workspace, root, bystander, variant="clean"))

    stream = recording.stream
    for cut in (recording.first_cut, len(stream.events)):
        tree = durable_state(stream, cut).tree
        assert tree[f"project/{name}"][1] == b"the consumer's own"
        assert not {f"metadata/{member}" for member in DB_FAMILY} & set(tree)
    before = world_digest(root.project_root, root.metadata_root)
    assert f"project/{name}" in world_tree(root.project_root, root.metadata_root)
    (root.project_root / name).write_bytes(b"changed")
    assert world_digest(root.project_root, root.metadata_root) != before


@pytest.mark.parametrize("files", [{"atoms.db": b"nested"}, {"a.txt": b"alpha", "atoms.db": b"at the top"}], ids=["nested", "top"])
def test_a_published_file_named_like_the_stores_database_is_recorded(ext4_volume, files):
    workspace, root, bystander = _seeded(ext4_volume, "clean")

    def act(backend):
        return publisher.publish(backend, root, bystander, files, NEXT, variant="clean")

    recording = _record(_stand_in(workspace, root, bystander, variant="clean", act=act))

    tree = durable_state(recording.stream, len(recording.stream.events)).tree
    published = [value[1] for path, value in tree.items() if path.startswith("project/") and path.endswith("/atoms.db")]
    assert published == [files["atoms.db"]]


# --- the patcher and the arguments ---------------------------------------------------


def test_record_undoes_every_patch_on_the_patcher_it_was_given(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    transaction = Store.transaction
    patcher = pytest.MonkeyPatch()
    # The hazard `record` documents: a patch the caller put on the same patcher goes too.
    patcher.setattr(sys.modules[__name__], "_SHARED", "patched for the recording")
    during = []

    def act(backend):
        during.append((Store.transaction is transaction, _SHARED))
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    workload = _stand_in(workspace, root, bystander, variant="clean", act=act)
    record(workload, backend=select_backend(), patcher=patcher)

    assert during == [(False, "patched for the recording")]
    assert Store.transaction is transaction
    assert _SHARED == "the caller's own value"


def test_a_failure_after_the_placement_check_still_undoes_the_patcher(ext4_volume, monkeypatch):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    failure = OSError("the seed cannot be read")

    def failing(*_args, **_kwargs):
        raise failure

    # The seed snapshot: the first step after the placement check, before the act.
    monkeypatch.setattr(workload_module, "snapshot_seed", failing)
    patcher = pytest.MonkeyPatch()
    patcher.setattr(sys.modules[__name__], "_SHARED", "patched for the recording")
    ran: list[str] = []
    workload = _stand_in(workspace, root, bystander, variant="clean", act=lambda backend: ran.append("ran"))

    try:
        with pytest.raises(OSError) as raised:
            record(workload, backend=select_backend(), patcher=patcher)

        assert raised.value is failure
        assert ran == []
        assert _SHARED == "the caller's own value", "record left the patcher it was given in place"
    finally:
        patcher.undo()


@pytest.mark.parametrize("refused", ["arguments", "placement"])
def test_a_refusal_of_the_arguments_or_the_placement_leaves_the_patcher_alone(ext4_volume, refused):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    patcher = pytest.MonkeyPatch()
    patcher.setattr(sys.modules[__name__], "_SHARED", "patched by the caller")
    ran: list[str] = []

    def act(backend):
        ran.append("ran")

    try:
        if refused == "arguments":
            workload = _stand_in(workspace, root, bystander, variant="clean", act=act)
            with pytest.raises(ValueError, match="fail_effect"):
                record(workload, backend=select_backend(), patcher=patcher, fail_effect=-1)
        else:
            outside = Workload("outside", allocate_workspace(ext4_volume), root, (bystander,), act)
            with pytest.raises(RecordingRefused, match="outside the workspace"):
                record(outside, backend=select_backend(), patcher=patcher)

        assert ran == []
        assert _SHARED == "patched by the caller", "record undid a patcher it had installed nothing on"
    finally:
        patcher.undo()
    assert _SHARED == "the caller's own value"


def test_a_refused_recording_leaves_no_patch_behind(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    transaction = Store.transaction

    with pytest.raises(RecordingRefused):
        _record(_stand_in(workspace, root, bystander, variant="clean", act=lambda backend: None))

    assert Store.transaction is transaction


def test_a_failed_effect_leaves_no_patch_behind(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    apply = execute._apply_effect

    recording = record(
        _stand_in(workspace, root, bystander, variant="clean"),
        backend=select_backend(),
        patcher=pytest.MonkeyPatch(),
        fail_effect=0,
    )

    assert isinstance(recording.error, OSError)
    assert execute._apply_effect is apply


def test_a_sabotage_arm_is_installed_for_the_recording(ext4_volume):
    workspace, root, bystander = _seeded(ext4_volume, "clean")
    arm = Sabotage(
        name="withheld-decision",
        scenario="stand-in",
        marker="stale-commit",
        cut_label="committed",
        check=lambda designated: False,
        stale_commit="committed",
    )

    recording = _record(_stand_in(workspace, root, bystander, variant="clean"), sabotage=arm)

    stream = recording.stream
    assert stream.stale_commits == 1
    commits = [event for event in stream.events if type(event) is Commit]
    decided = next(index for index, commit in enumerate(commits) if commit.label == "committed")
    # The decision's own backup is withheld: its commit carries the one before it.
    assert commits[decided].backup_id == commits[decided - 1].backup_id
    assert commits[decided + 1].backup_id == commits[decided].backup_id + 1
