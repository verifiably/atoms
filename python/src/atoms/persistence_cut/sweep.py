"""The cut policy, and the enumeration of a recording's positions under it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from atoms.persistence_cut.cells import Cell, SweepAccounting, survivor_product
from atoms.persistence_cut.stages import PositionLabels
from atoms.persistence_cut.stream import Stream
from atoms.persistence_cut.workload import Recording

_PRE_RECORD = ("full", "boundary")


@dataclass(frozen=True)
class CutPolicy:
    """Which survivor subsets are swept at each cut.

    `pending_cap` bounds the pending keys of a cut whose full powerset is swept; a wider
    cut raises `PendingCapExceeded`, never a sample. `pre_record` chooses what runs at
    the cuts before the act's `prepared` commit, where the act has no durable record and
    recovery has nothing of it to decide: `full` is the full powerset there too, and
    `boundary` is the subsets with no survivor, every survivor, each key alone and each
    key absent, whatever the width, with the number left out counted. From `prepared` on
    the full powerset runs under the cap in both.
    """

    pending_cap: int = 12
    pre_record: Literal["full", "boundary"] = "full"

    def __post_init__(self) -> None:
        if self.pre_record not in _PRE_RECORD:
            raise ValueError(f"pre_record is one of {_PRE_RECORD}, not {self.pre_record!r}")


# The policy of a sweep that names none: the full powerset at every cut, under the cap.
DEFAULT_POLICY = CutPolicy()


def enumerate_cells(
    source: Recording | Stream, *, policy: CutPolicy = DEFAULT_POLICY
) -> tuple[tuple[Cell, ...], SweepAccounting]:
    """Every reconstructible cell of a recording, with every position that reaches it.

    A recording is enumerated from its first cut, the seed world, and each position
    carries the last durable stage, whether the act is decided, and its identity. A bare
    stream, which has no stages, is enumerated from cut 0 with unlabelled positions; it
    has no `prepared` commit to bound a boundary policy, so one is refused with
    `ValueError`. Raises `PendingCapExceeded` when a cut whose full powerset the policy
    asks for holds more pending keys than `policy.pending_cap`.
    """
    boundary = policy.pre_record == "boundary"
    if isinstance(source, Stream):
        return survivor_product(source, pending_cap=policy.pending_cap, boundary=boundary)
    labels = PositionLabels(
        source.stream,
        source.txid,
        source.effects,
        source.stages,
        source.decision_position,
        source.first_cut,
    )
    return survivor_product(source.stream, pending_cap=policy.pending_cap, labels=labels, boundary=boundary)
