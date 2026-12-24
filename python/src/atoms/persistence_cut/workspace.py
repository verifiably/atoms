"""The workspace that confines destructive replay: a directory this process allocated.

A cut world is rebuilt in place, at the recorded root's own paths, by deleting and
rewriting both directories of the root under cut. The right to do that is tied to data
made for the run: a `Workspace` is a new directory `allocate_workspace` created, and a
root may be put under cut only where it lies inside one. Nothing here adopts a directory
that already existed.

A workspace is known by three things its allocating process keeps: the directory's device
and inode, and a random token also written to a marker file inside the directory, beside
where the roots go. `verify_workspace` compares all three with the live filesystem.

A root recorded in a workspace is held by more than its device and inode: ext4 gives a
removed directory's inode number to the next directory made beside it, so a directory
something else removed and made again can carry both. For as long as the harness holds a
root directory it keeps a descriptor open on it, which keeps that inode from being given
out again; the held state of a root directory is either that, or "removed by the harness".

The directory and its marker are created, and a held descriptor opened and closed, through
the filesystem backend; this module calls no mutating `os` function. What it removes and
re-creates goes through `rebuild`, the one module that mutates the filesystem directly.
"""

from __future__ import annotations

import os
import secrets
import stat
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from atoms.fs.platform import select_backend
from atoms.persistence_cut import rebuild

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


@dataclass(frozen=True)
class _Held:
    """A root directory the harness holds: its identity, and the descriptor kept open on
    it so that no other directory can be given that identity meanwhile."""

    identity: DirectoryIdentity
    descriptor: int


@dataclass
class _HeldRoot:
    """One root recorded in a workspace. `directories` maps each of its two directories to
    what the harness holds for it: a `_Held`, or `None` once the harness itself removed
    the directory and has not yet made it again. `modes` are the permission bits each
    directory is re-created at. `bystanders` maps each directory that must stay disjoint
    from both, as it was declared, to what the harness holds for it."""

    directories: dict[Path, _Held | None]
    modes: dict[Path, int]
    bystanders: dict[Path, _Held]


def _release(roots: list[_HeldRoot]) -> None:
    """Close every descriptor still held: what a workspace owes when it is collected."""
    backend = select_backend()
    for root in roots:
        for directory, held in root.directories.items():
            if held is not None:
                root.directories[directory] = None
                backend.close_fd(held.descriptor)
        while root.bystanders:
            _directory, held = root.bystanders.popitem()
            backend.close_fd(held.descriptor)


class Workspace:
    """A directory `allocate_workspace` created, valid only in the process that did.

    There is no public constructor: a value built any other way would name a directory
    the harness never made.
    """

    __slots__ = ("__weakref__", "_device", "_inode", "_path", "_process", "_roots", "_token")

    def __init__(self, *, _allocation: object | None = None, **allocated) -> None:
        if _allocation is not _ALLOCATION:
            raise TypeError("Workspace values are created only by allocate_workspace")
        self._path: Path = allocated["path"]
        self._device: int = allocated["device"]
        self._inode: int = allocated["inode"]
        self._token: str = allocated["token"]
        self._process = os.getpid()
        self._roots: list[_HeldRoot] = []
        weakref.finalize(self, _release, self._roots)

    @property
    def path(self) -> Path:
        return self._path

    def __repr__(self) -> str:
        return f"Workspace({str(self._path)!r})"

    def discard(self) -> tuple[Path, ...]:
        """Remove what the harness made here, and return what it left in place.

        Removed: both directories of every root recorded in this workspace, the marker,
        and then the workspace directory itself when nothing else is in it. Anything else
        (a bystander root, a directory the consumer put here) is left untouched with the
        workspace directory in place, and is returned, sorted. The workspace is spent
        either way: every later use of it raises `WorkspaceRefused`.

        Runs under the checks of a rebuild, all of them before anything is removed: raises
        `WorkspaceRefused` when this is not the directory this process allocated, when a
        recorded root directory is not the directory the harness holds for it or is
        reached through a symbolic link, when one is missing that the harness did not
        remove itself, or when a bystander is not the directory declared or has come to
        overlap a root.
        """
        check_held_roots(self, self._roots)
        for root in self._roots:
            for directory in root.directories:
                _remove(root, directory)
        _release(self._roots)
        self._roots.clear()
        rebuild.remove_file(self._path / MARKER_NAME)
        remaining = tuple(sorted(self._path.iterdir()))
        if not remaining:
            rebuild.remove_empty_directory(self._path)
        return remaining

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


