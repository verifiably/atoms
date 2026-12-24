"""The durable world at a cut, and the survivor subsets applied on top of it."""

from __future__ import annotations

from dataclasses import dataclass

from atoms.persistence_cut.stream import Barrier, Commit, Mutation, Stream, Unit

# path (root-relative, e.g. "project/d/f.txt" or "metadata/.#~chain") ->
# ("file", bytes, mode) | ("file", bytes, mode, ("link-group", token)) | ("dir", mode) |
# ("symlink", target) -- the specification/the specification WorldState.tree shape.
WorldTree = dict[str, tuple]


@dataclass(frozen=True)
class WorldState:
    """The surviving world at a cut. `reconstruct` reads exactly two fields: `tree`
    (the specification public shape) and `backup_bytes` (the resolved backup content -- a
    bare, stream-independent `WorldState` must carry the bytes itself, since
    `reconstruct`'s signature takes no `Stream` to resolve `backup_id` through).
    `backup_id` is carried for identity/debugging only. `entries`/`modes`/`images` are
    the token-keyed working model `durable_state` folds into and `apply_survivors`
    extends before re-deriving `tree` -- `reconstruct` never reads them; they exist so
    `apply_survivors` can build on `durable_state`'s output without re-deriving it from
    `tree` (which has already lost per-token identity for non-linked files).

    All six fields are required and the dataclass is frozen: every constructor is
    `durable_state`/`apply_survivors` themselves (never a bare literal elsewhere), and
    an unfilled field silently defaulting to `{}` was exactly what let a stale,
    caller-mismatched `WorldState` slip past *without* the caller ever supplying the
    working model apply_survivors needed.
    """

    tree: WorldTree
    backup_id: int | None
    backup_bytes: bytes | None
    entries: dict[tuple[int, str], int]
    modes: dict[int, int]
    images: dict[int, bytes]


@dataclass(frozen=True)
class Skip:
    """An unrepresentable survivor subset: `reason` is one of
    `{"remove-without-target", "replace-without-target", "orphan-object-state"}`."""

    reason: str


def reverse_index(entries: dict[tuple[int, str], int]) -> dict[int, set[tuple[int, str]]]:
    reverse: dict[int, set[tuple[int, str]]] = {}
    for key, token in entries.items():
        reverse.setdefault(token, set()).add(key)
    return reverse


def _relink(
    entry_key: tuple[int, str],
    token: int | None,
    entries: dict[tuple[int, str], int],
    reverse: dict[int, set[tuple[int, str]]],
) -> None:
    old = entries.pop(entry_key, None)
    if old is not None:
        reverse[old].discard(entry_key)
    if token is not None:
        entries[entry_key] = token
        reverse.setdefault(token, set()).add(entry_key)


def apply_unit(
    unit: Unit,
    entries: dict[tuple[int, str], int],
    modes: dict[int, int],
    images: dict[int, bytes],
    reverse: dict[int, set[tuple[int, str]]],
    *,
    strict: bool,
) -> str | None:
    """Apply one unit's effect in place; return a Skip reason, or `None` on success.

    `strict=True` (`apply_survivors`) enforces the specification structural-applicability
    rules -- a `remove`/`replace` needs a durable-or-included target, an `image`/`mode`
    needs a durable-or-included name -- because it is judging a *hypothetical* survivor
    subset for representability. `strict=False` (`durable_state`) is folding *real*
    history: every barrier-covered unit really happened, so it always applies --
    including a `remove`/`replace` whose target was itself never durable (a net no-op:
    `_relink` already treats a missing prior entry as "nothing to unlink") and an
    `image`/`mode` for a token with no durable name yet (stored regardless; it simply
    stays unreachable, and therefore absent from `_materialize_tree`'s output, until a
    later durable insert gives the token a name).
    """
    key = unit.key
    if key[0] == "entry":
        entry_key = (key[1], key[2])
        if unit.change == "insert":
            _relink(entry_key, unit.object_token, entries, reverse)
            return None
        if unit.change == "replace":
            if strict and entry_key not in entries:
                return "replace-without-target"
            _relink(entry_key, unit.object_token, entries, reverse)
            return None
        if unit.change == "remove":
            if strict and entry_key not in entries:
                return "remove-without-target"
            _relink(entry_key, None, entries, reverse)
            return None
        raise AssertionError(f"unknown entry change: {unit.change!r}")
    if key[0] == "data":
        token = key[1]
        if strict and not reverse.get(token):
            return "orphan-object-state"
        images[token] = unit.payload  # type: ignore[assignment]
        return None
    if key[0] == "meta":
        token, field_name = key[1], key[2]
        if field_name != "mode":
            # xattr fields carry no reconstructed/digested state (the specification/the specification
            # tree shapes and `world_digest` name path/kind/mode/content/symlink/
            # link-group only) -- applying one is a structural no-op, not a skip.
            return None
        if strict and not reverse.get(token):
            return "orphan-object-state"
        modes[token] = unit.payload  # type: ignore[assignment]
        return None
    raise AssertionError(f"unknown unit key kind: {key[0]!r}")


