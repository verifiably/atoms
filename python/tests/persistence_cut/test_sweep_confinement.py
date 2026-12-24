"""Confinement of the destructive steps: a rebuild and a discard touch only the two
directories of a root the harness recorded, inside the workspace it allocated, and refuse
before anything changes when either is no longer what it holds."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    CutRoot,
    Recording,
    Workload,
    WorkspaceRefused,
    allocate_workspace,
    record,
)
from atoms.persistence_cut import rebuild as rebuild_module
from atoms.persistence_cut.judge import world_digest
from atoms.persistence_cut.sweep import fresh_roots
from atoms.persistence_cut.workspace import MARKER_NAME, Workspace
from tests.persistence_cut import publisher
from tests.persistence_cut.test_sweep import FILES, NEXT, cells_at, recorded, swept, swept_cells

SENTINEL = b"not the harness's to touch"


def _sentinel(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "sentinel"
    path.write_bytes(SENTINEL)
    return path


def _digest(root: CutRoot) -> str:
    return world_digest(root.project_root, root.metadata_root)


def _sweep(recording: Recording) -> object:
    return swept(recording)


def _discard(recording: Recording) -> object:
    return recording.workload.workspace.discard()


STEPS = pytest.mark.parametrize("step", [_sweep, _discard], ids=["sweep", "discard"])


def _refused(step: Callable[[Recording], object], recording: Recording, match: str) -> None:
    with pytest.raises(WorkspaceRefused, match=match):
        step(recording)


# --- a root that is no longer the directory the harness holds -----------------------------


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_swapped_for_a_link_to_an_outside_directory_is_refused(ext4_volume, step, which):
    recording = recorded(ext4_volume)
    root = recording.workload.root
    directory: Path = getattr(root, which)
    outside = ext4_volume / "outside"
    sentinel = _sentinel(outside)
    aside = ext4_volume / "moved-aside"
    os.rename(directory, aside)
    os.symlink(outside, directory)
    partner = root.metadata_root if which == "project_root" else root.project_root
    before = sorted(path.name for path in partner.iterdir())

    _refused(step, recording, "symbolic link")

    assert sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in outside.iterdir()) == ["sentinel"]
    assert os.path.islink(directory)
    assert sorted(path.name for path in partner.iterdir()) == before
    assert aside.is_dir()


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_directory_swapped_for_an_ordinary_directory_is_refused(ext4_volume, step, which):
    """The directory is moved aside and an ordinary one made at its path: no link, the
    right place, and not the directory the harness recorded. Its partner, which is still
    the recorded directory, must be left as it was too."""
    recording = recorded(ext4_volume)
    root = recording.workload.root
    directory: Path = getattr(root, which)
    partner = root.metadata_root if which == "project_root" else root.project_root
    aside = ext4_volume / "moved-aside"
    os.rename(directory, aside)
    sentinel = _sentinel(directory)
    partner_sentinel = _sentinel(partner)
    partner_before = sorted(path.name for path in partner.iterdir())

    _refused(step, recording, "not the directory the harness")

    assert sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in directory.iterdir()) == ["sentinel"]
    assert partner_sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in partner.iterdir()) == partner_before
    assert aside.is_dir()


def _recreated_with_the_same_inode(directory: Path) -> bool:
    """Remove `directory` and put a new, empty one at its path, with the removed
    directory's inode number when the filesystem will give it out again.

    ext4 hands a freed inode number to the next directory made nearby, so a comparison of
    device and inode alone takes the new directory for the old one. Returns whether the
    number was reused.
    """
    removed = os.lstat(directory).st_ino
    shutil.rmtree(directory)
    tried: list[Path] = []
    reused = False
    for attempt in range(64):
        candidate = directory.with_name(f"{directory.name}.candidate-{attempt}")
        os.mkdir(candidate)
        if os.lstat(candidate).st_ino == removed:
            os.rename(candidate, directory)
            reused = True
            break
        tried.append(candidate)
    for candidate in tried:
        os.rmdir(candidate)
    if not reused:
        os.mkdir(directory)
    return reused


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_directory_recreated_at_its_path_is_refused_whatever_inode_it_gets(ext4_volume, step, which):
    """A directory something else removed and made again is not the one the harness holds,
    even where the filesystem would give the new one the old one's device and inode."""
    recording = recorded(ext4_volume)
    directory: Path = getattr(recording.workload.root, which)

    _recreated_with_the_same_inode(directory)
    sentinel = _sentinel(directory)

    _refused(step, recording, "not the directory the harness")

    assert sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in directory.iterdir()) == ["sentinel"]


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_root_directory_removed_by_anything_but_the_harness_is_refused(ext4_volume, step, which):
    recording = recorded(ext4_volume)
    root = recording.workload.root
    directory: Path = getattr(root, which)
    partner = root.metadata_root if which == "project_root" else root.project_root
    partner_sentinel = _sentinel(partner)
    shutil.rmtree(directory)

    _refused(step, recording, "removed by something other than the harness")

    assert not directory.exists()
    assert partner_sentinel.read_bytes() == SENTINEL


