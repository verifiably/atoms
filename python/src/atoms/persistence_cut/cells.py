"""The survivor product: every reconstructible cell of a stream, and its accounting."""

from __future__ import annotations

import dataclasses
import hashlib
import math
from collections import Counter
from dataclasses import dataclass
from typing import cast

from atoms.persistence_cut.renames import PairCount, Rename, RenameCut, choices
from atoms.persistence_cut.stages import Position, PositionLabels
from atoms.persistence_cut.state import (
    Skip,
    WorldState,
    WorldTree,
    apply_chosen,
    apply_survivors,
    apply_unit,
    durable_state,
    ordered_units,
    pending_keys_at,
    pending_with_positions,
    reverse_index,
)
from atoms.persistence_cut.stream import Mutation, Stream, Unit, UnitKey


def _probe_root_token(stream: Stream) -> int | None:
    """The token naming `metadata/probe` (`atoms.fs.bootstrap.PROBE_DIRECTORY`) --
    created at seed-owned bootstrap (the specification: bootstrap publication is seed's, not
    recorded), so it lives in `seed_entries`, never as a recorded `Mutation`."""
    metadata_root = stream.roots.get("metadata")
    if metadata_root is None:
        return None
    return stream.seed_entries.get((metadata_root, "probe"))


def probe_classification(stream: Stream) -> tuple[frozenset[int], dict[int, frozenset[int]]]:
    """`(probe_tokens, token_parents)` for the whole stream, computed once (it is
    cut-independent) and shared by every cut's classification:

    `probe_tokens` is every token that *is* `metadata/probe`, or is transitively
    contained by it -- `src/atoms/fs/probe.py`'s capability probing nests freely
    (`src`/`dst` link-anchor probing creates and populates its own child
    directories), so membership is discovered by a single forward pass: an object
    inserted under an already-known probe parent is itself a probe token from then on
    (a child cannot be created before its parent).

    `token_parents` is, for every token that was ever named by an `entry` unit
    (`insert`/`replace`, anywhere in the stream) or by a seed-era entry, the set of
    every *parent* token it was ever bound under -- the CONTROLLER ruling's
    `data`/`meta` classification ("every name its token ever held lives there") reads
    directly off this.
    """
    probe_root = _probe_root_token(stream)
    probe_tokens: set[int] = {probe_root} if probe_root is not None else set()
    token_parents: dict[int, set[int]] = {}
    for (parent, _name), token in stream.seed_entries.items():
        token_parents.setdefault(token, set()).add(parent)
    for event in stream.events:
        if type(event) is not Mutation:
            continue
        for unit in event.units:
            if unit.key[0] != "entry" or unit.change not in ("insert", "replace"):
                continue
            if unit.object_token is None:
                continue
            parent = unit.key[1]
            token_parents.setdefault(unit.object_token, set()).add(parent)
            if parent in probe_tokens:
                probe_tokens.add(unit.object_token)
    return frozenset(probe_tokens), {
        token: frozenset(parents) for token, parents in token_parents.items()
    }


def is_probe_noise(
    key: tuple,
    probe_tokens: frozenset[int],
    token_parents: dict[int, frozenset[int]],
) -> bool:
    """CONTROLLER ruling #1: an `entry` key is probe-noise iff its parent lies in the
    `probe/` subtree; a `data`/`meta` key is probe-noise iff *every* parent its token
    was ever bound under does -- a token with no recorded binding at all (should not
    occur; every `data`/`meta` unit's token was named by some `entry` insert) is
    conservatively TRANSACTIONAL, never silently folded away.
    """
    if key[0] == "entry":
        return key[1] in probe_tokens
    parents = token_parents.get(key[1])
    return bool(parents) and parents <= probe_tokens


