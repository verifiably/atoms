"""The stand-in consumer: a two-root publisher that proves the consumer seam without one.

Seeded inside an allocated workspace, it enters a bystander root through a lease, then
publishes files and a pointer into the root under cut in one transaction, taking and
releasing that root's lock once before the transaction and once after it. A fresh reader
recovers, then reads the pointer back.

Two variants, distinct on purpose:

- `"clean"` creates its pointer, and every file and the pointer have postimage mode 0600,
  the mode the engine creates a staging file at, so a fully written staging file is
  already the postimage.
- `"known-halts"` replaces a pointer the seed's earlier transaction published, with files
  and the pointer at 0644, so the pointer's window carries the two halt causes tracked in
  `atoms-7ab174`. Nothing here works around either.

In both, one published file sits in a directory the act creates under a name new on every
run.
"""

from __future__ import annotations

import contextlib
import hashlib
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest

from atoms.coordinator import root as composition_root
from atoms.coordinator.commands import (
    TransactionOutcome,
    read_chain,
    register_root,
    run_transaction,
)
from atoms.core.effects import CreateDirectory, CreateFileNoClobber, Effect, ReplaceFile
from atoms.core.fingerprint import ABSENT, DirectoryState, FileState, PathState
from atoms.core.spec import build_spec
from atoms.fs.backend import Backend
from atoms.fs.platform import select_backend
from atoms.fs.volume import DurabilityAllowlist, StorageProfile
from atoms.persistence_cut import CutRoot, Workspace
from tests.fixtures.coordinator.capture_support import DictPayloads
from tests.fs_support import build_test_allowlist

Variant = Literal["clean", "known-halts"]

STORAGE = StorageProfile(profile_id="atoms-test-profile")
POINTER = "current"
SEED_FILE = "seed.txt"
SEED_POINTER = "seed"
FILE_MODE: dict[str, int] = {"clean": 0o600, "known-halts": 0o644}
# The mode the engine creates a directory at, in both variants: the variants differ in
# their files and pointer alone.
RUN_DIRECTORY_MODE = 0o700


@dataclass(frozen=True)
class _Unlocked:
    """What `build_test_allowlist` reads of a held lock: its backend, and nothing else."""

    backend: Backend


def volume_allowlist(root: CutRoot) -> DurabilityAllowlist:
    """The test allowlist for the volume `root` sits on.

    Resolved from the directory above the project root and without taking the root's
    lock, so asking never opens or writes a root that a reader is about to recover.
    """
    return build_test_allowlist(
        _Unlocked(select_backend()), root.project_root.parent, STORAGE
    )


@contextlib.contextmanager
def _on_the_test_volume(root: CutRoot) -> Iterator[None]:
    """Admit the test volume for the length of one engine call: production's allowlist
    ships empty. The patch is this call's own, so `record` undoing its patcher leaves it
    alone."""
    patch = pytest.MonkeyPatch()
    patch.setattr(composition_root, "CERTIFIED_ALLOWLIST", volume_allowlist(root))
    try:
        yield
    finally:
        patch.undo()


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _file_state(content: bytes, mode: int) -> FileState:
    return FileState(content_hash=_digest(content), mode=mode, byte_len=len(content))


def _transact(
    backend: Backend,
    root: CutRoot,
    effects: list[Effect],
    initial: dict[str, PathState],
    final: dict[str, PathState],
    contents: list[bytes],
) -> TransactionOutcome:
    spec = build_spec(
        consumer_tag="stand-in",
        intent_digest=_digest(secrets.token_bytes(16)),
        initial_surface=initial,
        final_surface=final,
        effects=effects,
    )
    payloads = DictPayloads({_digest(content): content for content in contents})
    return run_transaction(
        backend, str(root.project_root), str(root.metadata_root), STORAGE, spec, payloads
    )


def _enter_lease(backend: Backend, root: CutRoot) -> None:
    """One lease entry: the root's lock is taken, recovery resolves, the lock is released."""
    read_chain(backend, str(root.project_root), str(root.metadata_root), STORAGE)