def test_a_root_directory_replaced_during_the_act_is_refused(ext4_volume):
    """The act publishes, then removes the project root and makes another at its path. The
    harness held the directory open from before the act, so the new one cannot carry its
    inode and is refused with what is in it left alone."""
    workspace = allocate_workspace(ext4_volume)
    root, bystander = publisher.build_seed(workspace, variant="clean")

    def act(backend):
        outcome = publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")
        _recreated_with_the_same_inode(root.project_root)
        _sentinel(root.project_root)
        return outcome

    workload = Workload("replaced", workspace, root, (bystander,), act)

    with pytest.raises(WorkspaceRefused, match="not the directory the harness"):
        record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())

    assert (root.project_root / "sentinel").read_bytes() == SENTINEL


@STEPS
def test_a_directory_made_where_the_harness_removed_its_own_is_refused(ext4_volume, monkeypatch, step):
    """A rebuild removed both directories and could make neither. What something else then
    puts at one of the paths is not the harness's, though the harness holds that path."""
    recording = recorded(ext4_volume)
    root = recording.workload.root

    def failing(directory: Path, mode: int) -> None:
        raise OSError("no room for a directory")

    with monkeypatch.context() as patch:
        patch.setattr(rebuild_module, "make_directory", failing)
        with pytest.raises(OSError, match="no room for a directory"):
            swept(recording)
    assert not root.project_root.exists() and not root.metadata_root.exists()
    sentinel = _sentinel(root.project_root)

    _refused(step, recording, "something else made this")

    assert sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in root.project_root.iterdir()) == ["sentinel"]


# --- a removal that has to open directories up ----------------------------------------------


def _sweep_one_cell(recording: Recording) -> object:
    return swept_cells(recording, cells_at(recording, "file-1-done")[:1])


@pytest.mark.parametrize("step", [_sweep_one_cell, _discard], ids=["sweep", "discard"])
def test_a_removal_leaves_the_mode_of_a_directory_a_link_points_to(ext4_volume, step):
    """A directory whose mode denies its own removal is opened up and removed. A link in
    it goes with it, and the directory outside the workspace that the link names is not
    opened up."""
    recording = recorded(ext4_volume)
    root = recording.workload.root
    outside = ext4_volume / "outside"
    sentinel = _sentinel(outside)
    os.chmod(outside, 0o555)
    sealed = root.project_root / "sealed"
    sealed.mkdir()
    os.symlink(outside, sealed / "latest")
    os.chmod(sealed, 0o500)

    step(recording)

    assert not sealed.exists(), "the sealed directory was not removed"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o555
    assert sentinel.read_bytes() == SENTINEL


# --- a bystander that came to overlap the root ---------------------------------------------


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
@pytest.mark.parametrize("linked", [False, True], ids=["moved", "moved-and-linked"])
def test_a_bystander_moved_inside_the_root_after_recording_is_refused(ext4_volume, step, linked, which):
    recording = recorded(ext4_volume)
    root = recording.workload.root
    bystander = recording.workload.bystanders[0]
    sentinel = _sentinel(bystander.project_root)
    inside = getattr(root, which) / "bystander"
    os.rename(bystander.project_root, inside)
    if linked:
        os.symlink(inside, bystander.project_root)
    before = _digest(root)

    _refused(step, recording, "bystander")

    assert (inside / sentinel.name).read_bytes() == SENTINEL
    assert _digest(root) == before