def _confined(workspace: Workspace, directory: Path) -> os.stat_result | None:
    """What `directory`, which must lie strictly inside `workspace`, is on the live
    filesystem, or `None` when nothing is at its path. Every component above it must be
    an ordinary directory, and so must it be when present."""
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
    for index, part in enumerate(relative.parts):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError as missing:
            if index == len(relative.parts) - 1:
                return None
            raise WorkspaceRefused(f"{current} does not exist") from missing
        if stat.S_ISLNK(info.st_mode):
            raise WorkspaceRefused(f"{spelled} is reached through the symbolic link {current}")
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceRefused(f"{current} is not a directory")
    return info


def confined_directory(workspace: Workspace, directory: Path) -> DirectoryIdentity:
    """The identity of `directory`, which must lie strictly inside `workspace`.

    Every path component from the workspace down must be an ordinary directory: a
    symbolic link anywhere on the way, the last component included, raises
    `WorkspaceRefused`. The workspace itself is the caller's to verify first.
    """
    info = _confined(workspace, directory)
    if info is None:
        raise WorkspaceRefused(f"{directory} does not exist")
    return DirectoryIdentity(info.st_dev, info.st_ino)


def overlap(ours: str, theirs: str) -> str | None:
    """How a bystander's directory overlaps one of a root's, or `None` when disjoint.
    Both are resolved paths."""
    if theirs == ours:
        return "is the root under cut's own directory"
    if theirs.startswith(ours + os.sep):
        return "lies inside the root under cut's directory"
    if ours.startswith(theirs + os.sep):
        return "lies around the root under cut's directory"
    return None


def _hold(directory: Path) -> _Held:
    """Open a descriptor on `directory` and hold it, with the identity it names."""
    backend = select_backend()
    descriptor = backend.open_root(os.fspath(directory))
    info = os.fstat(descriptor)
    return _Held(DirectoryIdentity(info.st_dev, info.st_ino), descriptor)


def open_directories(
    identities: Mapping[Path, DirectoryIdentity], *, bystanders: Sequence[Path] = ()
) -> _HeldRoot:
    """Open the two directories of a root about to be recorded, with the identities the
    caller saw for them. Until `release_directories` or the workspace that comes to hold
    them closes them, neither inode can be given to another directory.

    `bystanders` are the directories of the roots the recorded act may enter, which must
    stay disjoint from both; each must exist and is held the same way. A bystander that is
    not there, or a directory that no longer has the identity the caller saw, raises
    `WorkspaceRefused` and nothing is left open.
    """
    root = _HeldRoot({}, {}, {})
    try:
        for theirs in dict.fromkeys(bystanders):
            try:
                root.bystanders[theirs] = _hold(Path(os.path.realpath(theirs)))
            except FileNotFoundError as missing:
                raise WorkspaceRefused(f"bystander directory {theirs} does not exist") from missing
        for directory, identity in identities.items():
            held = _hold(directory)
            root.directories[directory] = held
            if held.identity != identity:
                raise WorkspaceRefused(
                    f"{directory} is not the directory the recording began on"
                )
    except BaseException:
        release_directories(root)
        raise
    return root


def release_directories(root: _HeldRoot) -> None:
    """Close what `open_directories` opened, for a recording that was not made."""
    _release([root])


