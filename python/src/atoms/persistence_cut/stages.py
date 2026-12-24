"""The stages of a recording, and the positions they label.

A stage is one of the engine's own store commits, or one of four marks derived from calls
that already pass the recording seam; nothing is instrumented in the engine. A position is
a cut with one survivor subset. It is labelled with the last stage durable at it, and
identified by that stage, its offset from it, and its survivor and pending keys, each
reduced to the role of the leaf it concerns, so that no transaction id, inode token or
name taken from run data enters an identity.
"""

from __future__ import annotations

import bisect
import dataclasses
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from atoms.chain.errors import ChainStateInvalid
from atoms.chain.inspect import STAGING_LEAF
from atoms.chain.model import RegisteredEntry, SettledEntry, decode_entry
from atoms.core.effects import Effect, occurrences
from atoms.core.scratch import CHAIN_LEAF, SCRATCH_ROLES, scratch_leaf
from atoms.fs.bootstrap import PROBE_DIRECTORY
from atoms.persistence_cut.stream import Barrier, Commit, Mutation, Stream, UnitKey
from atoms.store.blobs import BLOBS_DIRECTORY, SHA256_DIRECTORY
from atoms.store.workspace import STAGING_PARENT, WORK_PARENT

# The stage of a cut that precedes every stage of the recording: the seed world, with
# whatever the act did before the hold its transaction ran under.
SEED = "seed"
PREPARED = "prepared"
COMMITTED = "committed"
REGISTRATION_DURABLE = "registration-durable"
SETTLEMENT_DURABLE = "settlement-durable"
LEASE_ACQUIRED = "lease-acquired"
LEASE_RELEASED = "lease-released"

# The slot of the leaf at an effect's own path. An effect's scratch leaves take the
# engine's scratch role as their slot (`staging`, `work`, `tombstone`, `anchor`), and a
# move's two paths take its occurrence roles (`source`, `destination`).
LIVE = "live"

# The classes of the leaves the engine owns, by where its layout puts them.
CHAIN_ENTRY = "chain-entry"
CHAIN_STAGING = "chain-staging"
BLOB = "blob"
BLOB_STAGING = "blob-staging"
STAGING_DIRECTORY = "staging-directory"
WORK_DIRECTORY = "work-directory"
PROBE = "probe"
OTHER = "other"

# A unit key with everything run-specific removed: `(kind, effect id, slot)` for a leaf of
# one of the act's effects, `(kind, class, ordinal)` for a leaf the engine owns, and for a
# metadata key the field name after either.
ReducedKey = tuple[str | int, ...]


@dataclass(frozen=True)
class Stage:
    """One named point of a recording.

    `position` is the first cut at which the stage lies in the past: one past the index
    of a commit's or a barrier's event, and for a lock call the number of events recorded
    before it. `kind` is `commit` (a store commit, named by its label) or `mark` (derived).
    `co_located` says another stage has the same position, so the two share every cut and
    the later one labels them. `ordering_only` says the stage's own event leaves the
    durable state as it was, as taking or releasing a lock does: positions cover such a
    stage and it serves order assertions, but it adds no world of its own.
    """

    name: str
    position: int
    kind: str  # "commit" | "mark"
    co_located: bool = False
    ordering_only: bool = False


@dataclass(frozen=True)
class PositionIdentity:
    """What names a position without a token that changes between runs.

    `stage` is the last stage durable at the cut and `offset` the number of stream events
    between that stage and the cut. `survivors` and `pending` are the surviving keys and
    the keys pending at the cut, reduced and sorted, with the keys only capability probes
    touch left out. Two recordings of one act list equal identities, in equal order, from
    the act's `prepared` commit on; before it they need not, because the engine moves or
    removes staged blobs in the order of their digests.
    """

    stage: str
    offset: int
    survivors: tuple[ReducedKey, ...]
    pending: tuple[ReducedKey, ...]
    predecessors: tuple[ReducedKey, ...] = ()


@dataclass(frozen=True)
class Position:
    """One cut with one survivor subset.

    `stage` is the last durable stage's name (`seed` before the first) and `decided` says
    whether the `committed` commit precedes the cut. `cut` is kept for diagnosis and is
    not part of `identity`. A position of a bare stream, which has no stages and no effect
    ids, has no stage and no identity.
    """

    cut: int
    survivors: frozenset[UnitKey]
    stage: str | None
    decided: bool
    identity: PositionIdentity | None
    predecessors: frozenset[UnitKey] = frozenset()