@STEPS
@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_bystander_replaced_at_its_path_is_refused(ext4_volume, step, which):
    """The bystander is moved into a directory the harness removes, and an ordinary
    directory is made where it was: the path is there and overlaps nothing, and is not
    the bystander."""
    recording = recorded(ext4_volume)
    root = recording.workload.root
    bystander = recording.workload.bystanders[0]
    sentinel = _sentinel(bystander.project_root)
    inside = getattr(root, which) / "bystander"
    os.rename(bystander.project_root, inside)
    bystander.project_root.mkdir()
    before = _digest(root)

    _refused(step, recording, "bystander")

    assert (inside / sentinel.name).read_bytes() == SENTINEL
    assert _digest(root) == before


def test_a_bystander_replaced_during_the_act_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    root, bystander = publisher.build_seed(workspace, variant="clean")
    _sentinel(bystander.project_root)
    inside = root.project_root / "bystander"

    def act(backend):
        outcome = publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")
        os.rename(bystander.project_root, inside)
        bystander.project_root.mkdir()
        return outcome

    workload = Workload("replaced", workspace, root, (bystander,), act)

    with pytest.raises(WorkspaceRefused, match="bystander"):
        record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())

    assert (inside / "sentinel").read_bytes() == SENTINEL


# --- a workspace that is no longer the one this process allocated ---------------------------


@STEPS
def test_a_workspace_recreated_at_its_path_is_refused(ext4_volume, step):
    recording = recorded(ext4_volume)
    workspace = recording.workload.workspace
    sentinel = _sentinel(workspace.path / "sibling")
    aside = ext4_volume / "moved-aside"
    os.rename(workspace.path, aside)
    shutil.copytree(aside, workspace.path, symlinks=True)
    before = _digest(recording.workload.root)

    _refused(step, recording, "not the directory this process allocated")

    assert sentinel.read_bytes() == SENTINEL
    assert (workspace.path / MARKER_NAME).is_file()
    assert _digest(recording.workload.root) == before


@STEPS
def test_a_step_from_a_child_process_is_refused(ext4_volume, step):
    """A workspace is valid only in the process that allocated it. The child is a fork,
    the one way a `Workspace` reaches another process; it runs the step and nothing else,
    with an emptied environment, and answers through its exit status alone."""
    recording = recorded(ext4_volume)
    sentinel = _sentinel(recording.workload.workspace.path / "sibling")
    before = _digest(recording.workload.root)

    child = os.fork()
    if child == 0:
        status = 3
        try:
            os.environ.clear()
            step(recording)
            status = 1
        except WorkspaceRefused as refused:
            status = 0 if "not by this process" in str(refused) else 2
        except BaseException:  # noqa: BLE001 - the child reports through its status and never unwinds into pytest
            status = 3
        finally:
            os._exit(status)
    _pid, waited = os.waitpid(child, 0)

    assert os.waitstatus_to_exitcode(waited) == 0
    assert sentinel.read_bytes() == SENTINEL
    assert _digest(recording.workload.root) == before
    assert (recording.workload.workspace.path / MARKER_NAME).is_file()


# --- fresh roots ---------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
def test_a_fresh_roots_callable_returning_a_non_empty_directory_is_refused(ext4_volume, which):
    recording = recorded(ext4_volume)
    fresh = CutRoot(ext4_volume / "fresh-project", ext4_volume / "fresh-metadata")
    sentinel = _sentinel(getattr(fresh, which))
    before = _digest(recording.workload.root)

    with pytest.raises(WorkspaceRefused, match="neither absent nor empty"):
        swept(recording, roots=lambda: fresh)

    assert sentinel.read_bytes() == SENTINEL
    assert sorted(path.name for path in getattr(fresh, which).iterdir()) == ["sentinel"]
    assert _digest(recording.workload.root) == before


