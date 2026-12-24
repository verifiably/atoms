"""The positions a sweep could not observe: the facts of each halt, the cause those facts
show, and the one-to-one match of a pin against them.

A pin says which positions a sweep is known not to observe and why. It is a regression
pin and certifies nothing: the sweep it matches is still `inconclusive`. The facts are the
engine's own halt diagnostic and the effect it failed on, with every path and scratch name
given as an effect's id and slot, so that no transaction id or name taken from run data
enters them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from atoms.core.effects import Effect, Occurrence, occurrences
from atoms.core.fingerprint import FileState, PathState, kind_of
from atoms.core.recovery import (
    DiagnosticEntry,
    FileBuildRelation,
    HaltDiagnostic,
    HaltReason,
    IdentityRelation,
    JournalState,
    ObservedContended,
    ObservedInaccessible,
    ObservedUnrecognized,
    ScratchRole,
)
from atoms.core.scratch import SCRATCH_ROLES, scratch_leaf
from atoms.persistence_cut.stages import LIVE, PREPARED, PositionIdentity
from atoms.persistence_cut.stream import Mutation, Stream

STAGING_AT_CREATION_MODE = "staging-at-creation-mode"
EXCHANGE_HALF_DURABLE = "exchange-half-durable"
UNDO_HALF_DURABLE = "undo-half-durable"
UNRECOGNISED = "unrecognised"
# The causes a pin may name.
NAMED_CAUSES = (STAGING_AT_CREATION_MODE, EXCHANGE_HALF_DURABLE, UNDO_HALF_DURABLE)

_FILE = "file"
_ABSENT = "absent"


@dataclass(frozen=True)
class LeafState:
    """What is at one path: its kind, and for a regular file its length, content hash and
    mode. Anything that is not a file is its kind alone (`absent`, `directory`, `symlink`,
    `unrecognized`, `contended`, `inaccessible`)."""

    kind: str
    byte_len: int | None = None
    content_hash: str | None = None
    mode: int | None = None


@dataclass(frozen=True)
class EntryFacts:
    """One entry of a halt diagnostic: the leaf, by its effect's id and its slot as a
    position identity names them, its state, and for a file how its bytes stand to the
    ones the effect was building (`exact`, `strict_prefix`, `diverged`), or `None` where
    the engine states nothing of that."""

    effect_id: str
    slot: str
    state: LeafState
    build_relation: str | None


@dataclass(frozen=True)
class EntryRelation:
    """What the diagnostic says of two of its entries on one side (`expected` or
    `observed`): that they are the `same` object, or `different` ones. Each entry is named
    by its effect's id and its slot."""

    side: str
    left: tuple[str, str]
    right: tuple[str, str]
    relation: str


@dataclass(frozen=True)
class EffectImage:
    """What the failing effect was to find at one of its paths, and to leave there, as
    the act's record has it."""

    slot: str
    preimage: LeafState
    postimage: LeafState


@dataclass(frozen=True)
class HaltFacts:
    """What recovery observed where it halted, beside the effect it failed on.

    `effect_id` is the failing effect and `reason` the engine's reason, both the
    diagnostic's. `expected`, `observed` and `relations` are its entries and what it says
    of their identity. `staging_creation_mode` is the mode the recording holds for the
    creation of the effect's staging file, `None` for an effect that made none. `images`
    has one entry per path of the effect. A diagnostic that names no effect has neither.
    """

    effect_id: str | None
    reason: str
    expected: tuple[EntryFacts, ...]
    observed: tuple[EntryFacts, ...]
    relations: tuple[EntryRelation, ...]
    staging_creation_mode: int | None
    images: tuple[EffectImage, ...]


@dataclass(frozen=True)
class Unobserved:
    """A position the consumer's assertion was never asked about, because recovery of its
    state ended in a halt or an access refusal.

    `identity` names the position without run data and is `None` where there is no name to
    give: a bare stream, or a state a caller designated and no enumeration placed. `cut`
    is the raw cut, kept for diagnosis. `kind` is `halt` or `refusal`, and `reason` the
    engine's own text for it, which can hold run data. `facts` are the halt's, and `None`
    for a refusal, for a halt that carried no diagnostic (an assembly halt,
    raised before recovery classified anything), and where no act was named.
    """

    identity: PositionIdentity | None
    cut: int
    kind: str
    reason: str
    facts: HaltFacts | None