def hold_directories(workspace: Workspace, root: _HeldRoot) -> None:
    """Make an opened root one recorded in `workspace`: the workspace's own record of what
    it may later rebuild, each directory at the mode it now has.

    Both paths, and each bystander's, must still name the directories that were opened,
    and the bystanders must still be disjoint from both: anything else raises
    `WorkspaceRefused` and nothing is held. A root already held is held anew.
    """
    for directory, held in root.directories.items():
        _check_directory(workspace, directory, held)
    _check_bystanders(root)
    for directory, held in root.directories.items():
        assert held is not None  # opened, and the harness has removed nothing yet
        root.modes[directory] = stat.S_IMODE(os.fstat(held.descriptor).st_mode)
    for former in [former for former in workspace._roots if set(former.directories) & set(root.directories)]:
        workspace._roots.remove(former)
        _release([former])
    workspace._roots.append(root)


def held_directories(workspace: Workspace) -> dict[Path, DirectoryIdentity]:
    """Every directory the harness holds in `workspace` and has not removed, by path."""
    return {
        directory: held.identity
        for root in workspace._roots
        for directory, held in root.directories.items()
        if held is not None
    }


def _check_directory(workspace: Workspace, directory: Path, held: _Held | None) -> None:
    info = _confined(workspace, directory)
    if info is None:
        if held is not None:
            raise WorkspaceRefused(
                f"{directory} was removed by something other than the harness"
            )
        return
    if held is None:
        raise WorkspaceRefused(
            f"{directory} is not the directory the harness holds: the harness removed that "
            "one, and something else made this"
        )
    # Compared with the descriptor the harness kept open, not with numbers it wrote
    # down: while that descriptor is open no other directory can have its inode.
    kept = os.fstat(held.descriptor)
    if (info.st_dev, info.st_ino) != (kept.st_dev, kept.st_ino):
        raise WorkspaceRefused(
            f"{directory} is not the directory the harness recorded or last rebuilt there"
        )


def _check_bystanders(root: _HeldRoot) -> None:
    """Every bystander directory of `root` is where it was declared, is the directory held
    since before the recording, and overlaps neither of the root's own.

    The identity is what makes the rest hold: a bystander moved into the root leaves its
    old path free for another directory, which overlaps nothing.
    """
    for theirs, held in root.bystanders.items():
        resolved = os.path.realpath(theirs)
        try:
            info = os.lstat(resolved)
        except FileNotFoundError as missing:
            raise WorkspaceRefused(
                f"bystander directory {theirs} is no longer where it was declared"
            ) from missing
        for ours in root.directories:
            fault = overlap(os.path.realpath(ours), resolved)
            if fault is not None:
                raise WorkspaceRefused(f"bystander directory {theirs} {fault} {ours}")
        if DirectoryIdentity(info.st_dev, info.st_ino) != held.identity:
            raise WorkspaceRefused(
                f"bystander directory {theirs} is not the directory that was there when the "
                "recording began"
            )


def check_held_roots(workspace: Workspace, roots: Sequence[_HeldRoot]) -> None:
    """Every check a destructive step owes, before it touches anything.

    The workspace is still the directory this process allocated. Each directory of each
    root in `roots` resolves strictly inside it with no symbolic link on the way, and is
    the ordinary directory the harness holds for it, or is absent because the harness
    removed it. Every bystander directory is still where it was declared, is the one that
    was there when the recording began, and overlaps neither. Raises `WorkspaceRefused` on the first that fails; nothing is changed.
    """
    verify_workspace(workspace)
    for root in roots:
        for directory, held in root.directories.items():
            _check_directory(workspace, directory, held)
    for root in roots:
        _check_bystanders(root)


def _remove(root: _HeldRoot, directory: Path) -> None:
    """Remove a held directory and everything in it; it is then held as removed by the
    harness. A directory the harness already removed is left alone."""
    held = root.directories[directory]
    if held is None:
        return
    rebuild.remove_tree(directory)
    root.directories[directory] = None
    select_backend().close_fd(held.descriptor)


def _create(root: _HeldRoot, directory: Path) -> None:
    """Make a directory the harness removed, empty and at its recorded mode, and hold the
    one made."""
    rebuild.make_directory(directory, root.modes[directory])
    try:
        root.directories[directory] = _hold(directory)
    except BaseException:
        rebuild.remove_tree(directory)
        raise