# --- stages --------------------------------------------------------------------------------


def _chain_mark(image: bytes | None, txid: str) -> str | None:
    """The mark a chain entry with these bytes stands for, when it is `txid`'s own."""
    if image is None:
        return None
    try:
        _previous, entry = decode_entry(image)
    except ChainStateInvalid:
        return None
    if isinstance(entry, RegisteredEntry) and entry.txid == txid:
        return REGISTRATION_DURABLE
    if isinstance(entry, SettledEntry) and entry.txid == txid:
        return SETTLEMENT_DURABLE
    return None


def _chain_marks(stream: Stream, txid: str) -> list[Stage]:
    """The barriers that cover the chain's registration and settlement entries for `txid`.

    An entry is recognised by what it holds, the bytes written to its object before it
    took its name under the chain directory, never by that name.
    """
    project = stream.roots.get("project")
    chain = None if project is None else stream.seed_entries.get((project, CHAIN_LEAF))
    if chain is None:
        return []
    images: dict[int, bytes] = {}
    awaiting: dict[tuple, str] = {}
    marks: list[Stage] = []
    for index, event in enumerate(stream.events):
        if type(event) is Mutation:
            for unit in event.units:
                key = unit.key
                if key[0] == "data" and isinstance(unit.payload, bytes):
                    images[key[1]] = unit.payload
                elif (
                    key[0] == "entry"
                    and key[1] == chain
                    and key[2] != STAGING_LEAF
                    and unit.change == "insert"
                    and unit.object_token is not None
                ):
                    mark = _chain_mark(images.get(unit.object_token), txid)
                    if mark is not None:
                        awaiting[key] = mark
        elif type(event) is Barrier:
            for key in [key for key in awaiting if key in event.covered]:
                marks.append(Stage(awaiting.pop(key), index + 1, "mark"))
    return marks


def _lease_marks(stream: Stream, prepared: int) -> list[Stage]:
    """The one hold of the root's lock that encloses the `prepared` commit at event index
    `prepared`: the last `lock_exclusive` before that commit, and the close of that same
    descriptor. Other holds, and other descriptors on the lock file, are not marks."""
    taken = [
        call for call in stream.lock_calls if call.call == "lock_exclusive" and call.position <= prepared
    ]
    if not taken:
        return []
    acquired = taken[-1]
    marks = [Stage(LEASE_ACQUIRED, acquired.position, "mark", ordering_only=True)]
    for call in stream.lock_calls:
        if call.call == "close_fd" and call.descriptor == acquired.descriptor:
            marks.append(Stage(LEASE_RELEASED, call.position, "mark", ordering_only=True))
            break
    return marks


def derive_stages(stream: Stream, txid: str) -> tuple[Stage, ...]:
    """Every stage of one recorded act, in the order the act passes them.

    The store commits come with their labels. The marks, each at most once:
    `registration-durable` and `settlement-durable` are the barriers covering the chain
    entries for `txid`; `lease-acquired` and `lease-released` bound the lock hold that
    encloses the `prepared` commit. A mark whose event the stream does not hold is absent.
    Raises `ValueError` when two stages would take one name, which a position could then
    not be told apart by.
    """
    # Ranked so that a lock call sorts after the event it follows at the same position.
    found: list[tuple[int, int, Stage]] = []
    prepared: int | None = None
    for index, event in enumerate(stream.events):
        if type(event) is Commit:
            found.append((index + 1, 0, Stage(event.label, index + 1, "commit")))
            if event.label == PREPARED and prepared is None:
                prepared = index
    found.extend((mark.position, 0, mark) for mark in _chain_marks(stream, txid))
    if prepared is not None:
        found.extend((mark.position, 1, mark) for mark in _lease_marks(stream, prepared))
    stages = [stage for _position, _rank, stage in sorted(found, key=lambda item: item[:2])]

    repeated = sorted(name for name, count in Counter(stage.name for stage in stages).items() if count > 1)
    if repeated:
        raise ValueError(f"a recording's stage names must be distinct; repeated: {repeated}")
    shared = Counter(stage.position for stage in stages)
    return tuple(dataclasses.replace(stage, co_located=shared[stage.position] > 1) for stage in stages)