# --- the facts -----------------------------------------------------------------------------


def _leaf_state(
    state: PathState | ObservedUnrecognized | ObservedContended | ObservedInaccessible,
) -> LeafState:
    if isinstance(state, FileState):
        return LeafState(_FILE, byte_len=state.byte_len, content_hash=state.content_hash, mode=state.mode)
    if isinstance(state, ObservedUnrecognized):
        return LeafState("unrecognized")
    if isinstance(state, ObservedContended):
        return LeafState("contended")
    if isinstance(state, ObservedInaccessible):
        return LeafState("inaccessible")
    return LeafState(kind_of(state).value)


def _occurrence_slots(effect: Effect) -> tuple[tuple[Occurrence, str], ...]:
    """Each path the effect names, with the slot a position identity gives its leaf."""
    found = occurrences(effect)
    return tuple((occurrence, LIVE if len(found) == 1 else occurrence.role) for occurrence in found)


def staging_creation_mode(stream: Stream, txid: str, effect_id: str) -> int | None:
    """The mode the recording holds for the creation of the effect's staging file: the
    first object bound at the staging name the engine generates for it. `None` when the
    effect staged nothing."""
    leaf = scratch_leaf(txid, effect_id, ScratchRole.STAGING.value)
    for event in stream.events:
        if type(event) is not Mutation:
            continue
        for unit in event.units:
            if unit.key[0] == "entry" and unit.key[2] == leaf and unit.object_token is not None:
                return stream.creation_modes[unit.object_token]
    return None


def halt_facts(
    diagnostic: HaltDiagnostic, effects: Sequence[Effect], creation_mode: int | None
) -> HaltFacts:
    """The facts of one halt. `effects` are the act's, as its record has them, and
    `creation_mode` the failing effect's `staging_creation_mode`."""
    failing = next((effect for effect in effects if effect.effect_id == diagnostic.effect_id), None)
    leaves: dict[str, tuple[str, str]] = {}
    # A path that several effects name is the failing effect's here.
    for effect in (*effects, *(() if failing is None else (failing,))):
        for occurrence, slot in _occurrence_slots(effect):
            leaves[f"persistent:{occurrence.path}"] = (effect.effect_id, slot)
        for role in SCRATCH_ROLES:
            leaves[f"scratch:{effect.effect_id}:{role}"] = (effect.effect_id, role)

    def entry(found: DiagnosticEntry) -> EntryFacts:
        state = _leaf_state(found.state)
        relation = found.file_build_relation if state.kind == _FILE else None
        return EntryFacts(*leaves[found.slot], state, None if relation is None else relation.value)

    relations = []
    for stated in diagnostic.identity_relations:
        side, left = stated.left_slot.split(":", 1)
        _side, right = stated.right_slot.split(":", 1)
        relations.append(EntryRelation(side, leaves[left], leaves[right], stated.relation.value))
    return HaltFacts(
        effect_id=diagnostic.effect_id,
        reason=diagnostic.reason.value,
        expected=tuple(entry(found) for found in diagnostic.expected),
        observed=tuple(entry(found) for found in diagnostic.observed),
        relations=tuple(relations),
        staging_creation_mode=creation_mode,
        images=()
        if failing is None
        else tuple(
            EffectImage(slot, _leaf_state(occurrence.pre), _leaf_state(occurrence.post))
            for occurrence, slot in _occurrence_slots(failing)
        ),
    )


# --- the cause -----------------------------------------------------------------------------


def _names_stage_of(effect_id: str, stage: str) -> bool:
    """Whether `stage` is a journal commit of the effect."""
    return stage in {f"{effect_id}-{state.value}" for state in JournalState}