def test_a_fresh_roots_callable_may_return_absent_or_empty_directories(ext4_volume):
    """The synthetic sweeps' route: each cell is rebuilt into directories the callable
    names, which are created when absent, used when empty, and removed afterwards."""
    from atoms.persistence_cut.rebuild import reconstruct
    from atoms.persistence_cut.state import durable_state

    recording = recorded(ext4_volume)
    absent = ext4_volume / "fresh-project"
    empty = ext4_volume / "fresh-metadata"
    empty.mkdir()
    roots = fresh_roots(lambda: CutRoot(absent, empty))

    given = roots.prepare()
    reconstruct(durable_state(recording.stream, recording.first_cut), given.project_root, given.metadata_root)
    rebuilt = world_digest(given.project_root, given.metadata_root)
    roots.release(given)

    assert given == CutRoot(absent, empty)
    assert rebuilt == recording.seed_digest
    assert not absent.exists() and not empty.exists()


@pytest.mark.parametrize("replaced", ["parent", "project_root", "metadata_root"])
@pytest.mark.parametrize("raising", [False, True], ids=["observed", "raised"])
def test_a_fresh_root_replaced_by_the_reader_is_refused_and_nothing_is_removed(
    ext4_volume, replaced, raising
):
    """The reader moves the directories it was given, or the one above them, aside and
    leaves other data at the same paths. A release that went by path would remove that."""
    recording = recorded(ext4_volume)
    fresh = ext4_volume / "fresh"
    fresh.mkdir()
    given = CutRoot(fresh / "project", fresh / "metadata")
    unrelated = ext4_volume / "unrelated"
    sentinels = [_sentinel(unrelated / "project"), _sentinel(unrelated / "metadata")]
    aside = ext4_volume / "moved-aside"

    def replacing(root: CutRoot) -> None:
        if not aside.exists():
            if replaced == "parent":
                os.rename(fresh, aside)
                os.symlink(unrelated, fresh)
            else:
                directory: Path = getattr(root, replaced)
                os.rename(directory, aside)
                os.rename(unrelated / directory.name, directory)
        if raising:
            raise RuntimeError("the consumer's own fault")

    with pytest.raises(WorkspaceRefused, match="not the directory the harness"):
        swept(recording, observe=replacing, roots=lambda: given)

    for sentinel in sentinels:
        # Where the reader left it: still beside the other, or at the fresh path it took.
        kept = sentinel if sentinel.exists() else fresh / sentinel.parent.name / sentinel.name
        assert kept.read_bytes() == SENTINEL
    assert any(aside.iterdir()), "the directories the harness made were removed after the refusal"
    if replaced == "metadata_root":
        # Both are checked before either is removed.
        assert any(given.project_root.iterdir()), "the other directory was removed all the same"


@pytest.mark.parametrize("which", ["project_root", "metadata_root"])
@pytest.mark.parametrize("remade", [False, True], ids=["gone", "remade"])
def test_a_bystander_moved_into_a_fresh_root_is_not_removed_with_it(ext4_volume, which, remade):
    recording = recorded(ext4_volume)
    bystander = recording.workload.bystanders[0].project_root
    _sentinel(bystander)
    given = CutRoot(ext4_volume / "fresh-project", ext4_volume / "fresh-metadata")
    inside = getattr(given, which) / "bystander"

    def moving(root: CutRoot) -> None:
        if not inside.exists():
            os.rename(bystander, inside)
            if remade:
                bystander.mkdir()

    with pytest.raises(WorkspaceRefused, match="bystander"):
        swept(recording, observe=moving, roots=lambda: given)

    assert (inside / "sentinel").read_bytes() == SENTINEL


def test_fresh_roots_inside_a_bystander_are_refused_before_they_are_made(ext4_volume):
    recording = recorded(ext4_volume)
    bystander = recording.workload.bystanders[0].project_root
    given = CutRoot(bystander / "fresh-project", ext4_volume / "fresh-metadata")

    with pytest.raises(WorkspaceRefused, match="lies around"):
        swept(recording, roots=lambda: given)

    assert not given.project_root.exists() and not given.metadata_root.exists()