def _materialize_tree(
    stream: Stream,
    entries: dict[tuple[int, str], int],
    modes: dict[int, int],
    images: dict[int, bytes],
) -> WorldTree:
    by_parent: dict[int, list[tuple[str, int]]] = {}
    for (parent_token, name), token in entries.items():
        by_parent.setdefault(parent_token, []).append((name, token))

    tree: WorldTree = {}
    token_paths: dict[int, list[str]] = {}

    def mode_of(token: int) -> int:
        return modes.get(token, stream.creation_modes.get(token, 0))

    def walk(token: int, path: str) -> None:
        inode = stream.inodes[token]
        if inode.kind == "directory":
            tree[path] = ("dir", mode_of(token))
            for name, child in sorted(by_parent.get(token, ())):
                walk(child, f"{path}/{name}")
        elif inode.kind == "symlink":
            tree[path] = ("symlink", inode.symlink_target)
        else:
            token_paths.setdefault(token, []).append(path)

    for label, root_token in stream.roots.items():
        for name, child in sorted(by_parent.get(root_token, ())):
            walk(child, f"{label}/{name}")

    for token, paths in token_paths.items():
        content = images.get(token, b"")
        mode = mode_of(token)
        if len(paths) > 1:
            for path in paths:
                tree[path] = ("file", content, mode, ("link-group", token))
        else:
            tree[paths[0]] = ("file", content, mode)

    return tree


def durable_state(stream: Stream, cut: int) -> WorldState:
    """Fold events `0..cut` into the durable world: the seed tree, each
    `Barrier`'s covered pending units moved into the durable tree (keyed replacement --
    the last pending `Unit` at a key wins), and the latest `Commit`'s backup. Units
    still pending at `cut` are *not* included here -- `apply_survivors` extends this
    with a chosen survivor subset of them.
    """
    if cut <= 0:
        return WorldState({}, None, None, {}, {}, {})

    entries = dict(stream.seed_entries)
    modes = dict(stream.seed_modes)
    images: dict[int, bytes] = {token: bytes(data) for token, data in stream.seed_images.items()}
    reverse = reverse_index(entries)
    backup_id: int | None = 0
    backup_bytes = stream.backups.get(0)
    pending: dict[tuple, Unit] = {}

    for event in stream.events[1:cut]:
        if type(event) is Mutation:
            for unit in event.units:
                pending[unit.key] = unit
        elif type(event) is Barrier:
            for key in event.covered:
                unit = pending.pop(key, None)
                if unit is None:
                    continue
                apply_unit(unit, entries, modes, images, reverse, strict=False)
        elif type(event) is Commit:
            backup_id = event.backup_id
            backup_bytes = stream.backups.get(event.backup_id)

    tree = _materialize_tree(stream, entries, modes, images)
    return WorldState(tree, backup_id, backup_bytes, entries, modes, images)


def pending_with_positions(stream: Stream, cut: int) -> dict[tuple, tuple[int, Unit]]:
    """Like `Stream.pending_before`, but keeping each surviving key's stream position."""
    state: dict[tuple, tuple[int, Unit]] = {}
    for index, event in enumerate(stream.events[:cut]):
        if type(event) is Mutation:
            for unit in event.units:
                state[unit.key] = (index, unit)
        elif type(event) is Barrier:
            for key in event.covered:
                state.pop(key, None)
    return state


def pending_keys_at(stream: Stream, cut: int) -> frozenset[tuple]:
    """The pending overlay's keys at `cut` (`Stream.pending_before(cut)`), as a set."""
    return frozenset(stream.pending_before(cut))


def chosen_order(key: tuple) -> tuple:
    """The `entry`-before-`data`/`meta` tie-break `apply_survivors` and every one of
    `enumerate_cells`'s applicability passes share -- one engine, one ordering rule
    (CRITICAL 2): within one stream position (`create_exclusive`'s insert+mode land in
    the same event), an entry unit must apply before a data/meta unit, since a
    data/meta unit's strict reachability check needs its own entry-insert already
    applied when both are chosen from the same event; the unit key itself breaks any
    remaining tie deterministically, since a `frozenset`'s iteration order is
    hash-seed-dependent and skip accounting needs reproducible ordering across runs.
    """
    return (0 if key[0] == "entry" else 1, key)