def halt_cause(unobserved: Unobserved) -> str:
    """Why recovery halted at a position, from what it observed there compared with the
    act's recorded effect.

    Every named cause needs the engine's reason to be that the effect's tuple is
    unattributable, and an effect that publishes one file at one path:

    - `staging-at-creation-mode`: the failing effect is the stage's own; its staging file
      holds the postimage's bytes, whole, at the mode the file was created with, which is
      not the postimage's; the live entry is as the preimage has it.
    - `exchange-half-durable`: the effect replaces a file; the live entry is the
      postimage, and the staging entry, which should hold the displaced one, is absent.
    - `undo-half-durable`: the effect creates a file; the live and the staging entries
      both hold the postimage, and the diagnostic relates them as one file.

    Anything else is `unrecognised`, a halt with no facts and a refusal included. How far
    the transaction had come is never read: it is the same for a staging file with the
    right bytes at the wrong mode and for one with the wrong bytes.
    """
    facts = unobserved.facts
    if facts is None or facts.effect_id is None or len(facts.images) != 1:
        return UNRECOGNISED
    [image] = facts.images
    if facts.reason != HaltReason.EFFECT_TUPLE_UNATTRIBUTABLE.value or image.postimage.kind != _FILE:
        return UNRECOGNISED
    observed = {(entry.effect_id, entry.slot): entry for entry in facts.observed}
    live_leaf = (facts.effect_id, image.slot)
    staging_leaf = (facts.effect_id, ScratchRole.STAGING.value)
    if live_leaf not in observed or staging_leaf not in observed:
        return UNRECOGNISED
    live, staging = observed[live_leaf].state, observed[staging_leaf].state

    if live == image.preimage:
        created = dataclasses.replace(image.postimage, mode=facts.staging_creation_mode)
        if (
            staging == created
            and created != image.postimage
            and observed[staging_leaf].build_relation == FileBuildRelation.EXACT.value
            and unobserved.identity is not None
            and _names_stage_of(facts.effect_id, unobserved.identity.stage)
        ):
            return STAGING_AT_CREATION_MODE
    elif live == image.postimage:
        if image.preimage.kind == _FILE and staging.kind == _ABSENT:
            return EXCHANGE_HALF_DURABLE
        one_file = any(
            relation.side == "observed"
            and {relation.left, relation.right} == {live_leaf, staging_leaf}
            and relation.relation == IdentityRelation.SAME.value
            for relation in facts.relations
        )
        if image.preimage.kind == _ABSENT and staging == image.postimage and one_file:
            return UNDO_HALF_DURABLE
    return UNRECOGNISED


# --- the pin -------------------------------------------------------------------------------


def pin_mismatches(
    unobserved: Sequence[Unobserved],
    pin: Sequence[tuple[PositionIdentity, str]],
    *,
    before_record: Collection[str],
) -> tuple[str, ...]:
    """Every way `unobserved` and `pin` fail to match one to one, by identity and cause.

    `before_record` names the stages that precede the act's `prepared` commit. Two
    recordings of one act need not list equal positions there, so a pin that names one is
    refused with `ValueError`, as is a pin that holds one identity twice or names anything
    but a named cause; and an unobserved position there is a mismatch whatever the pin
    holds.
    """
    owed: dict[PositionIdentity, str] = {}
    for identity, cause in pin:
        if cause not in NAMED_CAUSES:
            raise ValueError(f"a pin names one of the causes {NAMED_CAUSES}, not {cause!r}: {identity}")
        if identity.stage in before_record:
            raise ValueError(f"a pinned position precedes {PREPARED}, where none can be pinned: {identity}")
        if identity in owed:
            raise ValueError(f"a pin holds one position twice: {identity}")
        owed[identity] = cause

    mismatches: list[str] = []
    for entry in unobserved:
        cause = halt_cause(entry)
        found = f"{entry.identity} ({entry.kind}, {cause}, cut {entry.cut})"
        if entry.identity is None:
            mismatches.append(f"unobserved with no identity to pin it by: {found}")
        elif entry.identity.stage in before_record:
            mismatches.append(f"unobserved where it precedes {PREPARED} and cannot be pinned: {found}")
        elif entry.identity not in owed:
            mismatches.append(f"unobserved and not pinned: {found}")
        elif (pinned := owed.pop(entry.identity)) != cause:
            mismatches.append(f"pinned as {pinned}, unobserved for another cause: {found}")
    mismatches.extend(f"pinned as {cause} and not unobserved: {identity}" for identity, cause in owed.items())
    return tuple(mismatches)
