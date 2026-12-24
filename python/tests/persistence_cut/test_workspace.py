"""The workspace that confines destructive replay: its allocation and its own identity."""

from __future__ import annotations

import copy
import os
import pickle
import shutil
import stat

import pytest

from atoms.persistence_cut import Workspace, WorkspaceRefused, allocate_workspace
from atoms.persistence_cut import workspace as workspace_module
from atoms.persistence_cut.workspace import (
    MARKER_NAME,
    DirectoryIdentity,
    held_directories,
    hold_directories,
    verify_workspace,
)


def test_allocation_makes_a_new_private_directory_holding_only_its_marker(ext4_volume):
    before = set(ext4_volume.iterdir())

    workspace = allocate_workspace(ext4_volume)

    assert isinstance(workspace, Workspace)
    assert workspace.path.parent == ext4_volume.resolve()
    assert set(ext4_volume.iterdir()) - before == {workspace.path}
    info = workspace.path.lstat()
    assert stat.S_ISDIR(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == 0o700
    # Empty apart from the harness's own marker: a file inside the workspace, beside
    # where the roots will go.
    assert [child.name for child in workspace.path.iterdir()] == [MARKER_NAME]
    marker = (workspace.path / MARKER_NAME).lstat()
    assert stat.S_ISREG(marker.st_mode)
    verify_workspace(workspace)


@pytest.mark.parametrize("occupant", ["directory", "file"])
def test_allocation_never_adopts_an_existing_path(ext4_volume, monkeypatch, occupant):
    monkeypatch.setattr(workspace_module, "_fresh_name", lambda: "taken")
    taken = ext4_volume / "taken"
    if occupant == "directory":
        taken.mkdir()
        (taken / "sentinel").write_bytes(b"not the harness's")
    else:
        taken.write_bytes(b"not the harness's")

    with pytest.raises(WorkspaceRefused, match="taken"):
        allocate_workspace(ext4_volume)

    if occupant == "directory":
        assert [child.name for child in taken.iterdir()] == ["sentinel"]
        assert (taken / "sentinel").read_bytes() == b"not the harness's"
    else:
        assert taken.read_bytes() == b"not the harness's"


def test_two_allocations_differ(ext4_volume):
    first = allocate_workspace(ext4_volume)
    second = allocate_workspace(ext4_volume)

    assert first.path != second.path
    assert (first.path / MARKER_NAME).read_bytes() != (second.path / MARKER_NAME).read_bytes()
    verify_workspace(first)
    verify_workspace(second)


def test_a_workspace_cannot_be_constructed_directly(ext4_volume):
    with pytest.raises(TypeError, match="allocate_workspace"):
        Workspace()  # type: ignore[call-arg]
    info = ext4_volume.lstat()
    with pytest.raises(TypeError, match="allocate_workspace"):
        Workspace(path=ext4_volume, device=info.st_dev, inode=info.st_ino, token="token")  # type: ignore[call-arg]


def test_a_workspace_cannot_be_copied_or_pickled(ext4_volume):
    workspace = allocate_workspace(ext4_volume)

    with pytest.raises(TypeError):
        copy.copy(workspace)
    with pytest.raises(TypeError):
        copy.deepcopy(workspace)
    with pytest.raises(TypeError):
        pickle.dumps(workspace)


def test_a_directory_recreated_at_the_same_path_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    shutil.rmtree(workspace.path)
    workspace.path.mkdir(mode=0o700)

    with pytest.raises(WorkspaceRefused):
        verify_workspace(workspace)


def test_a_directory_substituted_at_the_same_path_is_refused_even_with_the_marker(ext4_volume):
    """The identity check on its own: the substitute carries a copy of the right marker,
    and the original still exists, so the two cannot share an inode."""
    workspace = allocate_workspace(ext4_volume)
    aside = ext4_volume / "moved-aside"
    os.rename(workspace.path, aside)
    workspace.path.mkdir(mode=0o700)
    shutil.copyfile(aside / MARKER_NAME, workspace.path / MARKER_NAME)

    with pytest.raises(WorkspaceRefused, match="not the directory"):
        verify_workspace(workspace)


def test_a_symbolic_link_at_the_workspace_path_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    aside = ext4_volume / "moved-aside"
    os.rename(workspace.path, aside)
    os.symlink(aside, workspace.path)

    with pytest.raises(WorkspaceRefused, match="not the directory"):
        verify_workspace(workspace)


def test_an_altered_marker_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    marker = workspace.path / MARKER_NAME
    os.chmod(marker, 0o600)
    marker.write_bytes(b"0" * len(marker.read_bytes()))

    with pytest.raises(WorkspaceRefused, match="marker"):
        verify_workspace(workspace)


def test_a_missing_marker_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    (workspace.path / MARKER_NAME).unlink()

    with pytest.raises(WorkspaceRefused, match="marker"):
        verify_workspace(workspace)


def test_a_marker_replaced_by_a_link_to_the_same_bytes_is_refused(ext4_volume):
    workspace = allocate_workspace(ext4_volume)
    marker = workspace.path / MARKER_NAME
    elsewhere = ext4_volume / "token-elsewhere"
    shutil.copyfile(marker, elsewhere)
    marker.unlink()
    os.symlink(elsewhere, marker)

    with pytest.raises(WorkspaceRefused, match="marker"):
        verify_workspace(workspace)


def test_a_workspace_is_valid_only_in_the_process_that_allocated_it(ext4_volume, monkeypatch):
    workspace = allocate_workspace(ext4_volume)
    allocating = os.getpid()
    # What a forked child sees: the same object, and another process id.
    monkeypatch.setattr(os, "getpid", lambda: allocating + 1)

    with pytest.raises(WorkspaceRefused, match="process"):
        verify_workspace(workspace)


def test_a_refused_hold_keeps_no_directory_open(ext4_volume, monkeypatch):
    """A root swapped before it is held is refused, and what was opened to see that is
    closed: the directory already accepted as well as the one that was refused."""
    workspace = allocate_workspace(ext4_volume)
    project, metadata = workspace.path / "project", workspace.path / "metadata"
    project.mkdir()
    metadata.mkdir()
    info = project.stat()
    held = {
        project: DirectoryIdentity(info.st_dev, info.st_ino),
        metadata: DirectoryIdentity(info.st_dev, info.st_ino),
    }
    opened: list[int] = []
    hold = workspace_module._hold

    def noting(directory):
        found = hold(directory)
        opened.append(found.descriptor)
        return found

    monkeypatch.setattr(workspace_module, "_hold", noting)

    with pytest.raises(WorkspaceRefused, match="metadata is not the directory"):
        hold_directories(workspace, held)

    assert len(opened) == 2
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    assert held_directories(workspace) == {}
