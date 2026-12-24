"""What a consumer sweep may claim of the physical tier: the effect kinds it exercised."""

from __future__ import annotations

from atoms.core.effects import (
    CreateDirectory,
    CreateFileNoClobber,
    DeletePath,
    MoveNoClobber,
    ReplaceFile,
)

# The effect kinds the certified power-cut scenarios exercise, named as
# `Recording.effect_kinds` names them. A consumer asserts that its recording's kinds are
# among these; that is the whole of the physical claim a model sweep makes.
CERTIFIED_EFFECT_KINDS: frozenset[str] = frozenset(
    kind.__name__
    for kind in (CreateDirectory, CreateFileNoClobber, DeletePath, MoveNoClobber, ReplaceFile)
)
