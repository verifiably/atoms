"""The persistence-cut model: a consumer's write act, swept at every durable cut."""

from __future__ import annotations

from atoms.persistence_cut.cells import Cell, PendingCapExceeded, SweepAccounting
from atoms.persistence_cut.effect_kinds import CERTIFIED_EFFECT_KINDS
from atoms.persistence_cut.kill import KillPoint, arm_kill, kill_points
from atoms.persistence_cut.pin import Unobserved, halt_cause
from atoms.persistence_cut.renames import require_ext4_jbd2
from atoms.persistence_cut.stages import Position, PositionIdentity, Stage
from atoms.persistence_cut.sweep import CutPolicy, SweepReport, enumerate_cells, sweep
from atoms.persistence_cut.workload import CutRoot, Recording, RecordingRefused, Workload, record
from atoms.persistence_cut.workspace import Workspace, WorkspaceRefused, allocate_workspace

__all__: list[str] = [
    "CERTIFIED_EFFECT_KINDS",
    "Cell",
    "CutPolicy",
    "CutRoot",
    "KillPoint",
    "PendingCapExceeded",
    "Position",
    "PositionIdentity",
    "Recording",
    "RecordingRefused",
    "Stage",
    "SweepAccounting",
    "SweepReport",
    "Unobserved",
    "Workload",
    "Workspace",
    "WorkspaceRefused",
    "allocate_workspace",
    "arm_kill",
    "enumerate_cells",
    "halt_cause",
    "kill_points",
    "record",
    "require_ext4_jbd2",
    "sweep",
]
