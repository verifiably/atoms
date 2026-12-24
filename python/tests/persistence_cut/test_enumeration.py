"""Enumerating a recording: its domain, every position of every state, the cut policy and
the identity of a position."""

from __future__ import annotations

import hashlib
import itertools
import re
from collections.abc import Mapping

import pytest

from atoms.core.scratch import scratch_leaf
from atoms.fs.platform import select_backend
from atoms.persistence_cut import (
    Cell,
    CutPolicy,
    PendingCapExceeded,
    Position,
    PositionIdentity,
    Recording,
    Stage,
    Workload,
    allocate_workspace,
    enumerate_cells,
    record,
)
from atoms.persistence_cut.cells import is_probe_noise, probe_classification
from atoms.persistence_cut.judge import world_digest
from atoms.persistence_cut.rebuild import create_roots, discard_roots, reconstruct
from atoms.persistence_cut.sabotage import Sabotage
from atoms.persistence_cut.stages import PositionLabels, derive_stages
from atoms.persistence_cut.state import pending_keys_at
from atoms.persistence_cut.stream import Commit, Mutation, Seed, Stream, Unit
from tests.persistence_cut import publisher

FILES = {"a.txt": b"alpha", "b.txt": b"beta", "c.txt": b"gamma"}
BOUNDARY = CutPolicy(pre_record="boundary")


def _recorded(
    volume,
    variant: publisher.Variant,
    *,
    files: Mapping[str, bytes] = FILES,
    pointer: str = "next",
    sabotage: Sabotage | None = None,
    before=None,
) -> Recording:
    """One recording of the stand-in in a fresh workspace. `before(root, bystander)` runs
    after the seed is built and before anything is recorded."""
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant=variant)
    if before is not None:
        before(root, bystander)
    workload = Workload(
        name=f"stand-in-{variant}",
        workspace=workspace,
        root=root,
        bystanders=(bystander,),
        act=lambda backend: publisher.publish(backend, root, bystander, files, pointer, variant=variant),
    )
    # A patcher made for this one call: `record` undoes all of it before returning.
    return record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch(), sabotage=sabotage)


def _stage(recording: Recording, name: str) -> Stage:
    return next(stage for stage in recording.stages if stage.name == name)


def _positions(cells: tuple[Cell, ...]) -> list[Position]:
    """Every position of every cell, by cut: a stable order, the same for two recordings
    that enumerate alike."""
    return sorted((position for cell in cells for position in cell.positions), key=lambda position: position.cut)


def _transactional(recording: Recording) -> dict[int, frozenset]:
    """By cut, the pending keys that are not capability-probe traffic."""
    probe_tokens, token_parents = probe_classification(recording.stream)
    return {
        cut: frozenset(
            key
            for key in pending_keys_at(recording.stream, cut)
            if not is_probe_noise(key, probe_tokens, token_parents)
        )
        for cut in range(recording.first_cut, len(recording.stream.events) + 1)
    }


def _boundary_family(keys: frozenset) -> set[frozenset]:
    return {frozenset(), keys} | {frozenset({key}) for key in keys} | {keys - {key} for key in keys}


# --- domain --------------------------------------------------------------------------------


def test_the_first_cell_of_a_recording_is_the_seed_world(ext4_volume):
    recording = _recorded(ext4_volume, "clean")

    cells, _accounting = enumerate_cells(recording)

    first = cells[0]
    assert first.cut == recording.first_cut == 1
    assert first.survivors == frozenset()
    assert min(position.cut for cell in cells for position in cell.positions) == recording.first_cut
    opening = first.positions[0]
    assert (opening.cut, opening.survivors, opening.stage, opening.decided) == (1, frozenset(), "seed", False)
    assert opening.identity == PositionIdentity(stage="seed", offset=0, survivors=(), pending=())
    # Rebuilt on a real filesystem, the cell is the world the act started from.
    project, metadata = ext4_volume / "seed-cell-project", ext4_volume / "seed-cell-metadata"
    create_roots(project, metadata)
    try:
        reconstruct(first.state, project, metadata)
        assert world_digest(project, metadata) == recording.seed_digest
    finally:
        discard_roots(project, metadata)


def test_a_bare_synthetic_stream_still_starts_at_cut_0(persistence_recording):
    stream = persistence_recording("minimal-create")

    cells, accounting = enumerate_cells(stream)

    assert cells[0].cut == 0
    assert cells[0].state.tree == {}
    # A bare stream has no stages and no effect ids: its positions carry no label.
    positions = _positions(cells)
    assert {(position.stage, position.decided, position.identity) for position in positions} == {
        (None, False, None)
    }
    assert accounting.left_out == {}
    assert accounting.positions_covered == len(positions) == accounting.cells + accounting.deduped