def _tree_digest(tree: WorldTree) -> str:
    """A deterministic dedupe key for a `WorldState.tree` (design's `(state digest,
    backup_id)` dedupe pair) -- not a security digest, only stable ordering."""
    digest = hashlib.sha256()
    for path, value in sorted(tree.items()):
        digest.update(path.encode())
        digest.update(b"\0")
        digest.update(repr(value).encode())
        digest.update(b"\0")
    return digest.hexdigest()


class PendingCapExceeded(Exception):
    """A cut's pending *transactional* key count exceeded `survivor_product`'s
    `pending_cap` -- loud, never sampled: "a cap breach means the model
    or the engine changed, and the matrix must say so.\""""


@dataclass(frozen=True)
class Cell:
    """One reconstructible world at a cut: the chosen pending-key subset (the
    transactional combo plus whichever probe-noise keys folded in) and the
    `WorldState` `apply_survivors`' own engine built from it.

    `positions` is every cut and survivor subset the enumeration found this world at, in
    the order it met them; `cut` and `survivors` are those of the first. A cell built
    outside the enumeration, to name one tuple, has none.
    """

    cut: int
    survivors: frozenset[UnitKey]
    state: WorldState
    positions: tuple[Position, ...] = ()
    predecessors: frozenset[UnitKey] = frozenset()


@dataclass(frozen=True)
class SweepAccounting:
    """The sweep's bookkeeping: how many cells were kept, how many worlds deduped away
    (identical `(tree digest, backup_id)`), how many survivor subsets were skipped by
    reason, and `probe_folded` -- the total count of probe-noise keys folded into a
    *kept* cell across the whole sweep (summed, not deduplicated: a probe-noise key
    folded into ten different cells counts ten times), evidence that probe-noise
    reclamation actually ran rather than merely being declared.

    `positions_covered` is the number of positions kept over all cells: every survivor
    subset that rebuilt to a world, whether that world was new or already held, so it is
    `cells + deduped`. `left_out` counts, by the stage durable at the cut, the survivor
    subsets a boundary policy did not attempt; it is empty when nothing was left out.
    """

    cells: int
    deduped: int
    skips: dict[str, int]
    probe_folded: int
    positions_covered: int
    left_out: dict[str, int]
    rename_model: str = "independent"
    rename_cuts: tuple[RenameCut, ...] = ()


def _fold(
    cut: int,
    base: WorldState,
    positioned: dict[tuple, tuple[int, Unit]],
    mandatory: frozenset[tuple],
    optional: frozenset[tuple],
    predecessors: tuple[tuple[int, Unit], ...] = (),
    required: frozenset[tuple] = frozenset(),
) -> tuple[str | None, frozenset[tuple]]:
    """One applicability pass, in true stream order, over `mandatory | optional` --
    CRITICAL 2: the *same* engine (`chosen_order`'s tie-break, `apply_unit`'s strict
    rules) that judges the final `Cell`, not a second, differently-ordered one. A
    `mandatory` (chosen transactional survivor) unit that fails aborts the whole combo
    immediately, returning its `Skip` reason and no accepted optionals -- matching
    `apply_survivors`' own all-or-nothing contract for a chosen key. An `optional`
    (probe-noise) unit that fails is simply excluded and the pass continues: the
    maximal-applicable probe-noise fold (`maximal_survivors`'s own greedy philosophy,
    the specification "an unreachable inode carries no observable state"), computed by
    exactly the ordering that will later re-apply it, so a fold decision can never
    diverge from what `apply_survivors` itself would say about the same merged set --
    `apply_unit` never mutates on failure, so an excluded optional key leaves no trace
    for the units still to come.
    """
    ordered = ordered_units(cut, positioned, mandatory | optional, predecessors)
    entries = dict(base.entries)
    modes = dict(base.modes)
    images = dict(base.images)
    reverse = reverse_index(entries)
    accepted: set[tuple] = set()
    for _, unit in ordered:
        key = unit.key
        reason = apply_unit(unit, entries, modes, images, reverse, strict=True)
        if reason is not None and key in required:
            raise ValueError(f"cut {cut}: required rename unit {key!r} failed: {reason}")
        if key not in optional:
            if reason is not None:
                return reason, frozenset()
        elif reason is None:
            accepted.add(key)
    return None, frozenset(accepted)


