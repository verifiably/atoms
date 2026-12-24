"""The workspace that confines destructive replay: a directory this process allocated.

A cut world is rebuilt in place, at the recorded root's own paths, by deleting and
rewriting both directories of the root under cut. The right to do that is tied to data
made for the run: a `Workspace` is a new directory `allocate_workspace` created, and a
root may be put under cut only where it lies inside one. Nothing here adopts a directory
that already existed.

A workspace is known by three things its allocating process keeps: the directory's device
and inode, and a random token also written to a marker file inside the directory, beside
where the roots go. `verify_workspace` compares all three with the live filesystem.

The directory and its marker are created through the filesystem backend; this module
calls no mutating `os` function.
"""

from __future__ import annotations

import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from atoms.fs.platform import select_backend

MARKER_NAME = ".persistence-cut-workspace"

_ALLOCATION = object()


class WorkspaceRefused(Exception):
    """A workspace is not the directory this process allocated, or a directory does not
    lie inside one as confinement requires."""


@dataclass(frozen=True)
class DirectoryIdentity:
    """Which directory a path named when the harness looked: its device and inode."""

    device: int
    inode: int


class Workspace:
    """A directory `allocate_workspace` created, valid only in the process that did.

    There is no public constructor: a value built any other way would name a directory
    the harness never made.
    """

    __slots__ = ("_device", "_held", "_inode", "_path", "_process", "_token")

    def __init__(self, *, _allocation: object | None = None, **allocated) -> None:
        if _allocation is not _ALLOCATION:
            raise TypeError("Workspace values are created only by allocate_workspace")
        self._path: Path = allocated["path"]
        self._device: int = allocated["device"]
        self._inode: int = allocated["inode"]
        self._token: str = allocated["token"]
        self._process = os.getpid()
        self._held: dict[Path, DirectoryIdentity] = {}

    @property
    def path(self) -> Path:
        return self._path

    def __repr__(self) -> str:
        return f"Workspace({str(self._path)!r})"

    def __copy__(self) -> Never:
        raise TypeError("Workspace cannot be copied")

    def __deepcopy__(self, memo: dict[int, object]) -> Never:
        raise TypeError("Workspace cannot be deep-copied")

    def __reduce__(self) -> Never:
        raise TypeError("Workspace cannot be pickled")

    def __reduce_ex__(self, protocol: object) -> Never:
        raise TypeError("Workspace cannot be pickled")


def _fresh_name() -> str:
    return f"persistence-cut-{secrets.token_hex(8)}"


def allocate_workspace(parent: Path) -> Workspace:
    """Make a new, empty, private directory under `parent` and return it as a workspace.

    The directory is created, never adopted: a name already taken under `parent` raises
    `WorkspaceRefused` and leaves what is there untouched. `Workspace.path` is under the
    resolved `parent`, so no symbolic link lies on the way to it.
    """
    backend = select_backend()
    resolved = Path(parent).resolve(strict=True)
    name = _fresh_name()
    token = secrets.token_hex(32)
    parent_fd = backend.open_root(str(resolved))
    try:
        try:
            backend.mkdir_child(parent_fd, name, 0o700)
        except FileExistsError as taken:
            raise WorkspaceRefused(
                f"{resolved / name} already exists; a workspace is created, never adopted"
            ) from taken
        directory_fd = backend.open_child_directory(parent_fd, name)
        try:
            info = os.fstat(directory_fd)
            marker_fd = backend.create_exclusive(directory_fd, MARKER_NAME, 0o600)
            try:
                content = token.encode("ascii")
                if backend.write(marker_fd, content) != len(content):
                    raise OSError(f"short write of the workspace marker under {resolved / name}")
            finally:
                backend.close_fd(marker_fd)
        finally:
            backend.close_fd(directory_fd)
    finally:
        backend.close_fd(parent_fd)
    return Workspace(
        _allocation=_ALLOCATION,
        path=resolved / name,
        device=info.st_dev,
        inode=info.st_ino,
        token=token,
    )


def verify_workspace(workspace: Workspace) -> None:
    """Raise `WorkspaceRefused` unless `workspace` is still the directory this process
    allocated: same process, same device and inode at its path, same token in its marker.
    """
    path = workspace.path
    if os.getpid() != workspace._process:
        raise WorkspaceRefused(
            f"{path} was allocated by process {workspace._process}, not by this process"
        )
    try:
        info = os.lstat(path)
    except FileNotFoundError as missing:
        raise WorkspaceRefused(
            f"{path} is not the directory this process allocated: nothing is there"
        ) from missing
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (
        workspace._device,
        workspace._inode,
    ):
        raise WorkspaceRefused(f"{path} is not the directory this process allocated")
    marker = path / MARKER_NAME
    try:
        marker_info = os.lstat(marker)
    except FileNotFoundError as missing:
        raise WorkspaceRefused(f"the marker of workspace {path} is missing") from missing
    if not stat.S_ISREG(marker_info.st_mode):
        raise WorkspaceRefused(f"the marker of workspace {path} is not a regular file")
    try:
        content = marker.read_bytes()
    except OSError as unreadable:
        raise WorkspaceRefused(f"the marker of workspace {path} cannot be read") from unreadable
    if content != workspace._token.encode("ascii"):
        raise WorkspaceRefused(
            f"the marker of workspace {path} does not hold the token this process wrote"
        )


def confined_directory(workspace: Workspace, directory: Path) -> DirectoryIdentity:
    """The identity of `directory`, which must lie strictly inside `workspace`.

    Every path component from the workspace down must be an ordinary directory: a
    symbolic link anywhere on the way, the last component included, raises
    `WorkspaceRefused`. The workspace itself is the caller's to verify first.
    """
    spelled = os.fspath(directory)
    if os.path.abspath(spelled) != spelled:
        raise WorkspaceRefused(f"{spelled} is not an absolute, normalised path")
    try:
        relative = Path(spelled).relative_to(workspace.path)
    except ValueError as outside:
        raise WorkspaceRefused(
            f"{spelled} lies outside the workspace {workspace.path}"
        ) from outside
    if not relative.parts:
        raise WorkspaceRefused(f"{spelled} is the workspace, not strictly inside it")
    current = workspace.path
    info = None
    for part in relative.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError as missing:
            raise WorkspaceRefused(f"{current} does not exist") from missing
        if stat.S_ISLNK(info.st_mode):
            raise WorkspaceRefused(f"{spelled} is reached through the symbolic link {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceRefused(f"{current} is not a directory")
    assert info is not None
    return DirectoryIdentity(info.st_dev, info.st_ino)


def hold_directories(workspace: Workspace, held: dict[Path, DirectoryIdentity]) -> None:
    """Note the directories of a root recorded in `workspace`, with the identities the
    harness holds for them: the workspace's own record of what it may later rebuild."""
    workspace._held.update(held)


def held_directories(workspace: Workspace) -> dict[Path, DirectoryIdentity]:
    """Every directory the harness holds in `workspace`, by path."""
    return dict(workspace._held)