def recreate_directories(workspace: Workspace, project_root: Path, metadata_root: Path) -> None:
    """Empty both directories of a root recorded in `workspace`, for the next rebuild.

    All of `check_held_roots` runs first, on both directories, before either is touched.
    Then each is removed with everything in it and made again, empty, and the harness
    holds the directory it made. A failure partway re-raises, with each directory either
    held as it now is or held as removed, so that `Workspace.discard` still succeeds.
    """
    root = next(
        (
            root
            for root in workspace._roots
            if tuple(root.directories) == (project_root, metadata_root)
        ),
        None,
    )
    if root is None:
        verify_workspace(workspace)
        raise WorkspaceRefused(
            f"{project_root} and {metadata_root} are not a root recorded in {workspace.path}"
        )
    check_held_roots(workspace, (root,))
    for directory in root.directories:
        _remove(root, directory)
    for directory in root.directories:
        _create(root, directory)


@dataclass(frozen=True)
class FreshDirectory:
    """A directory outside any workspace, empty when the harness took it, that one cell is
    rebuilt in: its path as the caller spelled it, and the harness's holds on it and on the
    directory above it."""

    path: Path
    parent: _Held
    held: _Held


def take_fresh_directories(directories: Sequence[Path]) -> tuple[FreshDirectory, ...]:
    """Take each of `directories`, which must be absent or an empty directory, making the
    absent ones, and hold them until `remove_fresh_directories`.

    All are looked at before any is made. Raises `WorkspaceRefused` when one is neither
    absent nor empty.
    """
    absent = set()
    for directory in directories:
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            absent.add(directory)
            continue
        if not stat.S_ISDIR(info.st_mode) or os.listdir(directory):
            raise WorkspaceRefused(
                f"the fresh-roots directory {directory} is neither absent nor empty"
            )
    taken: list[FreshDirectory] = []
    try:
        for directory in directories:
            above = Path(os.path.realpath(directory.parent))
            parent = _hold(above)
            try:
                if directory in absent:
                    rebuild.create_roots(above / directory.name)
                held = _hold(above / directory.name)
            except BaseException:
                select_backend().close_fd(parent.descriptor)
                raise
            taken.append(FreshDirectory(directory, parent, held))
    except BaseException:
        _let_go(taken)
        raise
    return tuple(taken)


def _names(held: _Held, path: Path | str, *, dir_fd: int | None = None) -> bool:
    """Whether `path`, no link followed at its last component, names the directory held."""
    try:
        info = os.lstat(path, dir_fd=dir_fd)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return DirectoryIdentity(info.st_dev, info.st_ino) == held.identity


def remove_fresh_directories(taken: Sequence[FreshDirectory]) -> None:
    """Remove the directories `take_fresh_directories` took, with everything in them.

    Whatever ran in between may have moved one, or the directory above it, and left other
    data at the path. So each is checked first, all before any is removed: its path, and
    its name in the directory held above it, must both still name the directory held.
    Anything else raises `WorkspaceRefused` and nothing is removed. Each is then removed by
    its name in the held directory above it, never by its path. Nothing is held afterwards.
    """
    try:
        for fresh in taken:
            if not (
                _names(fresh.held, fresh.path)
                and _names(fresh.held, fresh.path.name, dir_fd=fresh.parent.descriptor)
            ):
                raise WorkspaceRefused(
                    f"{fresh.path} is not the directory the harness rebuilt a state in; "
                    "nothing was removed"
                )
        for fresh in taken:
            rebuild.remove_tree(Path(fresh.path.name), dir_fd=fresh.parent.descriptor)
    finally:
        _let_go(taken)


def _let_go(taken: Sequence[FreshDirectory]) -> None:
    backend = select_backend()
    for fresh in taken:
        backend.close_fd(fresh.held.descriptor)
        backend.close_fd(fresh.parent.descriptor)