def decision_position(stages: Sequence[Stage]) -> int | None:
    """The position of the `committed` commit, or `None` for an act that never decided."""
    for stage in stages:
        if stage.kind == "commit" and stage.name == COMMITTED:
            return stage.position
    return None


# --- the role of the leaf a key concerns -----------------------------------------------------


def _engine_class(path: str | None) -> str:
    """The class of a leaf the engine owns, from where the engine's layout puts it."""
    if path is None:
        return OTHER
    parts = path.split("/")
    if parts[0] == "project":
        if len(parts) == 3 and parts[1] == CHAIN_LEAF:
            return CHAIN_STAGING if parts[2] == STAGING_LEAF else CHAIN_ENTRY
        return OTHER
    if parts[1] == STAGING_PARENT and len(parts) in (3, 4):
        return STAGING_DIRECTORY if len(parts) == 3 else BLOB_STAGING
    if parts[1] == WORK_PARENT and len(parts) == 3:
        return WORK_DIRECTORY
    if parts[1:3] == [BLOBS_DIRECTORY, SHA256_DIRECTORY] and len(parts) == 4:
        return BLOB
    if parts[1] == PROBE_DIRECTORY:
        return PROBE
    return OTHER


def reduce_keys(stream: Stream, txid: str, effects: Sequence[Effect], *, match_parent: bool = False) -> dict[tuple, ReducedKey]:
    """Every unit key of `stream`, reduced to its kind and the role of its leaf.

    An entry key concerns a name in a directory; a data or metadata key concerns an
    object, and takes the role of the name the object was first bound at.

    - A leaf of one of the act's effects is the effect's id and a slot: `live` for the
      leaf at the effect's path, and the engine's scratch role for a scratch leaf the
      engine generates for that effect (`staging`, and `work` for the directory a
      creation is built in). The names come from the recorded effects: the effect's own
      path, and the scratch names the engine's grammar generates from `txid`, the
      effect's id and each role. No pattern is read out of a name.
    - A leaf the engine owns is its class, from where the engine's layout puts it, and
      its ordinal within that class in stream order: names first appear as entry keys and
      objects as data or metadata keys, each counted on its own.
    - A metadata key keeps its field name after either.
    """
    live: dict[str, tuple[str, str]] = {}
    scratch: dict[str, tuple[str, str]] = {}
    parents: dict[str, str] = {}
    for effect in effects:
        found = occurrences(effect)
        for occurrence in found:
            live[f"project/{occurrence.path}"] = (effect.effect_id, LIVE if len(found) == 1 else occurrence.role)
        for role in sorted(SCRATCH_ROLES):
            leaf = scratch_leaf(txid, effect.effect_id, role)
            scratch[leaf] = (effect.effect_id, role)
            if match_parent and len(found) == 1 and role in ("staging", "tombstone"):
                parents[leaf] = f"project/{found[0].path}".rpartition("/")[0]

    labels = {token: label for label, token in stream.roots.items()}
    entries = dict(stream.seed_entries)
    # One name each object is bound at now, and the name it was first bound at.
    where: dict[int, tuple[int, str]] = {}
    for slot in sorted(entries):
        where.setdefault(entries[slot], slot)
    origin = dict(where)

    def path_of(token: int) -> str | None:
        label = labels.get(token)
        if label is not None:
            return label
        slot = where.get(token)
        parent = None if slot is None else path_of(slot[0])
        return None if slot is None or parent is None else f"{parent}/{slot[1]}"

    classified: dict[tuple[int, str], tuple[str, str] | str] = {}

    def classify(slot: tuple[int, str]) -> tuple[str, str] | str:
        """An effect's `(id, slot)` for one of its leaves, or the class of an engine leaf."""
        if slot not in classified:
            parent = path_of(slot[0])
            path = None if parent is None else f"{parent}/{slot[1]}"
            own_slot = slot[1] not in parents or parent == parents[slot[1]]
            effect_leaf = scratch.get(slot[1]) if own_slot else None
            if effect_leaf is None and path is not None:
                effect_leaf = live.get(path)
            classified[slot] = _engine_class(path) if effect_leaf is None else effect_leaf
        return classified[slot]

    names: dict[tuple[int, str], tuple[str, str | int]] = {}
    objects: dict[int, tuple[str, str | int]] = {}
    names_counted: Counter[str] = Counter()
    objects_counted: Counter[str] = Counter()

    def numbered(role: tuple[str, str] | str, counted: Counter[str]) -> tuple[str, str | int]:
        if not isinstance(role, str):
            return role
        counted[role] += 1
        return role, counted[role] - 1

    reduced: dict[tuple, ReducedKey] = {}
    for event in stream.events:
        if type(event) is not Mutation:
            continue
        for unit in event.units:
            key = unit.key
            if key[0] != "entry":
                token = key[1]
                if token not in objects:
                    first = origin.get(token)
                    objects[token] = numbered(OTHER if first is None else classify(first), objects_counted)
                reduced.setdefault(key, (key[0], *objects[token], *key[2:]))
                continue
            slot = (key[1], key[2])
            if slot not in names:
                names[slot] = numbered(classify(slot), names_counted)
            reduced.setdefault(key, ("entry", *names[slot]))
            displaced = entries.pop(slot, None)
            if displaced is not None and where.get(displaced) == slot:
                del where[displaced]
                other = next((bound for bound, token in entries.items() if token == displaced), None)
                if other is not None:
                    where[displaced] = other
            if unit.change in ("insert", "replace") and unit.object_token is not None:
                entries[slot] = unit.object_token
                where[unit.object_token] = slot
                origin.setdefault(unit.object_token, slot)
    return reduced


