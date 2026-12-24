"""Reviewed ext4 configurations and the histories of pending same-directory renames."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations, product

from atoms.core.effects import CreateFileNoClobber, DeletePath, Effect, ReplaceFile
from atoms.core.errors import CapabilityUnavailable
from atoms.core.scratch import scratch_leaf
from atoms.fs.volume import AllowlistEntry, StorageProfile, VolumeConfiguration
from atoms.persistence_cut.stages import ReducedKey
from atoms.persistence_cut.state import durable_state
from atoms.persistence_cut.stream import Barrier, Commit, Mutation, Stream, Unit

_REVIEWED = frozenset(
    VolumeConfiguration(
        backend_id="linux",
        backend_revision="linux-4",
        kernel_identifier="7.3.6-arch1-1",
        filesystem_type="ext4",
        barrier_options=("async", "barrier=1", "commit=5", "data=ordered"),
        durability_features=("compat=0x3c", f"incompat={mask}", "ro_compat=0x46b"),
    )
    for mask in ("0x246", "0x2c6")
)


def require_ext4_jbd2(entry: AllowlistEntry) -> None:
    """Check the reviewed domain after the caller matches the actual production root."""
    if entry.configuration not in _REVIEWED or entry.storage != StorageProfile("flush-honoring-disk.v1"):
        raise CapabilityUnavailable(f"configuration outside the reviewed ext4-jbd2 domain: {entry!r}")


@dataclass(frozen=True)
class Rename:
    """Two pending versions from one event and the insertion it may hide."""

    live: tuple
    scratch: tuple
    predecessor: tuple[int, Unit] | None

    @property
    def keys(self) -> frozenset[tuple]:
        return frozenset((self.live, self.scratch))


@dataclass(frozen=True)
class PairCount:
    live: ReducedKey
    scratch: ReducedKey
    predecessor: ReducedKey | None
    choices: int
    excluded_singletons: int = 2


@dataclass(frozen=True)
class RenameCut:
    stage: str
    offset: int
    pairs: tuple[PairCount, ...]
    independent: int
    removed: int
    added: int
    legal: int
    skips: dict[str, int]
    new_cells: int
    deduped: int


def _endpoints(stream: Stream, entries: dict, txid: str, effect) -> tuple[tuple, tuple]:
    parent = stream.roots["project"]
    *parents, name = effect.path.split("/")
    for part in parents:
        if (parent, part) not in entries:
            raise ValueError("rename parent is missing")
        parent = entries[parent, part]
    role = "tombstone" if isinstance(effect, DeletePath) else "staging"
    return ("entry", parent, name), ("entry", parent, scratch_leaf(txid, effect.effect_id, role))


def _match(
    stream: Stream, index: int, units: tuple[Unit, ...], entries: dict, pending: dict,
    live: tuple, scratch: tuple, effect, undo: bool,
) -> Rename:
    """Require the exact input and output tokens, including absence for a transfer."""
    keys = {live, scratch}
    if len(units) != 2 or {u.key for u in units} != keys:
        raise ValueError("rename endpoints do not match the effect and parent")
    before = {key: entries.get(key[1:]) for key in keys}
    if isinstance(effect, ReplaceFile):
        if None in before.values() or before[live] == before[scratch]:
            raise ValueError("rename exchange requires two distinct files")
        expected = {live: ("replace", before[scratch]), scratch: ("replace", before[live])}
    else:
        source, target = (live, scratch) if isinstance(effect, DeletePath) != undo else (scratch, live)
        token = before[source]
        if token is None or before[target] is not None:
            raise ValueError("rename transfer needs an occupied source and vacant destination")
        expected = {source: ("remove", token), target: ("insert", token)}
    if any((u.change, u.object_token) != expected[u.key] for u in units):
        raise ValueError("rename operation or inode tokens do not match")

    earlier = pending.get(scratch)
    if live in pending:
        raise ValueError("overlapping rename at the live name")
    if earlier is not None:
        if undo or isinstance(effect, DeletePath) or len(earlier) != 1:
            raise ValueError("ambiguous rename predecessor")
        start, insert = earlier[0]
        if sum(token == insert.object_token for token in entries.values()) != 1:
            raise ValueError("ambiguous rename staging inode")
        if (insert.change != "insert" or insert.object_token != before[scratch]
                or stream.events[start] != Mutation((insert,))):
            raise ValueError("rename predecessor is not the staged file")
        before[scratch] = None
    base = durable_state(stream, index)
    if any(base.entries.get(key[1:]) != token for key, token in before.items()):
        raise ValueError("rename inputs missing from durable base")
    return Rename(live, scratch, None if earlier is None else earlier[0])


def pending_renames(
    stream: Stream, txid: str, effects: Sequence[Effect], prepared: int,
) -> dict[int, tuple[Rename, ...]]:
    """Follow names in successful event order. Only the act's own slots can form a pair."""
    windows = {
        f"{effect.effect_id}-{state}": (effect, state == "undo_started")
        for effect in effects if isinstance(effect, (CreateFileNoClobber, ReplaceFile, DeletePath))
        for state in ("started", "undo_started")
    }
    slots = {
        scratch_leaf(txid, effect.effect_id, "tombstone" if isinstance(effect, DeletePath) else "staging"): effect
        for effect in effects if isinstance(effect, (CreateFileNoClobber, ReplaceFile, DeletePath))
    }
    forward: dict[str, dict[tuple, int | None]] = {}
    builds: dict[tuple, int] = {}
    entries = dict(stream.seed_entries)
    active: list[Rename] = []
    pending: dict[tuple, list[tuple[int, Unit]]] = {}
    result = {}
    window = None
    for index, event in enumerate(stream.events):
        if isinstance(event, Commit):
            window = windows.get(event.label) if index >= prepared else None
        elif isinstance(event, Barrier):
            for pair in tuple(active):
                covered = pair.keys & event.covered
                if covered:
                    if covered != pair.keys:
                        raise ValueError("partial rename barrier")
                    base = durable_state(stream, index + 1)
                    if any(base.entries.get(k[1:]) != entries.get(k[1:]) for k in pair.keys):
                        raise ValueError("rename barrier lost an endpoint")
                    active.remove(pair)
            for key in event.covered:
                pending.pop(key, None)
        elif isinstance(event, Mutation):
            units = tuple(unit for unit in event.units if unit.key[0] == "entry")
            keys = {unit.key for unit in units}
            if any(pair.keys & keys for pair in active):
                raise ValueError("overlapping pending rename")
            if index >= prepared and len(units) > 1:
                for key in keys:
                    owner = slots.get(key[2])
                    if owner is None:
                        continue
                    if key[1] not in stream.inodes:
                        raise ValueError("unknown rename parent")
                    if ((window is None or window[0] != owner)
                            and key == _endpoints(stream, entries, txid, owner)[1]):
                        raise ValueError("rename outside the effect journal window")
            if window and units:
                effect, undo = window
                live, scratch = _endpoints(stream, entries, txid, effect)
                if live in keys or (scratch in keys and len(units) > 1):
                    pair = _match(stream, index, event.units, entries, pending, live, scratch, effect, undo)
                    if undo:
                        actual = {key: entries.get(key[1:]) for key in pair.keys}
                        if forward.pop(effect.effect_id, None) != actual:
                            raise ValueError("rename undo is not the inverse of the recorded operation")
                    else:
                        if effect.effect_id in forward:
                            raise ValueError("duplicate forward rename")
                        forward[effect.effect_id] = {
                            u.key: None if u.change == "remove" else u.object_token for u in units
                        }
                    active.append(pair)
                elif scratch in keys:
                    # A tombstone only moves in pairs. A staging file can also be
                    # built or unlinked after undo (including an abandoned build).
                    if isinstance(effect, DeletePath) or len(event.units) != 1 or effect.effect_id in forward:
                        raise ValueError("incomplete rename at scratch")
                    unit, = event.units
                    token = unit.object_token
                    if undo:
                        if (unit.change != "remove" or token is None or token != builds.get(scratch)
                                or token != entries.get(scratch[1:])):
                            raise ValueError("rename cleanup does not remove the staged inode")
                        del builds[scratch]
                    else:
                        if (unit.change != "insert" or scratch[1:] in entries or scratch in builds
                                or token is None or token in entries.values() or token not in stream.creation_modes
                                or token not in stream.inodes or stream.inodes[token].kind != "file"):
                            raise ValueError("rename staging requires a fresh file")
                        builds[scratch] = token
            for unit in units:
                pending.setdefault(unit.key, []).append((index, unit))
                if unit.change == "remove":
                    entries.pop(unit.key[1:], None)
                elif unit.object_token is not None:
                    entries[unit.key[1:]] = unit.object_token
        if active:
            result[index + 1] = tuple(active)
    return result


def choices(transactional: tuple, sizes: Sequence[int], pairs: tuple[Rename, ...]):
    """Product in pair-event order. A predecessor-only choice has no last-write keys."""
    if not pairs:
        for size in sizes:
            for combo in combinations(transactional, size):
                yield combo, ()
        return
    grouped = frozenset().union(*(pair.keys for pair in pairs))
    if not grouped.issubset(transactional):
        raise ValueError("rename endpoint missing from transactional keys")
    rest = tuple(key for key in transactional if key not in grouped)
    axes = [(0, 1, 2) if pair.predecessor else (0, 2) for pair in pairs]
    for selected in product(*axes):
        whole = tuple(k for pair, n in zip(pairs, selected, strict=True) if n == 2 for k in (pair.live, pair.scratch))
        prior = tuple(pair.predecessor for pair, n in zip(pairs, selected, strict=True) if n and pair.predecessor)
        for size in range(len(rest) + 1):
            for combo in combinations(rest, size):
                yield whole + combo, prior
