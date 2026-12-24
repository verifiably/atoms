"""Falsification arms: a recording-time suppression bound to one designated cell and check.

Each arm either makes the recorder *swallow* one named `Barrier` -- the real `fsync` still
happens, the covered units simply stay pending in the recorded view, which is what the
survivor product is taken over -- or has the sequencer withhold one `Commit`'s backup
advance, and each names the cut its designated check runs at. The arms themselves are data
their callers declare.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from atoms.persistence_cut.cells import (
    Cell,
    complete_named_cell,
    is_probe_noise,
    probe_classification,
)
from atoms.persistence_cut.judge import CellResult
from atoms.persistence_cut.state import Skip, apply_survivors, durable_state, pending_keys_at
from atoms.persistence_cut.stream import Stream


@dataclass(frozen=True)
class Designated:
    """What a designated check gets to look at: the sabotaged-or-healthy stream, the
    designated cell, its reconstructed roots, and -- for the arms whose failure is a
    recovery outcome -- the `CellResult` of recovering it."""

    stream: Stream
    cell: Cell
    project_root: Path
    metadata_root: Path
    result: CellResult | None


@dataclass(frozen=True)
class Sabotage:
    """One the specification falsification arm.

    An arm is a *recording-time suppression* plus a *designated cell* plus a *designated
    check*, and the three are one object so a sweep cannot run the check without the
    suppression, or point it at some other cut.

    - `barrier`/`swallows`: the `Barrier` predicate the recorder consults, and exactly
      how many barriers it owes. Suppression is in the model's recorded view: the real
      `fsync` still happened, the covered units simply stay pending, which is what lets
      the designated cut drop them. (Patching the engine's own `flush_*` would suppress
      the real fsync while the model went on recording a barrier -- the exact opposite
      of what the survivor product needs to see.)
    - `stale_commit`: arm 5's alternative, in the store sequencer rather than the
      barrier stream (`attach_store_sequencer`).
    - `cut_label`: the store commit the designated cut sits **at** -- `durable_state`
      folds that commit in, and no pending unit survives. On an unsabotaged recording
      nothing *is* pending at any of these cuts (measured: the transactional pending set
      is empty at every one), so the designated cell is the clean durable world and the
      check passes silently; the suppressed barrier is the only reason a unit is pending
      there, and dropping it is what materializes the designated failure.
    - `recovers`: whether the cell is recovered before the check. Arm 1's assertion is
      about the *reconstructed store*, before recovery has had a chance to reclaim or
      halt on anything; arms 2-5's failures are recovery outcomes.
    """

    name: str
    scenario: str
    marker: str
    cut_label: str
    check: Callable[[Designated], bool]
    barrier: Callable[[Stream, str, frozenset], bool] | None = None
    swallows: int = 0
    stale_commit: str | None = None
    recovers: bool = True


def install_sabotage(stream: Stream, arm: Sabotage) -> None:
    """Install `arm`'s barrier predicate on `stream`, bounded by its declared count.

    The budget lives here rather than inside each predicate: an arm names *which*
    barrier it suppresses and *how many* of that shape it owes, and both halves are then
    enforced in one place -- `audit_sabotage` reads the same number back out.
    """
    predicate = arm.barrier
    if predicate is None:
        return

    def suppress(recorded: Stream, kind: str, covered: frozenset) -> bool:
        return recorded.suppressed < arm.swallows and predicate(recorded, kind, covered)

    stream.suppress = suppress


def audit_sabotage(stream: Stream, arm: Sabotage) -> None:
    """Require the recording to have sabotaged exactly what the arm declares."""
    assert stream.suppressed == arm.swallows, (
        f"sabotage arm {arm.name!r} swallowed {stream.suppressed} barriers, "
        f"not the {arm.swallows} it declares"
    )
    assert stream.stale_commits == (0 if arm.stale_commit is None else 1), (
        f"sabotage arm {arm.name!r} dropped {stream.stale_commits} commit backups"
    )


def designated_cell(stream: Stream, arm: Sabotage) -> Cell:
    """`arm`'s designated cell: the cut **at** its store commit, with no pending unit
    surviving. Completed by the same `_fold` pass the sweep uses (`complete_named_cell`),
    so the non-`entry` and probe-noise keys are folded exactly as they are for every
    other cell -- the entry topology alone is what the arm designates.

    On an *unsabotaged* recording the cut is asserted to have no transactional unit
    pending at all. That is the claim the whole arm design rests on -- it is why one
    definition of the designated cell serves both halves, the healthy world and the torn
    one -- and it is a real property of the engine's barrier discipline (every mutation
    a commit depends on is flushed before that commit), so a change that left something
    pending at a store commit must fail here rather than quietly turn the healthy
    designated cell into a torn one.
    """
    cut = stream.commit_index(arm.cut_label) + 1
    if stream.suppressed == 0:
        probe_tokens, token_parents = probe_classification(stream)
        leftover = sorted(
            key
            for key in pending_keys_at(stream, cut)
            if not is_probe_noise(key, probe_tokens, token_parents)
        )
        assert not leftover, (
            f"{arm.name}: the unsabotaged {arm.cut_label!r} commit left {leftover} "
            "pending; the designated cell is no longer the clean durable world"
        )
    bare = apply_survivors(durable_state(stream, cut), stream, cut, frozenset())
    if isinstance(bare, Skip):
        raise KeyError(f"{arm.name}: the designated cell is unrepresentable: {bare.reason}")
    return complete_named_cell(Cell(cut, frozenset(), bare), stream)