def _order(key: ReducedKey) -> tuple:
    """A total order over reduced keys, whose third part is a slot name or an ordinal."""
    slot = key[2]
    return (key[0], key[1], (0, slot, "") if isinstance(slot, int) else (1, 0, slot), key[3:])


class PositionLabels:
    """What labels the positions of one recording: the stage durable at a cut, whether
    the act is decided there, and the identity of the position."""

    def __init__(
        self,
        stream: Stream,
        txid: str,
        effects: Sequence[Effect],
        stages: Sequence[Stage],
        decision: int | None,
        first_cut: int,
        *, match_parent: bool = False,
    ) -> None:
        prepared = [stage.position for stage in stages if stage.kind == "commit" and stage.name == PREPARED]
        if len(prepared) != 1:
            raise ValueError(f"a recording holds one prepared commit, not {len(prepared)}")
        self.first_cut = first_cut
        # The first cut at which the act has a durable record.
        self.record_cut = prepared[0]
        self._stages = tuple(stages)
        self._positions = [stage.position for stage in self._stages]
        self._decision = decision
        self._reduced = reduce_keys(stream, txid, effects, match_parent=match_parent)
        self._pending: dict[int, tuple[ReducedKey, ...]] = {}

    def stage_at(self, cut: int) -> tuple[str, int]:
        """The last stage durable at `cut` and the cut it became durable at. Of stages
        sharing a position it is the last. Before every stage it is the seed."""
        index = bisect.bisect_right(self._positions, cut)
        if index == 0:
            return SEED, self.first_cut
        stage = self._stages[index - 1]
        return stage.name, stage.position

    def _pending_at(self, cut: int, pending: Sequence[tuple]) -> tuple[ReducedKey, ...]:
        if cut not in self._pending:
            reduced = tuple(sorted((self._reduced[key] for key in pending), key=_order))
            if len(set(reduced)) != len(reduced):
                repeated = sorted({key for key in reduced if reduced.count(key) > 1}, key=_order)
                raise AssertionError(
                    f"cut {cut}: two pending keys reduce to one role, so its positions cannot "
                    f"be told apart: {repeated}"
                )
            self._pending[cut] = reduced
        return self._pending[cut]

    def reduced(self, key: tuple) -> ReducedKey:
        return self._reduced[key]

    def label(
        self, cut: int, survivors: frozenset[UnitKey], chosen: Sequence[tuple], pending: Sequence[tuple],
        predecessors: frozenset[UnitKey] = frozenset(),
    ) -> Position:
        """The position at `cut` whose survivors are `survivors`. `pending` is the cut's
        pending keys without those only capability probes touch, and `chosen` the ones of
        them that survive."""
        name, since = self.stage_at(cut)
        identity = PositionIdentity(
            stage=name,
            offset=cut - since,
            survivors=tuple(sorted((self._reduced[key] for key in chosen), key=_order)),
            pending=self._pending_at(cut, pending),
            predecessors=tuple(sorted(map(self.reduced, predecessors), key=_order)),
        )
        return Position(cut, survivors, name, self._decision is not None and cut >= self._decision, identity, predecessors)