def final_rename_state(stream: Stream, pairs: tuple[Rename, ...]) -> WorldState:
    """Keep the complete terminal rename history, folding applicable churn around it."""
    cut = len(stream.events)
    base = durable_state(stream, cut)
    positioned = pending_with_positions(stream, cut)
    required = frozenset(key for pair in pairs for key in pair.keys)
    earlier = tuple(pair.predecessor for pair in pairs if pair.predecessor is not None)
    _, accepted = _fold(cut, base, positioned, required, frozenset(positioned) - required, earlier, required)
    result = apply_chosen(base, stream, cut, positioned, required | accepted, earlier)
    if isinstance(result, Skip):
        raise ValueError(f"terminal rename replay disagrees with fold: {result.reason}")  # noqa: TRY004 - inconsistent replay
    return result


def _boundary_sizes(pending: int) -> list[int]:
    """The subset sizes of the boundary family over `pending` keys: none, each alone,
    each absent, all."""
    return sorted({0, 1, pending - 1, pending} & set(range(pending + 1)))


def survivor_product(
    stream: Stream,
    *,
    pending_cap: int = 12,
    labels: PositionLabels | None = None,
    boundary: bool = False,
    renames: dict[int, tuple[Rename, ...]] | None = None,
) -> tuple[tuple[Cell, ...], SweepAccounting]:
    """Every reconstructible cell of `stream`, materialized (erratum 2 -- a pair, never
    an iterator): walk every cut index (the specification "an index into the recorded
    stream"), split that cut's pending keys into TRANSACTIONAL and probe-noise
    (`is_probe_noise`; CONTROLLER ruling #1), and take the full powerset over the
    transactional keys **of every kind** (`entry`, `data`, `meta`) -- the specification
    full-independence adversary, restored: a scenario's own mode/content axis is
    genuinely combinatorial (a create's entry landing without its paired mode unit is
    the specification own reconstructible shape), so it is swept, not folded away.

    Every transactional combo is completed by the maximal-applicable probe-noise fold
    (`_fold`) -- capability probing's own churn is unconditionally reclaimed at lease
    entry (`atoms.fs.bootstrap.reclaim_probe_survivors`) regardless of which
    transactional units happen to survive a given cut, so it contributes at most one
    deterministic outcome per combo, never an independent branch (ruling #3).

    `pending_cap` bounds the cut's transactional pending-key count (every kind, not
    just `entry`) before the walk raises `PendingCapExceeded` -- loud, never sampled.
    Measured across every synthetic scenario, the transactional dimension never exceeds
    6 simultaneously pending keys (probe-noise separately reaches 24-51) -- comfortably
    under the default cap, and matching the specification "the engine's barrier discipline
    keeps pending sets small" read as being about the engine's *own* transactional
    surface, not capability-probing scratch.

    Identical `(tree digest, backup_id)` worlds are one cell -- expected and common,
    since many adjacent cuts share the same durable base and the same transactional
    powerset. The cell keeps every position that reached it, so a state first produced
    before the decision and met again after it is seen from both sides.

    A bare stream, given without `labels`, is walked from cut 0 and its positions carry
    no stage and no identity. With the `labels` of a recording the walk starts at the
    recording's first cut and every position is labelled. `boundary` narrows the cuts
    before the act's `prepared` commit, and only those, to four families of survivor
    subsets -- none, all, each key alone, each key absent -- with no cap there, and
    counts what that left out in `SweepAccounting.left_out`; from `prepared` on the full
    product runs under the original key cap either way. When supplied, `renames`
    replaces only the axes of pending eligible pairs. A bare stream has no such commit, so
    `boundary` without `labels` raises `ValueError`.
    """
    if boundary and labels is None:
        raise ValueError(
            "the boundary family is bounded by a recording's prepared commit; a bare stream has none"
        )
    probe_tokens, token_parents = probe_classification(stream)

    cells: list[Cell] = []
    positions: list[list[Position]] = []
    seen: dict[tuple[str, int | None], int] = {}
    deduped = 0
    skips: dict[str, int] = {}
    probe_folded = 0
    left_out: dict[str, int] = {}
    rename_cuts = []

    for cut in range(0 if labels is None else labels.first_cut, len(stream.events) + 1):
        pending = pending_keys_at(stream, cut)
        transactional = tuple(
            sorted(
                key for key in pending
                if not is_probe_noise(key, probe_tokens, token_parents)
            )
        )
        probe_keys = frozenset(
            key for key in pending if is_probe_noise(key, probe_tokens, token_parents)
        )
        if boundary and labels is not None and cut < labels.record_cut:
            sizes = _boundary_sizes(len(transactional))
            omitted = 2 ** len(transactional) - sum(math.comb(len(transactional), size) for size in sizes)
            if omitted:
                window, _since = labels.stage_at(cut)
                left_out[window] = left_out.get(window, 0) + omitted
        else:
            if len(transactional) > pending_cap:
                raise PendingCapExceeded(
                    f"cut {cut}: {len(transactional)} pending transactional keys exceeds "
                    f"pending_cap={pending_cap}"
                )
            sizes = list(range(len(transactional) + 1))
        base = durable_state(stream, cut)
        positioned = pending_with_positions(stream, cut)
        pairs = () if renames is None else renames.get(cut, ())
        required = frozenset(key for pair in pairs for key in pair.keys)
        before_cells, before_deduped = len(cells), deduped
        missed: Counter[str] = Counter()
        for combo, earlier in choices(transactional, sizes, pairs):
            mandatory = frozenset(combo)
            reason, accepted = _fold(cut, base, positioned, mandatory, probe_keys, earlier, required)
            if reason is not None:
                missed[reason] += 1
                continue
            survivors = mandatory | accepted
            result = apply_chosen(base, stream, cut, positioned, survivors, earlier)
            if isinstance(result, Skip):
                raise AssertionError(f"cut {cut}: replay disagrees with fold: {result.reason}")  # noqa: TRY004 - inconsistent replay
            kept = cast("frozenset[UnitKey]", survivors)
            prior = frozenset(UnitKey(unit.key) for _, unit in earlier)
            position = (
                Position(cut, kept, None, False, None)
                if labels is None
                else labels.label(cut, kept, combo, transactional, prior)
            )
            dedupe_key = (_tree_digest(result.tree), result.backup_id)
            held = seen.get(dedupe_key)
            if held is not None:
                deduped += 1
                positions[held].append(position)
                continue
            seen[dedupe_key] = len(cells)
            probe_folded += len(accepted)
            cells.append(Cell(cut, kept, result, predecessors=prior))
            positions.append([position])

        for reason, count in missed.items():
            skips[reason] = skips.get(reason, 0) + count
        new, repeated = len(cells) - before_cells, deduped - before_deduped
        legal = sum(math.comb(len(transactional), size) for size in sizes)
        if pairs:
            assert labels is not None
            stage, since = labels.stage_at(cut)
            counts = tuple(
                PairCount(labels.reduced(pair.live), labels.reduced(pair.scratch),
                          labels.reduced(pair.scratch) if pair.predecessor else None,
                          3 if pair.predecessor else 2)
                for pair in pairs
            )
            independent = legal
            whole = independent >> len(pairs)
            legal = (independent >> (2 * len(pairs))) * math.prod(pair.choices for pair in counts)
            rename_cuts.append(RenameCut(stage, cut - since, counts, independent, independent - whole,
                                         legal - whole, legal, dict(missed), new, repeated))
        if new + repeated + missed.total() != legal:
            raise AssertionError(f"cut {cut}: incomplete survivor product")

    return tuple(
        dataclasses.replace(cell, positions=tuple(found)) for cell, found in zip(cells, positions, strict=True)
    ), SweepAccounting(
        cells=len(cells),
        deduped=deduped,
        skips=skips,
        probe_folded=probe_folded,
        positions_covered=sum(len(found) for found in positions),
        left_out=left_out,
        rename_model="independent" if renames is None else "ext4-jbd2",
        rename_cuts=tuple(rename_cuts),
    )