def test_a_bare_stream_takes_no_boundary_policy(persistence_recording):
    stream = persistence_recording("minimal-create")

    with pytest.raises(ValueError, match="recording"):
        enumerate_cells(stream, policy=BOUNDARY)


def test_a_policy_names_a_known_pre_record_family():
    assert CutPolicy() == CutPolicy(pending_cap=12, pre_record="full")
    with pytest.raises(ValueError, match="pre_record"):
        CutPolicy(pre_record="extremes")  # type: ignore[arg-type]


# --- every position of every state -----------------------------------------------------------


def _withheld_decision() -> Sabotage:
    return Sabotage(
        name="withheld-decision",
        scenario="stand-in",
        marker="stale-commit",
        cut_label="committed",
        check=lambda designated: False,
        stale_commit="committed",
    )


def test_every_position_of_a_shared_state_is_kept(ext4_volume):
    recording = _recorded(ext4_volume, "clean", sabotage=_withheld_decision())
    decision = recording.decision_position
    assert decision is not None

    cells, _accounting = enumerate_cells(recording)

    # The decision's own backup is withheld, so the first cut after it rebuilds to the
    # world of the last cut before it: one state, reached from both sides of the decision.
    shared = [cell for cell in cells if any(position.cut == decision for position in cell.positions)]
    assert len(shared) == 1
    (cell,) = shared
    assert cell.cut == decision - 1, "the state is first produced before the decision"
    labelled = [(position.cut, position.stage, position.decided) for position in cell.positions]
    assert labelled[:2] == [(decision - 1, "applied", False), (decision, "committed", True)]
    # The settlement's unflushed cuts, with nothing of it surviving, are that world again.
    assert all(stage == "committed" and decided for _cut, stage, decided in labelled[1:])
    assert [cut for cut, _stage, _decided in labelled] == sorted({cut for cut, _stage, _decided in labelled})
    assert len({position.identity for position in cell.positions}) == len(cell.positions)
    # The cell's own cut and survivors are those of its first position.
    assert all(
        (cell.cut, cell.survivors) == (cell.positions[0].cut, cell.positions[0].survivors) for cell in cells
    )


def test_an_honest_recording_shares_no_state_across_the_decision(ext4_volume):
    recording = _recorded(ext4_volume, "clean")

    cells, _accounting = enumerate_cells(recording)

    assert all(len({position.decided for position in cell.positions}) == 1 for cell in cells)
    decided = [position for cell in cells for position in cell.positions if position.decided]
    assert decided and min(position.cut for position in decided) == recording.decision_position
    assert any(len(cell.positions) > 1 for cell in cells), "no state is reached from two positions"


def test_positions_covered_is_the_sum_over_the_cells(ext4_volume):
    recording = _recorded(ext4_volume, "clean")

    cells, accounting = enumerate_cells(recording)

    assert accounting.cells == len(cells)
    assert accounting.positions_covered == sum(len(cell.positions) for cell in cells)
    assert accounting.positions_covered == accounting.cells + accounting.deduped
    assert all(cell.positions for cell in cells)
    assert accounting.left_out == {}, "the default policy leaves nothing out"