def ordered_units(
    cut: int,
    positioned: dict[tuple, tuple[int, Unit]],
    survivors: frozenset[tuple],
    predecessors: tuple[tuple[int, Unit], ...],
) -> list[tuple[int, Unit]]:
    """Replay each version at its own event, even when two versions share a key."""
    chosen = list(predecessors)
    for key in survivors:
        if key not in positioned:
            raise KeyError(f"not a pending key at cut {cut}: {key!r}")
        chosen.append(positioned[key])
    return sorted(chosen, key=lambda item: (item[0], chosen_order(item[1].key)))


def apply_chosen(
    state: WorldState,
    stream: Stream,
    cut: int,
    positioned: dict[tuple, tuple[int, Unit]],
    survivors: frozenset[tuple],
    predecessors: tuple[tuple[int, Unit], ...] = (),
) -> WorldState | Skip:
    """`apply_survivors`'s engine, taking an already-computed `positioned` (Important
    4: `enumerate_cells` computes `pending_with_positions` once per cut and shares it
    across every combo's applicability pass and its final `WorldState`, rather than
    recomputing an O(events) replay per combo)."""
    chosen = ordered_units(cut, positioned, survivors, predecessors)

    entries = dict(state.entries)
    modes = dict(state.modes)
    images = dict(state.images)
    reverse = reverse_index(entries)

    for _, unit in chosen:
        reason = apply_unit(unit, entries, modes, images, reverse, strict=True)
        if reason is not None:
            return Skip(reason)

    tree = _materialize_tree(stream, entries, modes, images)
    return WorldState(tree, state.backup_id, state.backup_bytes, entries, modes, images)


def apply_survivors(
    state: WorldState, stream: Stream, cut: int, survivors: frozenset[tuple],
    predecessors: frozenset[tuple] = frozenset(),
) -> WorldState | Skip:
    """Apply the chosen pending keys **in stream order** against `state`'s durable tree. Every key must be pending at `cut` -- `pending_keys_at(stream, cut)`
    is the closed universe callers choose subsets from; a key outside it is a caller
    bug, not a representability question, and raises rather than skipping silently.

    The *first* structurally inapplicable unit -- a `remove`/`replace` whose target
    entry is absent, or `image`/`mode` state for a token with no durable-or-included
    name anywhere -- makes the whole subset unrepresentable: returns `Skip(reason)`
    immediately, without partially applying the rest.
    """
    positioned = pending_with_positions(stream, cut)
    earlier = tuple(pending_with_positions(stream, positioned[key][0])[key] for key in predecessors)
    return apply_chosen(state, stream, cut, positioned, survivors, earlier)


def maximal_survivors(stream: Stream, cut: int) -> frozenset[tuple]:
    """The largest subset of `pending_keys_at(stream, cut)` `apply_survivors` accepts
    whole -- the specification "every pending unit surviving" fidelity check, computed
    correctly in the presence of transient, never-durable churn.

    Keyed replacement forgets a key's earlier pending `Unit` the moment a later one at
    the *same* key supersedes it -- so an object created and fully removed again before
    any barrier ever covers it leaves its `data`/`meta` keys (a different key per
    field, never superseded) permanently orphaned, and can leave a `remove` pending
    whose target was never durable and whose insert is gone. Every such leftover key is
    unconditionally excludable: applying it or not changes nothing observable (a
    `remove` with no target is already a no-op; `data`/`meta` for a nameless token
    never surfaces in `_materialize_tree`), and the specification own `apply_survivors`
    Step-3 text calls this shape "an unreachable inode carries no observable state" --
    so dropping it, rather than letting one leftover key fail an otherwise-legitimate
    full-survival reconstruction, is what "every pending unit surviving" means when
    some pending units are structurally inert. A greedy pass -- include a key only if
    it applies cleanly against everything already accepted, in stream order -- is
    exactly this: every kept key was truly reachable when it landed, and every dropped
    key was inert by construction, never a discarded *observable* change.
    """
    base = durable_state(stream, cut)
    positioned = pending_with_positions(stream, cut)
    ordered = sorted(
        positioned.values(), key=lambda item: (item[0], 0 if item[1].key[0] == "entry" else 1)
    )
    entries = dict(base.entries)
    modes = dict(base.modes)
    images = dict(base.images)
    reverse = reverse_index(entries)
    accepted: set[tuple] = set()
    for _, unit in ordered:
        reason = apply_unit(unit, entries, modes, images, reverse, strict=True)
        if reason is None:
            accepted.add(unit.key)
    return frozenset(accepted)
