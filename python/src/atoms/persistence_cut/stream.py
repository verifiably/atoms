"""The recorded stream of one act: durability units, events, and the live model tree.

Durability units are keyed by real filesystem identity (`st_dev`, `st_ino`), captured the
first time any Backend call references an object -- whether that reference creates it or
merely opens something the seed already produced. `recorder` appends the events; `state`
folds them back into a durable world.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass
from typing import NewType

from atoms.chain.model import ChainOutcome

# The store's database and SQLite's own files beside it. They are the store's only directly
# under the metadata root: a file of one of these names anywhere else is an ordinary one.
DB_FAMILY = ("atoms.db", "atoms.db-wal", "atoms.db-shm", "atoms.db-journal")

UnitKey = NewType("UnitKey", tuple)


@dataclass(frozen=True)
class ModelInode:
    token: int
    kind: str  # "file" | "directory" | "symlink"
    symlink_target: str | None = None


@dataclass(frozen=True)
class Unit:
    """One durability unit. `payload` carries the data image for an `image` unit and the
    mode/xattr value for a `mode`/`xattr` unit. A *creation's* mode is not a unit at all -- it rides with the typed model inode, in
    `Stream.creation_modes`.
    """

    key: tuple
    change: str  # "insert" | "remove" | "replace" | "image" | "mode" | "xattr"
    object_token: int | None = None
    payload: bytes | int | None = None


@dataclass(frozen=True)
class Seed:
    world_digest: str
    backup_id: int


@dataclass(frozen=True)
class Mutation:
    units: tuple[Unit, ...]


@dataclass(frozen=True)
class Barrier:
    covered: frozenset


@dataclass(frozen=True)
class Commit:
    label: str
    backup_id: int


Event = Seed | Mutation | Barrier | Commit


@dataclass(frozen=True)
class LockCall:
    """One call on the project lock of the root under cut, noted beside the stream.

    It is not an event: it takes no index, so no cut, offset or count moves with it.
    `position` is the number of events the stream held when the call returned, which is
    the first cut at which the call lies in the past. `descriptor` numbers the opening of
    the lock file the call went through, so two descriptors on the one lock file are told
    apart and a hold ends where its own descriptor is closed.
    """

    position: int
    call: str  # "lock_exclusive" | "close_fd"
    descriptor: int


class Stream:
    """Recorded events, SQLite backups, and the live model tree that grounds them."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self.backups: dict[int, bytes | None] = {}
        self.tokens = itertools.count(1)

        # fd tables, maintained by every open/create/close call.
        self.fd_token: dict[int, int] = {}
        self.fd_offset: dict[int, int] = {}

        # The live model tree: real filesystem identity -> token, the model inode each
        # token names, the current (dir token, name) -> token entry map, and the current
        # complete byte image of every file-kind token. `identity_reverse` is the
        # inverse of `identity`, kept so a token whose last live entry is removed can
        # be evicted from `identity` in O(1) -- a real filesystem reuses a freed
        # (st_dev, st_ino) pair for an unrelated later create (capability probing does
        # many rapid create+remove cycles in one small scratch directory), and without
        # eviction the next real object at that pair would collide with the stale
        # token and be misread as the *same* model inode.
        self.identity: dict[tuple[int, int], int] = {}
        self.identity_reverse: dict[int, tuple[int, int]] = {}
        self.inodes: dict[int, ModelInode] = {}
        # The mode each recorded object was CREATED with (the specification as amended
        # 2026-08-15: creation-time mode is atomic with inode creation). It is a
        # property of the model inode, not a durability unit, so keyed replacement --
        # a rename's `remove` superseding the pending creating `insert` at the same
        # entry key -- cannot lose it, and a survivor subset can never reconstruct an
        # object at a mode it was never created with. Only a later `set_mode`/
        # `repair_entry_mode` *change* emits a `("meta", token, "mode")` unit, which
        # tears independently and overrides this fallback wherever it applies.
        self.creation_modes: dict[int, int] = {}
        self.entries: dict[tuple[int, str], int] = {}
        self.images: dict[int, bytearray] = {}

        # Tokens that name a database-family entry (the specification: "the database
        # namespace is model-owned"). Once a token is known to be one, every unit
        # naming it -- entry, data, or meta -- is dropped from the recorded stream.
        self.db_tokens: set[int] = set()

        # Keys touched by a Mutation and not yet covered by a Barrier.
        self.pending: dict[tuple, Unit] = {}

        # Every `lock_exclusive` on, and every close of, a descriptor on the root under
        # cut's project lock, in call order (`RootUnderCutBackend`). A recording's lease
        # marks are read from it. A scenario recorded without that backend notes none.
        self.lock_calls: list[LockCall] = []

        # The seed overlay `durable_state` folds from first: the root
        # token for each labelled root ("project"/"metadata"), the seed-era entry map,
        # every seed-era inode's mode, and every seed-era file's byte image. Populated
        # by `snapshot_seed`, sharing `tokens`/`identity`/`inodes` above with the
        # recording backend attached afterward, so a seed-era object touched later
        # resolves to the same token.
        self.roots: dict[str, int] = {}
        self.seed_entries: dict[tuple[int, str], int] = {}
        self.seed_modes: dict[int, int] = {}
        self.seed_images: dict[int, bytes] = {}

        # Set by the caller once the recorded transaction finishes: the canonical
        # digest (`world_digest`) of the real, live final world -- the fidelity
        # self-check's target.
        self.final_world_digest: str | None = None

        # Contract:  sabotage arms (`sabotage.Sabotage`). `suppress` is the barrier
        # predicate one arm installs for the length of one recording: the recorder
        # consults it before appending a `Barrier`, and a match is *swallowed* -- the
        # real filesystem still flushed, but the covered units stay pending in the
        # model's view, and the model is what decides survivor worlds. `suppressed`
        # counts the swallows (every arm declares how many it owes, and the recording
        # asserts it got exactly that many); `stale_commits` counts the `Commit`s whose
        # backup advance the sequencer dropped (arm 5's return-before-durable); and
        # `returned_outcome` is the `ChainOutcome` the recorded transaction handed its
        # caller, which arm 5's permanence invariant is a statement about.
        self.suppress: Callable[[Stream, str, frozenset], bool] | None = None
        self.suppressed = 0
        self.stale_commits = 0
        self.returned_outcome: ChainOutcome | None = None

    # --- accessors (mechanical) --------------------------------------------------
    def mutations(self) -> list[Mutation]:
        return [event for event in self.events if type(event) is Mutation]

    def barriers(self) -> list[Barrier]:
        return [event for event in self.events if type(event) is Barrier]

    def commits(self) -> list[Commit]:
        return [event for event in self.events if type(event) is Commit]

    def commit_index(self, label: str) -> int:
        for index, event in enumerate(self.events):
            if type(event) is Commit and event.label == label:
                return index
        raise KeyError(label)

    def pending_before(self, index: int) -> dict[tuple, Unit]:
        """Replay events[:index], returning the key -> Unit overlay still pending there."""
        state: dict[tuple, Unit] = {}
        for event in self.events[:index]:
            if type(event) is Mutation:
                for unit in event.units:
                    state[unit.key] = unit
            elif type(event) is Barrier:
                for key in event.covered:
                    state.pop(key, None)
        return state

    def index_after(self, *, change: str) -> int:
        """The index right after the *last* Mutation whose `change`-typed entry unit
        leaves its object token with more than one live name.

        A cut-locating helper: `minimal-move`'s `link_anchor` gives its token a second
        live name (the anchor), and the later `transfer_noclobber` gives it a second
        live name again (the destination, replacing the source) -- both are
        `change="insert"` events leaving the token linked, so the *last* one is the cut
        where the destination and the still-durable anchor share one inode.
        """
        entries: dict[tuple[int, str], int] = {}
        reverse: dict[int, set[tuple[int, str]]] = {}
        match: int | None = None
        for index, event in enumerate(self.events):
            if type(event) is not Mutation:
                continue
            touched: list[Unit] = []
            for unit in event.units:
                if unit.key[0] != "entry":
                    continue
                entry_key = (unit.key[1], unit.key[2])
                if unit.change in ("insert", "replace"):
                    old = entries.pop(entry_key, None)
                    if old is not None:
                        reverse[old].discard(entry_key)
                    if unit.object_token is not None:
                        entries[entry_key] = unit.object_token
                        reverse.setdefault(unit.object_token, set()).add(entry_key)
                elif unit.change == "remove":
                    old = entries.pop(entry_key, None)
                    if old is not None:
                        reverse[old].discard(entry_key)
                touched.append(unit)
            for unit in touched:
                if (
                    unit.change == change
                    and unit.object_token is not None
                    and len(reverse.get(unit.object_token, ())) > 1
                ):
                    match = index + 1
        if match is None:
            raise KeyError(change)
        return match