def test_fresh_roots_that_deny_their_own_removal_are_removed(ext4_volume):
    """Opened up from inside, and nothing a link in them names is touched."""
    given = CutRoot(ext4_volume / "fresh-project", ext4_volume / "fresh-metadata")
    outside = ext4_volume / "outside"
    sentinel = _sentinel(outside)
    os.chmod(outside, 0o555)
    descriptors = len(os.listdir("/proc/self/fd"))
    roots = fresh_roots(lambda: given)

    root = roots.prepare()
    sealed = root.project_root / "sealed" / "deeper"
    sealed.mkdir(parents=True)
    os.symlink(outside, sealed / "latest")
    os.chmod(sealed, 0)
    os.chmod(sealed.parent, 0o500)
    os.chmod(root.project_root, 0)
    roots.release(root)

    assert not given.project_root.exists() and not given.metadata_root.exists()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o555
    assert sentinel.read_bytes() == SENTINEL
    assert len(os.listdir("/proc/self/fd")) == descriptors


def _recorded_in(workspace: Workspace, root: CutRoot, bystander: CutRoot) -> Recording:
    def act(backend):
        return publisher.publish(backend, root, bystander, FILES, NEXT, variant="clean")

    workload = Workload("one-of-two", workspace, root, (bystander,), act)
    return record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())


@pytest.mark.parametrize("recorded_first", [False, True], ids=["in-turn", "both-first"])
def test_two_roots_of_one_workspace_are_each_cut_with_the_other_a_bystander(ext4_volume, recorded_first):
    """The harness's own rebuild of a root is not a replacement of the bystander it is to
    the other recording."""
    workspace = allocate_workspace(ext4_volume)
    one, other = publisher.build_seed(workspace, variant="clean")
    descriptors = len(os.listdir("/proc/self/fd"))

    first = _recorded_in(workspace, one, other)
    if not recorded_first:
        assert swept(first).verdict == "zero-violation"
    second = _recorded_in(workspace, other, one)
    assert [swept(recording).verdict for recording in (first, second, first)] == ["zero-violation"] * 3

    assert workspace.discard() == ()
    assert len(os.listdir("/proc/self/fd")) == descriptors


@STEPS
def test_a_bystander_moved_into_another_recordings_root_is_refused(ext4_volume, step):
    workspace = allocate_workspace(ext4_volume)
    one, bystander = publisher.build_seed(workspace, variant="clean")
    first = _recorded_in(workspace, one, bystander)
    beside = workspace.path / "beside"
    beside.mkdir()
    root, other = publisher.build_seed_in(beside, variant="clean")
    second = _recorded_in(workspace, root, other)
    _sentinel(bystander.project_root)
    os.rename(bystander.project_root, root.project_root / "bystander")
    bystander.project_root.mkdir()

    _refused(step, second, "bystander")

    assert first.workload.workspace is workspace
    assert (root.project_root / "bystander" / "sentinel").read_bytes() == SENTINEL


@STEPS
def test_a_bystander_whose_parent_became_a_file_is_refused(ext4_volume, step):
    workspace = allocate_workspace(ext4_volume)
    root, _sibling = publisher.build_seed(workspace, variant="clean")
    beside = workspace.path / "beside"
    beside.mkdir()
    bystander, _other = publisher.build_seed_in(beside, variant="clean")
    recording = _recorded_in(workspace, root, bystander)
    os.rename(beside, workspace.path / "aside")
    beside.write_bytes(b"")
    before = _digest(root)

    _refused(step, recording, "no longer where it was declared")

    assert _digest(root) == before


def test_a_missing_bystander_is_refused_before_the_act(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    root, _bystander = publisher.build_seed(workspace, variant="clean")
    nowhere = CutRoot(workspace.path / "nowhere", workspace.path / "nowhere-metadata")
    ran: list[object] = []
    workload = Workload("missing", workspace, root, (nowhere,), ran.append)
    descriptors = len(os.listdir("/proc/self/fd"))

    with pytest.raises(WorkspaceRefused, match="bystander directory .* does not exist"):
        record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())

    assert ran == []
    assert len(os.listdir("/proc/self/fd")) == descriptors


# --- discard --------------------------------------------------------------------------------


