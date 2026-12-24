"""A stand-in consumer's own child: it publishes once, dying at an armed kill point.

A placement observer watches the act in two layers around the armed wrapper and writes one
line per event to an inherited pipe. It is told nothing of the point armed. Beneath the
armed wrapper it reports each store transaction twice, `entered` once the underlying
transaction is open and `committed` only after the underlying commit returns, and
`returned` after each flush of the root's chain directory and each close of the root's
lock returns. Above the armed wrapper it reports `arrived` when each of those calls
reaches it, which a layer beneath a kill placed before the call never sees.

It reports every such flush and close, not only the ones a mark names, so a kill at
another hold's close is seen too.

Exit status: 0 for an act that ran to its end with nothing armed, `NOT_REACHED` for one
that ran to its end with a point armed. A kill leaves no exit status at all.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import pickle
import sys
from pathlib import Path

import pytest

from atoms.coordinator.commands import read_chain
from atoms.core.scratch import CHAIN_LEAF
from atoms.fs.backend import Backend
from atoms.fs.lock import acquire_project_lock
from atoms.fs.platform import select_backend
from atoms.persistence_cut import CutRoot, arm_kill
from atoms.store.connection import Store
from tests.persistence_cut import publisher

NOT_REACHED = 3


class Observer:
    """What the child reports, from `start` on."""

    def __init__(self, root: CutRoot, descriptor: int) -> None:
        self._watched = {
            "flush_directory": (root.project_root / CHAIN_LEAF, "chain-flush"),
            "close_fd": (root.metadata_root / "lock", "lock-close"),
        }
        self._descriptor = descriptor
        self._started = False

    def start(self) -> None:
        self._started = True

    def report(self, event: str) -> None:
        if self._started:
            os.write(self._descriptor, f"{event}\n".encode())

    def names(self, method: str, fd: int) -> str | None:
        """What `method` on `fd` does, when it is a call to report."""
        if method not in self._watched:
            return None
        path, what = self._watched[method]
        return what if os.path.samestat(os.fstat(fd), os.stat(path)) else None

    def watch_the_store(self, patcher: pytest.MonkeyPatch) -> None:
        original = Store.transaction

        @contextlib.contextmanager
        def observed(store):
            with original(store) as transaction:
                self.report("entered")
                yield transaction
            self.report("committed")

        patcher.setattr(Store, "transaction", observed)


class Layer:
    """One of the observer's two layers: it reports `event` before or after each watched
    call it passes on."""

    def __init__(self, inner: Backend, observer: Observer, event: str) -> None:
        self._inner = inner
        self._observer = observer
        self._event = event

    def __getattr__(self, name: str):
        target = getattr(self._inner, name)
        if name not in ("flush_directory", "close_fd"):
            return target

        def call(fd: int) -> None:
            what = self._observer.names(name, fd)
            if what is not None and self._event == "arrived":
                self._observer.report(f"arrived {what}")
            target(fd)
            if what is not None and self._event == "returned":
                self._observer.report(f"returned {what}")

        return call


def main(config: dict) -> int:
    root, bystander = (
        CutRoot(Path(member[0]), Path(member[1])) for member in (config["root"], config["bystander"])
    )
    observer = Observer(root, config["report"])
    patcher = pytest.MonkeyPatch()  # never undone: the process exits
    observer.watch_the_store(patcher)
    backend: Backend = Layer(select_backend(), observer, "returned")  # type: ignore[assignment]
    if config["point"] is not None:
        # The parent's own pickle, on this process's command line.
        point = pickle.loads(base64.b64decode(config["point"]))
        backend = arm_kill(point, backend=backend, patcher=patcher)
    backend = Layer(backend, observer, "arrived")  # type: ignore[assignment]

    with publisher._on_the_test_volume(root):
        for _ in range(config["extra_leases"]):
            for member in (root, bystander):
                read_chain(backend, str(member.project_root), str(member.metadata_root), publisher.STORAGE)

    # The lock of a directory that is neither root, held through the whole act.
    other = config["other_lock"]
    with contextlib.nullcontext() if other is None else acquire_project_lock(backend, other):
        observer.start()
        publisher.publish(
            backend,
            root,
            bystander,
            {name: content.encode() for name, content in config["files"].items()},
            config["pointer"],
            variant=config["variant"],
        )
    return 0 if config["point"] is None else NOT_REACHED


if __name__ == "__main__":
    raise SystemExit(main(json.loads(sys.argv[1])))