def named_tuples(stream: Stream) -> dict[str, Cell]:
    """`{"dual-name-forward", "anchor-only-forward"}` and, in a caught-rollback move
    stream, `{"dual-name-reverse", "anchor-only-reverse"}`.

    A move's transfer is a two-unit `remove`+`insert` `Mutation` sharing an object
    token that also carries a `link_anchor`-shaped insert elsewhere in the stream (a
    single-unit entry `insert` Mutation) -- rollback re-moves a landed move by emitting
    a *second*, structurally identical transfer of the same token, so a caught-rollback
    stream carries two matches, not one.

    Minor 8: `src/atoms/fs/probe.py`'s own hard-link capability probing performs the
    identical shape (a rename under `src`/`dst`, and its own `link_anchor`) on
    different tokens -- unenforced by token identity alone, since nothing stops two
    *different* object tokens from each independently matching the shape. Candidates
    whose remove/insert parent lies in the `probe/` subtree (`is_probe_noise`) are
    excluded before shape-matching, so only the scenario's own move can ever match.

    Direction: `TransactionState.ROLLING_BACK`'s `"rolling_back"` commit is the
    earliest point any effect's undo can begin (`classify_recovery` always transitions
    to `ROLLING_BACK` before any per-effect `UNDO_STARTED` step) -- a transfer at or
    after it is the reverse (UNDO-era) traffic; before it (or when the stream never
    rolls back at all) is forward.

    For each match, the cut immediately after its `Mutation` names two single-survivor
    cells -- `{insert}` (both names momentarily alive: dual-name) and `{remove}` (the
    anchor is the only surviving name: anchor-only) -- the specification "a remove of an
    entry that is durably present applies" is exactly how anchor-only arises. Contract: /the specification calls both **generated, never skipped**: either resolving to `Skip`
    raises `KeyError` naming the tuple, rather than silently omitting it.
    """
    probe_tokens, _ = probe_classification(stream)

    try:
        boundary = stream.commit_index("rolling_back")
    except KeyError:
        boundary = len(stream.events)

    # An anchor insert is a single-unit entry `insert` that leaves its token with a
    # SECOND live name -- `index_after`'s discriminator, applied here too. Shape alone
    # is not enough since the specification creation-mode ruling made a creation a
    # single-unit entry insert as well (it used to carry a paired `meta mode` unit, and
    # a two-unit event was excluded from this scan for free): without the second-name
    # test, every `create_exclusive`/`mkdir_child` token would register as an anchor,
    # and every work->live publication transfer would then match the tuple shape --
    # measured, `minimal-create` grew a spurious `anchor-only-forward`.
    anchor_tokens: set[int] = set()
    live: dict[tuple[int, str], int] = dict(stream.seed_entries)
    names: dict[int, set[tuple[int, str]]] = {}
    for entry_key, token in live.items():
        names.setdefault(token, set()).add(entry_key)
    for event in stream.events:
        if type(event) is not Mutation:
            continue
        for unit in event.units:
            if unit.key[0] != "entry":
                continue
            entry_key = (unit.key[1], unit.key[2])
            displaced = live.pop(entry_key, None)
            if displaced is not None:
                names[displaced].discard(entry_key)
            if unit.change in ("insert", "replace") and unit.object_token is not None:
                live[entry_key] = unit.object_token
                names.setdefault(unit.object_token, set()).add(entry_key)
        if len(event.units) != 1:
            continue
        unit = event.units[0]
        if unit.key[0] != "entry" or unit.change != "insert" or unit.object_token is None:
            continue
        if unit.key[1] in probe_tokens:
            continue
        if len(names.get(unit.object_token, ())) > 1:
            anchor_tokens.add(unit.object_token)

    result: dict[str, Cell] = {}
    for index, event in enumerate(stream.events):
        if type(event) is not Mutation or len(event.units) != 2:
            continue
        by_change = {unit.change: unit for unit in event.units}
        if set(by_change) != {"remove", "insert"}:
            continue
        remove_unit, insert_unit = by_change["remove"], by_change["insert"]
        if remove_unit.key[0] != "entry" or insert_unit.key[0] != "entry":
            continue
        if remove_unit.key[1] in probe_tokens or insert_unit.key[1] in probe_tokens:
            continue
        if remove_unit.object_token != insert_unit.object_token:
            continue
        if remove_unit.object_token not in anchor_tokens:
            continue

        direction = "forward" if index < boundary else "reverse"
        cut = index + 1
        base = durable_state(stream, cut)

        dual_survivors = frozenset({insert_unit.key})
        dual = apply_survivors(base, stream, cut, dual_survivors)
        if isinstance(dual, Skip):
            raise KeyError(f"dual-name-{direction}")
        result[f"dual-name-{direction}"] = Cell(
            cut, cast("frozenset[UnitKey]", dual_survivors), dual
        )

        anchor_survivors = frozenset({remove_unit.key})
        anchor = apply_survivors(base, stream, cut, anchor_survivors)
        if isinstance(anchor, Skip):
            raise KeyError(f"anchor-only-{direction}")
        result[f"anchor-only-{direction}"] = Cell(
            cut, cast("frozenset[UnitKey]", anchor_survivors), anchor
        )

    return result