def test_discard_removes_the_roots_and_leaves_everything_else(ext4_volume):
    recording = recorded(ext4_volume)
    workspace, root = recording.workload.workspace, recording.workload.root
    bystander = recording.workload.bystanders[0]
    beside = _sentinel(ext4_volume / "beside")
    sibling = _sentinel(workspace.path / "sibling").parent
    bystander_before = world_digest(bystander.project_root, bystander.metadata_root)

    remaining = workspace.discard()

    assert remaining == tuple(sorted((bystander.project_root, bystander.metadata_root, sibling)))
    assert not root.project_root.exists() and not root.metadata_root.exists()
    assert not (workspace.path / MARKER_NAME).exists()
    assert sorted(workspace.path.iterdir()) == list(remaining)
    assert (sibling / "sentinel").read_bytes() == SENTINEL
    assert beside.read_bytes() == SENTINEL
    assert world_digest(bystander.project_root, bystander.metadata_root) == bystander_before


def test_discard_on_a_workspace_holding_only_its_roots_removes_the_directory(ext4_volume):
    recording = recorded(ext4_volume, bystanders=False)
    workspace, root = recording.workload.workspace, recording.workload.root
    beside = _sentinel(ext4_volume / "beside")
    # The seed builder also made a second root, which this workload never declared: it is
    # the test's own, and is cleared away so that the workspace holds its roots alone.
    for undeclared in sorted(workspace.path.iterdir()):
        if undeclared not in (root.project_root, root.metadata_root) and undeclared.name != MARKER_NAME:
            shutil.rmtree(undeclared)

    assert workspace.discard() == ()

    assert not workspace.path.exists()
    assert beside.read_bytes() == SENTINEL


def test_a_discarded_workspace_is_refused_afterwards(ext4_volume):
    recording = recorded(ext4_volume)
    workspace = recording.workload.workspace
    remaining = workspace.discard()

    with pytest.raises(WorkspaceRefused):
        workspace.discard()
    with pytest.raises(WorkspaceRefused):
        swept(recording)

    assert sorted(workspace.path.iterdir()) == list(remaining)


def test_discard_after_a_sweep_removes_the_last_rebuilt_world(ext4_volume):
    """A rebuild replaces both directories; the identities the harness holds follow it, so
    the directories it last made are the ones `discard` then removes."""
    recording = recorded(ext4_volume)
    root = recording.workload.root
    left_by_the_recording = root.project_root / "left-by-the-recording"
    left_by_the_recording.write_bytes(b"")

    swept_cells(recording, cells_at(recording, "file-1-done")[:1])
    rebuilt_without_it = not left_by_the_recording.exists()
    remaining = recording.workload.workspace.discard()

    assert rebuilt_without_it, "the rebuild left the recorded directory in place"
    assert not root.project_root.exists() and not root.metadata_root.exists()
    bystander = recording.workload.bystanders[0]
    assert remaining == tuple(sorted((bystander.project_root, bystander.metadata_root)))


# --- a rebuild that fails partway -------------------------------------------------------------


def test_a_failed_rebuild_leaves_a_discardable_workspace(ext4_volume, monkeypatch):
    recording = recorded(ext4_volume)
    workspace, root = recording.workload.workspace, recording.workload.root
    beside = _sentinel(workspace.path / "sibling")
    make = rebuild_module.make_directory
    made: list[Path] = []

    def failing(directory: Path, mode: int) -> None:
        if made:
            raise OSError("no room for the second directory")
        make(directory, mode)
        made.append(directory)

    monkeypatch.setattr(rebuild_module, "make_directory", failing)

    with pytest.raises(OSError, match="no room for the second directory"):
        swept(recording)

    monkeypatch.undo()
    assert made == [root.project_root]
    assert root.project_root.is_dir() and list(root.project_root.iterdir()) == []
    assert not root.metadata_root.exists()
    assert beside.read_bytes() == SENTINEL

    remaining = workspace.discard()

    bystander = recording.workload.bystanders[0]
    assert remaining == tuple(sorted((bystander.project_root, bystander.metadata_root, beside.parent)))
    assert not root.project_root.exists()
    assert beside.read_bytes() == SENTINEL
