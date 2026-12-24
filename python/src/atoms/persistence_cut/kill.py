"""Kill points: one side of one stage of a recording, armed in a consumer's own child.

A recording says where its stages fall; a child, which has no recording, dies there. A
store commit is found by its label. A mark is found by what the recording supplies with
the point: a chain mark by counting its backend method from the store commit before it, and
the lease's release by the descriptor whose hold encloses the act's `prepared` commit. So
a point holds in a child whose traffic before the act's transaction is not the recorded
act's. Nothing of an earlier transaction the child recovers on its way in counts: matching
begins at the first `prepared` commit after arming, on any store, which no recovery makes.
That is the act's own only when the child arms after every other transaction it runs.
"""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, cast

from atoms.fs.backend import Backend
from atoms.persistence_cut.recorder import _LOCK_FILE, _LabelingTransaction
from atoms.persistence_cut.stages import (
    LEASE_ACQUIRED,
    LEASE_RELEASED,
    PREPARED,
    REGISTRATION_DURABLE,
    SETTLEMENT_DURABLE,
    Stage,
)
from atoms.persistence_cut.stream import Barrier, Commit, Stream
from atoms.persistence_cut.workload import Patcher, Recording
from atoms.store.connection import Store

_SIDES = ("before", "after")
_PLACED_MARKS = frozenset({REGISTRATION_DURABLE, SETTLEMENT_DURABLE, LEASE_RELEASED})


@dataclass(frozen=True)
class _CountedCall:
    """The `ordinal`-th call, from 1, of backend method `method` after commit `after`."""

    after: str
    method: str
    ordinal: int


@dataclass(frozen=True)
class _LockClose:
    """The close that ends the hold enclosing `prepared`, of the lock file at `leaf` in
    the metadata root of the store that makes that commit."""

    leaf: str


@dataclass(frozen=True)
class KillPoint:
    """One side of one stage: a store commit's label, or a mark that a call makes.

    A point of `kill_points` also carries, privately, where the recording found its mark.
    That takes no part in equality, and `arm_kill` refuses a mark's point without it.
    Pickling a point keeps it, which is how a point reaches a child; the point of a store
    commit needs none, so its stage and side are enough to build it there.
    """

    stage: str
    side: Literal["before", "after"]
    _placement: _CountedCall | _LockClose | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.side not in _SIDES:
            raise ValueError(f"a kill point's side is one of {_SIDES}, not {self.side!r}")


# --- the points of a recording ---------------------------------------------------------------


def _flushes_a_directory(stream: Stream, barrier: Barrier) -> bool:
    """Whether `barrier` was a directory's flush, read from any key it covered: an entry
    belongs to a directory, bytes to a file, and a mode or attribute to the object it names."""
    key = next(iter(barrier.covered), None)
    if key is None:
        raise ValueError(
            "a flush before a chain mark covered nothing, so the recording does not say "
            "whether it was a directory's, and the mark cannot be counted to"
        )
    return key[0] == "entry" or (key[0] == "meta" and stream.inodes[key[1]].kind == "directory")


def _placement(stream: Stream, stage: Stage) -> _CountedCall | _LockClose | None:
    if stage.name == LEASE_RELEASED:
        return _LockClose(_LOCK_FILE)
    if stage.name not in _PLACED_MARKS:
        return None
    events = stream.events[: stage.position]
    since, commit = next(
        (index, event) for index, event in reversed(list(enumerate(events))) if type(event) is Commit
    )
    flushes = [event for event in events[since + 1 :] if type(event) is Barrier]
    return _CountedCall(
        commit.label, "flush_directory", sum(_flushes_a_directory(stream, flush) for flush in flushes)
    )


def kill_points(recording: Recording) -> tuple[KillPoint, ...]:
    """Every point `recording` names, in the order the act passes them: before and after
    each store commit, and before and after each of `registration-durable`,
    `settlement-durable` and `lease-released`.

    There is none for `lease-acquired`: a kill before the lease is held is a kill before
    the act. Raises `ValueError` for a recording a sabotage arm swallowed a barrier of, and
    for one whose flushes before a chain mark cannot be told apart: a count from either
    could send a child to the wrong call.
    """
    stream = recording.stream
    if stream.suppressed:
        raise ValueError(f"{recording.workload.name}: a barrier was swallowed, so no mark can be counted to")
    return tuple(
        KillPoint(stage.name, side, _placement(stream, stage))
        for stage in recording.stages
        if stage.name != LEASE_ACQUIRED
        for side in ("before", "after")
    )