def complete_named_cell(cell: Cell, stream: Stream) -> Cell:
    """Complete a bare `apply_survivors`-built cell into a physically runnable one.

    `named_tuples` builds its four cells through `apply_survivors` with a single chosen
    *entry* key, so every other pending key at that cut is dropped. Contract:  defines
    those tuples purely by which **names** are live -- dual-name keeps the transfer's
    insert, anchor-only keeps its remove -- and says nothing about the modes and byte
    images of unrelated objects, which the bare cell would silently drop along with
    everything else: unwritten file content, and every pending mode *change*.

    So the entry topology is left exactly as the tuple names it -- no other `entry` key
    is ever folded in, since that is precisely what distinguishes the two tuples -- and
    every non-`entry` pending key, plus the probe-noise keys `survivor_product` folds
    anyway, is offered to the same `_fold` pass the sweep uses. Two survivor
    vocabularies, one physical cell, one applicability engine.

    History worth keeping: before the specification creation-mode ruling (2026-08-15) a
    dropped *creation* mode unit reconstructed its object at mode `0`, and both
    `minimal-move` tuples then refused the lease on an inaccessible
    `metadata/work/<txid>` instead of performing the repair their directed tests exist
    to observe. The ruling removed that failure mode at the source; this completion is
    still required for the tears that remain.
    """
    probe_tokens, token_parents = probe_classification(stream)
    positioned = pending_with_positions(stream, cell.cut)
    optional = frozenset(
        key
        for key in pending_keys_at(stream, cell.cut)
        if key not in cell.survivors
        and (key[0] != "entry" or is_probe_noise(key, probe_tokens, token_parents))
    )
    base = durable_state(stream, cell.cut)
    mandatory = frozenset(cell.survivors)
    reason, accepted = _fold(cell.cut, base, positioned, mandatory, optional)
    if reason is not None:
        raise KeyError(f"a named cell at cut {cell.cut} is unrepresentable: {reason}")
    survivors = mandatory | accepted
    state = apply_chosen(base, stream, cell.cut, positioned, survivors)
    if isinstance(state, Skip):
        raise KeyError(f"a named cell at cut {cell.cut} skipped: {state.reason}")
    return Cell(cell.cut, cast("frozenset[UnitKey]", survivors), state)