@pytest.mark.parametrize("variant", ["clean", "known-halts"])
def test_each_position_names_the_last_durable_stage(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    cells, _accounting = enumerate_cells(recording)

    for position in _positions(cells):
        durable = [stage for stage in recording.stages if stage.position <= position.cut]
        assert position.stage == (durable[-1].name if durable else "seed")
        assert position.identity is not None
        assert position.identity.stage == position.stage
        assert position.identity.offset == position.cut - (durable[-1].position if durable else 1)
    # Every stage that adds a cut of its own is the last durable one somewhere; a stage
    # sharing its position with a later one is covered by that one's positions.
    labelled = {position.stage for position in _positions(cells)}
    last_at = {stage.position: stage.name for stage in recording.stages}
    assert labelled == {"seed", *last_at.values()}


# --- the cut policy ----------------------------------------------------------------------------


def test_the_boundary_family_runs_before_prepared_and_the_rest_is_counted(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    prepared = _stage(recording, "prepared").position
    pending = _transactional(recording)
    assert max(len(pending[cut]) for cut in range(recording.first_cut, prepared)) > 3, (
        "no cut before prepared is wide enough for the family to leave anything out"
    )

    full, full_accounting = enumerate_cells(recording)
    cells, accounting = enumerate_cells(recording, policy=BOUNDARY)

    def before(enumerated) -> set[tuple[int, frozenset]]:
        return {(position.cut, position.survivors) for position in _positions(enumerated) if position.cut < prepared}

    # Exactly none, all, each alone and each absent: every member of the family the full
    # sweep could represent, and nothing else.
    family = {
        (cut, survivors)
        for cut, survivors in before(full)
        if survivors & pending[cut] in _boundary_family(pending[cut])
    }
    assert before(cells) == family
    assert before(cells) < before(full)

    # What the rule left out is counted, per window, and is the whole remainder.
    remainder = sum(
        2 ** len(pending[cut]) - len(_boundary_family(pending[cut]))
        for cut in range(recording.first_cut, prepared)
    )
    assert remainder > 0
    assert accounting.left_out == {"lease-acquired": remainder}
    assert full_accounting.left_out == {}
    assert accounting.positions_covered == sum(len(cell.positions) for cell in cells)
    assert accounting.positions_covered < full_accounting.positions_covered


def _unflushed_staging_file() -> Sabotage:
    """Swallow the flush of the first published file's staging file, so its bytes and its
    mode change stay pending beside the entries that move it into place: a cut from
    `prepared` on that is wider than three keys, where the boundary family and the full
    powerset differ."""
    return Sabotage(
        name="unflushed-staging-file",
        scenario="stand-in",
        marker="unflushed-staging-file",
        cut_label="file-0-done",
        check=lambda designated: False,
        barrier=lambda stream, kind, covered: kind == "file" and any(key[0] == "meta" for key in covered),
        swallows=1,
    )


def test_from_prepared_on_the_full_powerset_runs(ext4_volume):
    recording = _recorded(ext4_volume, "clean", sabotage=_unflushed_staging_file())
    prepared = _stage(recording, "prepared").position
    pending = _transactional(recording)
    wide = [cut for cut in range(prepared, len(recording.stream.events) + 1) if len(pending[cut]) > 3]
    assert wide, "no cut from prepared on is wide enough to tell the two families apart"

    full, _full_accounting = enumerate_cells(recording)
    cells, accounting = enumerate_cells(recording, policy=BOUNDARY)

    def after(enumerated) -> list[tuple]:
        return [
            (position.cut, position.survivors, position.identity)
            for position in _positions(enumerated)
            if position.cut >= prepared
        ]

    assert after(cells) == after(full)
    # A subset that is neither an extreme, a single key nor a single absence is swept there.
    middle = [
        position
        for position in _positions(cells)
        if position.cut in wide
        and position.survivors & pending[position.cut] not in _boundary_family(pending[position.cut])
    ]
    assert middle
    # Nothing is counted as left out from `prepared` on.
    assert set(accounting.left_out) == {"lease-acquired"}


def _thirteen_files() -> dict[str, bytes]:
    return {f"file-{index:02d}.txt": f"content {index}".encode() for index in range(13)}


def test_the_default_policy_refuses_a_recording_past_the_cap(ext4_volume):
    recording = _recorded(ext4_volume, "clean", files=_thirteen_files())
    prepared = _stage(recording, "prepared").position
    pending = _transactional(recording)
    assert max(len(pending[cut]) for cut in range(recording.first_cut, prepared)) > 12, (
        "thirteen staged files do not exceed the default cap"
    )

    with pytest.raises(PendingCapExceeded):
        enumerate_cells(recording)

    # The declared reduction is what lets it enumerate, and it says what it left out.
    cells, accounting = enumerate_cells(recording, policy=BOUNDARY)
    assert cells and accounting.positions_covered == sum(len(cell.positions) for cell in cells)
    assert sum(accounting.left_out.values()) > 2**13


def test_a_cut_past_the_cap_from_prepared_on_is_refused_under_either_policy(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    prepared = _stage(recording, "prepared").position
    pending = _transactional(recording)
    widest = max(len(pending[cut]) for cut in range(prepared, len(recording.stream.events) + 1))

    for pre_record in ("full", "boundary"):
        with pytest.raises(PendingCapExceeded):
            enumerate_cells(recording, policy=CutPolicy(pending_cap=widest - 1, pre_record=pre_record))
    cells, _accounting = enumerate_cells(recording, policy=CutPolicy(pending_cap=widest, pre_record="boundary"))
    assert cells


# --- the identity of a position ------------------------------------------------------------------


def _pending_in(recording: Recording, cells: tuple[Cell, ...], stage: str) -> set[tuple]:
    """Every reduced key pending at some position of `stage`'s window."""
    return {
        key
        for position in _positions(cells)
        if position.stage == stage and position.identity is not None
        for key in position.identity.pending
    }


def test_a_key_is_reduced_to_its_kind_and_the_role_of_its_leaf(ext4_volume):
    recording = _recorded(ext4_volume, "known-halts")

    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)

    # A leaf of one of the act's effects: the effect's id and its slot.
    assert _pending_in(recording, cells, "file-1-started") == {
        ("entry", "file-1", "staging"),
        ("data", "file-1", "staging"),
        ("meta", "file-1", "staging", "mode"),
        ("entry", "file-1", "live"),
    }
    assert _pending_in(recording, cells, "pointer-started") == {
        ("entry", "pointer", "staging"),
        ("data", "pointer", "staging"),
        ("meta", "pointer", "staging", "mode"),
        ("entry", "pointer", "live"),
    }
    # The displaced pointer is removed from its staging name after settlement.
    assert _pending_in(recording, cells, "settlement-binding") == {("entry", "pointer", "staging")}
    # The scratch leaf of a created directory is in the engine's `work` role: a third slot.
    assert _pending_in(recording, cells, "dir-0-started") == {
        ("entry", "dir-0", "work"),
        ("meta", "dir-0", "work", "mode"),
        ("entry", "dir-0", "live"),
    }
    # A leaf the engine owns: its class and its ordinal within that class in stream order.
    assert _pending_in(recording, cells, "prepared") == {
        ("entry", "chain-staging", 0),
        ("data", "chain-staging", 0),
        ("entry", "chain-entry", 0),
    }
    assert _pending_in(recording, cells, "committed") == {
        ("entry", "chain-staging", 0),
        ("data", "chain-staging", 1),
        ("entry", "chain-entry", 1),
    }
    # Five blobs are staged (three files, the new pointer and the replaced pointer's
    # preimage, which the store already holds); four are new and are moved in.
    staged = _pending_in(recording, cells, "lease-acquired")
    assert staged == {
        ("entry", "staging-directory", 0),
        ("entry", "work-directory", 0),
        *(("entry", "blob-staging", ordinal) for ordinal in range(5)),
        *(("data", "blob-staging", ordinal) for ordinal in range(5)),
        *(("entry", "blob", ordinal) for ordinal in range(4)),
    }
    # Keys that only capability probes touch are left out: both lease entries outside the
    # transaction are probe traffic alone.
    assert _pending_in(recording, cells, "seed") == set()
    assert _pending_in(recording, cells, "lease-released") == set()


def test_an_identity_holds_no_run_data(ext4_volume):
    recording = _recorded(ext4_volume, "known-halts")
    created = [
        child.name for child in recording.workload.root.project_root.iterdir() if child.name.startswith("run-")
    ]
    assert len(created) == 1, "the directory the act creates under a name new on every run"

    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)

    digest = re.compile(r"[0-9a-f]{32,}")
    for position in _positions(cells):
        text = repr(position.identity)
        assert recording.txid not in text
        assert created[0] not in text
        assert digest.search(text) is None, text
    # The raw keys do hold them: the reduction is what removes them.
    raw = repr(sorted(repr(key) for position in _positions(cells) for key in position.survivors))
    assert recording.txid in raw and created[0] in raw


@pytest.mark.parametrize("variant", ["clean", "known-halts"])
def test_every_identity_of_a_recording_is_distinct(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    cells, accounting = enumerate_cells(recording)

    identities = [position.identity for position in _positions(cells)]
    assert len(identities) == accounting.positions_covered
    assert len(set(identities)) == len(identities)
    for identity in identities:
        assert identity is not None
        # No two keys of a cut reduce to one role, and a survivor is one of the pending.
        assert len(set(identity.pending)) == len(identity.pending)
        assert set(identity.survivors) <= set(identity.pending)


def test_two_cuts_of_one_stage_with_equal_survivors_differ(ext4_volume):
    recording = _recorded(ext4_volume, "known-halts")

    cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)

    # The staging file with all its bytes and without its mode change, in one
    # `started` window: before the mode change is issued, and after it while it is
    # still pending and does not survive.
    survivors = (("data", "file-1", "staging"), ("entry", "file-1", "staging"))
    mode_change = ("meta", "file-1", "staging", "mode")
    found = [
        position.identity
        for position in _positions(cells)
        if position.identity is not None
        and position.identity.stage == "file-1-started"
        and position.identity.survivors == survivors
    ]
    assert len(found) == 2
    before, after = found
    assert mode_change not in before.pending and mode_change in after.pending
    assert before != after
    # Either the offset or the pending keys alone already separates them.
    assert before.offset != after.offset
    assert before.pending != after.pending
    assert (before.stage, before.survivors) == (after.stage, after.survivors)


def test_two_pending_keys_of_one_role_are_refused(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    # Built by hand: one effect's staging leaf made twice, with both objects' bytes still
    # pending at one cut. The two would reduce to one key, and positions that differ only
    # in which of them survived would take one identity.
    leaf = scratch_leaf(recording.txid, "file-0", "staging")
    stream = Stream()
    stream.roots = {"project": 1, "metadata": 2}
    stream.events = [
        Seed("", 0),
        Mutation((Unit(("entry", 1, leaf), "insert", 10),)),
        Mutation((Unit(("data", 10), "image", 10, b"first"),)),
        Mutation((Unit(("entry", 1, leaf), "remove", 10),)),
        Mutation((Unit(("entry", 1, leaf), "insert", 11),)),
        Mutation((Unit(("data", 11), "image", 11, b"second"),)),
        Commit("prepared", 0),
    ]
    stages = derive_stages(stream, recording.txid)
    labels = PositionLabels(stream, recording.txid, recording.effects, stages, None, 1)
    cut = len(stream.events)
    pending = sorted(pending_keys_at(stream, cut))
    assert pending == [("data", 10), ("data", 11), ("entry", 1, leaf)]

    assert labels.label(2, frozenset(), (), [("entry", 1, leaf)]).identity == PositionIdentity(
        stage="seed", offset=1, survivors=(), pending=(("entry", "file-0", "staging"),)
    )
    with pytest.raises(AssertionError, match="reduce to one role"):
        labels.label(cut, frozenset(), (), pending)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _content_sorting(series: str, *, after: str | None = None, before: str | None = None) -> bytes:
    """The first of a fixed series of contents whose digest sorts on the asked side."""
    for index in itertools.count():
        content = f"{series} {index}".encode()
        digest = _sha256(content)
        if (after is None or digest > after) and (before is None or digest < before):
            return content
    raise AssertionError("unreachable")


def test_identities_from_prepared_hold_across_recordings(ext4_volume):
    # Content the store already holds before the act: a file published, unrecorded, with
    # these bytes, and the seed pointer the act replaces. Staged again by the act, a held
    # blob is removed where a new one is moved in, in digest order.
    held = b"held content"
    held_digests = sorted((_sha256(held), _sha256(publisher.SEED_POINTER.encode())))
    # The new pointer is promoted after both held blobs in both recordings. The first
    # recording's new file is promoted after them too, the second's before both.
    pointer = _content_sorting("pointer", after=held_digests[-1]).decode()
    late = _content_sorting("new content", after=held_digests[-1])
    early = _content_sorting("new content", before=held_digests[0])

    def publish_held(root, bystander):
        publisher.publish(select_backend(), root, bystander, {"earlier.txt": held}, None, variant="known-halts")

    def recorded(new: bytes) -> Recording:
        return _recorded(
            ext4_volume,
            "known-halts",
            files={"held.txt": held, "new.txt": new},
            pointer=pointer,
            before=publish_held,
        )

    first, second = recorded(late), recorded(early)
    assert first.txid != second.txid

    def identities(recording: Recording) -> tuple[list, list]:
        cells, _accounting = enumerate_cells(recording, policy=BOUNDARY)
        prepared = _stage(recording, "prepared").position
        positions = _positions(cells)
        return (
            [position.identity for position in positions if position.cut < prepared],
            [position.identity for position in positions if position.cut >= prepared],
        )

    first_before, first_from = identities(first)
    second_before, second_from = identities(second)
    # The construction bites: before `prepared` the two recordings differ.
    assert first_before != second_before
    # From `prepared` on they are equal, in equal order.
    assert first_from and first_from == second_from
    assert [stage.name for stage in first.stages] == [stage.name for stage in second.stages]


def test_rename_model_requires_a_recording_and_known_policy():
    assert CutPolicy().rename_model == "independent"
    with pytest.raises(ValueError, match="rename_model"):
        CutPolicy(rename_model="atomic")  # pyright: ignore[reportArgumentType] - reject malformed input
    with pytest.raises(ValueError, match="recording"):
        enumerate_cells(Stream(), policy=CutPolicy(rename_model="ext4-jbd2"))