# --- a point armed in a child ------------------------------------------------------------------


class _ArmedBackend:
    """The backend of a child that is to die at `point`: it passes every call on, and
    kills the process on the point's side of the one call or commit the point names."""

    def __init__(self, inner: Backend, point: KillPoint) -> None:
        self._inner = inner
        self._point = point
        # Set at the act's `prepared` commit: before it no stage of the act can come.
        self._in_act = False
        self._last_commit: str | None = None
        # Calls of the placement's method since its commit. No label comes twice in an act.
        self._calls = 0
        # Each descriptor holding a lock now, with the file it is on. One file has one
        # holder at a time.
        self._holding: dict[int, tuple[int, int]] = {}
        self._enclosing: int | None = None

    def __getattr__(self, name: str):
        target = getattr(self._inner, name)
        placement = self._point._placement
        if type(placement) is not _CountedCall or name != placement.method:
            return target

        def counted(*args, **kwargs):
            reached = False
            if self._last_commit == placement.after:
                self._calls += 1
                reached = self._calls == placement.ordinal
            return self._reaching(reached, lambda: target(*args, **kwargs))

        return counted

    def _reaching(self, reached: bool, call: Callable[[], object]) -> object:
        """Make `call`, dying on the point's side of it when it is the one `reached`."""
        self._die_if(reached, "before")
        result = call()
        self._die_if(reached, "after")
        return result

    def _die_if(self, reached: bool, side: str) -> None:
        if reached and self._point.side == side:
            os.kill(os.getpid(), signal.SIGKILL)

    # --- the lock's hold ---------------------------------------------------------------
    def lock_exclusive(self, fd: int) -> None:
        self._inner.lock_exclusive(fd)
        self._holding[fd] = _identity(os.fstat(fd))

    def close_fd(self, fd: int) -> None:
        self._holding.pop(fd, None)
        self._reaching(fd == self._enclosing, lambda: self._inner.close_fd(fd))

    # --- the store's commits ---------------------------------------------------------------
    def committing(self, store: Store, label: str | None) -> None:
        """The transaction's body is done and its commit is next."""
        if label == PREPARED:
            self._in_act = True
            placement = self._point._placement
            if type(placement) is _LockClose:
                lock = _identity(os.stat(os.path.join(store._binding.metadata_root_path, placement.leaf)))
                self._enclosing = next((fd for fd, held in self._holding.items() if held == lock), None)
        self._die_if(self._in_act and label == self._point.stage, "before")

    def committed(self, label: str | None) -> None:
        if not self._in_act:
            return
        self._last_commit = label
        self._die_if(label == self._point.stage, "after")


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def arm_kill(point: KillPoint, *, backend: Backend, patcher: Patcher) -> Backend:
    """In a child, make the process die by `SIGKILL` on `point`'s side of its stage.

    Returns `backend` wrapped; the child hands that to its act in `backend`'s place, for
    every root it enters. `patcher` takes a wrapper of `Store.transaction`. Undoing it is
    the child's, and a child that is to die need not.

    **Arm immediately before the act**, after any transaction the child runs to set up. The
    first transaction prepared after this call, on any store, is taken for the act: one that
    seeds a root would be killed in the act's place, and a reader that is owed the old value
    would not show it.

    `before` a store commit is after the transaction's writes and before its COMMIT, and
    `after` one is once COMMIT has returned; a mark's sides are those of the one backend
    call that makes it. A child whose act never comes to the stage runs to its end, and
    must say so by its own exit status: only a death by `SIGKILL` is a kill.

    Raises `ValueError`, before anything is patched, for `lease-acquired`, which is no kill
    point, and for a mark's point that did not come from `kill_points`.
    """
    if point.stage == LEASE_ACQUIRED:
        raise ValueError(f"{LEASE_ACQUIRED} is no kill point: a kill there is a kill before the act")
    if point.stage in _PLACED_MARKS and point._placement is None:
        raise ValueError(
            f"the point {point} has no placement: a mark's point must come from kill_points, "
            "and cross to a child whole"
        )
    armed = _ArmedBackend(backend, point)
    original = Store.transaction

    @contextlib.contextmanager
    def transaction(self):
        with original(self) as txn:
            labeling = _LabelingTransaction(txn)
            yield labeling
            armed.committing(self, labeling.label())
        armed.committed(labeling.label())

    patcher.setattr(Store, "transaction", transaction)
    return cast(Backend, armed)
