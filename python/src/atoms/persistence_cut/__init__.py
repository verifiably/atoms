"""The persistence-cut model: a consumer's write act, swept at every durable cut."""

from __future__ import annotations

from atoms.persistence_cut.cells import Cell, PendingCapExceeded, SweepAccounting
from atoms.persistence_cut.stages import Position, PositionIdentity, Stage
from atoms.persistence_cut.sweep import CutPolicy, SweepReport, enumerate_cells, sweep
from atoms.persistence_cut.workload import CutRoot, Recording, RecordingRefused, Workload, record
from atoms.persistence_cut.workspace import Workspace, WorkspaceRefused, allocate_workspace

__all__: list[str] = [
    "Cell",
    "CutPolicy",
    "CutRoot",
    "PendingCapExceeded",
    "Position",
    "PositionIdentity",
    "Recording",
    "RecordingRefused",
    "Stage",
    "SweepAccounting",
    "SweepReport",
    "Workload",
    "Workspace",
    "WorkspaceRefused",
    "allocate_workspace",
    "enumerate_cells",
    "record",
    "sweep",
]