def build_seed(workspace: Workspace, *, variant: Variant) -> tuple[CutRoot, CutRoot]:
    """Seed the root under cut and its bystander inside `workspace`; returns both."""
    return build_seed_in(workspace.path, variant=variant)


def build_seed_in(directory: Path, *, variant: Variant) -> tuple[CutRoot, CutRoot]:
    """Seed the root under cut and its bystander inside `directory`; returns both.

    The root under cut holds one earlier settled transaction, which publishes a file and,
    in the known-halts variant only, the pointer the act will replace.
    """
    backend = select_backend()
    root = CutRoot(directory / "root", directory / "root-metadata")
    bystander = CutRoot(directory / "bystander", directory / "bystander-metadata")
    mode = FILE_MODE[variant]
    with _on_the_test_volume(root):
        for member in (root, bystander):
            member.project_root.mkdir()
            register_root(
                backend,
                str(member.project_root),
                str(member.metadata_root),
                STORAGE,
                genesis_payload=b"stand-in-genesis",
                registered_surface=(),
            )
        contents = [b"seed file"]
        post = _file_state(contents[0], mode)
        effects: list[Effect] = [
            CreateFileNoClobber(effect_id="seed-file", path=SEED_FILE, post=post)
        ]
        initial: dict[str, PathState] = {SEED_FILE: ABSENT}
        final: dict[str, PathState] = {SEED_FILE: post}
        if variant == "known-halts":
            contents.append(SEED_POINTER.encode())
            pointer = _file_state(contents[1], mode)
            effects.append(
                CreateFileNoClobber(effect_id="seed-pointer", path=POINTER, post=pointer)
            )
            initial[POINTER] = ABSENT
            final[POINTER] = pointer
        _transact(backend, root, effects, initial, final, contents)
    return root, bystander


def publish(
    backend: Backend,
    root: CutRoot,
    bystander: CutRoot,
    files: Mapping[str, bytes],
    pointer: str | None,
    *,
    variant: Variant,
) -> TransactionOutcome:
    """The stand-in's act: one transaction publishing `files` and `pointer` into `root`.

    `files` maps a leaf name to its bytes. The first name in sorted order is published
    inside a directory this call creates under a name new on every run; the others sit at
    the top of the root. `pointer` is the text the pointer will hold, or `None` to leave
    the pointer out of this transaction.
    """
    mode = FILE_MODE[variant]
    with _on_the_test_volume(root):
        _enter_lease(backend, bystander)
        _enter_lease(backend, root)

        effects: list[Effect] = []
        initial: dict[str, PathState] = {}
        final: dict[str, PathState] = {}
        contents: list[bytes] = []
        names = sorted(files)
        run = f"run-{secrets.token_hex(8)}"
        if names:
            directory = DirectoryState(mode=RUN_DIRECTORY_MODE)
            effects.append(CreateDirectory(effect_id="dir-0", path=run, post=directory))
            initial[run] = ABSENT
            final[run] = directory
        for index, name in enumerate(names):
            path = f"{run}/{name}" if index == 0 else name
            post = _file_state(files[name], mode)
            effects.append(CreateFileNoClobber(effect_id=f"file-{index}", path=path, post=post))
            initial[path] = ABSENT
            final[path] = post
            contents.append(files[name])
        if pointer is not None:
            content = pointer.encode()
            post = _file_state(content, mode)
            if variant == "clean":
                effects.append(CreateFileNoClobber(effect_id="pointer", path=POINTER, post=post))
                initial[POINTER] = ABSENT
            else:
                pre = _file_state((root.project_root / POINTER).read_bytes(), mode)
                effects.append(ReplaceFile(effect_id="pointer", path=POINTER, pre=pre, post=post))
                initial[POINTER] = pre
            final[POINTER] = post
            contents.append(content)

        outcome = _transact(backend, root, effects, initial, final, contents)
        _enter_lease(backend, root)
    return outcome


def read_pointer(root: CutRoot) -> str | None:
    """What a fresh reader sees: enter a lease first, which recovers, then read the pointer.

    `None` is "no pointer". A halt or a refusal at lease entry propagates.
    """
    with _on_the_test_volume(root):
        _enter_lease(select_backend(), root)
    try:
        return (root.project_root / POINTER).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
