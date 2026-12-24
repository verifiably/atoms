"""The stages of a recording: its commit labels, the two chain marks and the enclosing lease."""

from __future__ import annotations

import copy
import dataclasses
from collections import Counter

import pytest

from atoms.chain.errors import ChainStateInvalid
from atoms.chain.model import RegisteredEntry, SettledEntry, decode_entry
from atoms.fs.platform import select_backend
from atoms.persistence_cut import Recording, Stage, Workload, allocate_workspace, enumerate_cells, record
from atoms.persistence_cut.stages import decision_position, derive_stages
from atoms.persistence_cut.state import durable_state
from atoms.persistence_cut.stream import Barrier, Commit, LockCall, Mutation, Seed
from tests.persistence_cut import publisher
from tests.persistence_cut.test_recording import SeamLog

VARIANTS = ("clean", "known-halts")
FILES = {"a.txt": b"alpha", "b.txt": b"beta", "c.txt": b"gamma"}

# Every store commit of the stand-in's one transaction, with the stand-in's effect ids.
COMMITS = [
    "prepared",
    "registration-binding",
    "applying",
    "dir-0-started",
    "dir-0-done",
    "file-0-started",
    "file-0-done",
    "file-1-started",
    "file-1-done",
    "file-2-started",
    "file-2-done",
    "pointer-started",
    "pointer-done",
    "applied",
    "committed",
    "settlement-binding",
    "detach",
]
MARKS = ("registration-durable", "settlement-durable", "lease-acquired", "lease-released")
# Commits and marks together, in the order the act passes them.
STAGES = [
    "lease-acquired",
    "prepared",
    "registration-durable",
    *COMMITS[1:15],
    "settlement-durable",
    "settlement-binding",
    "detach",
    "lease-released",
]


def _recorded(volume, variant: publisher.Variant, *, backend=None) -> Recording:
    workspace = allocate_workspace(volume)
    root, bystander = publisher.build_seed(workspace, variant=variant)
    workload = Workload(
        name=f"stand-in-{variant}",
        workspace=workspace,
        root=root,
        bystanders=(bystander,),
        act=lambda recording_backend: publisher.publish(
            recording_backend, root, bystander, FILES, "next", variant=variant
        ),
    )
    # A patcher made for this one call: `record` undoes all of it before returning.
    return record(
        workload,
        backend=select_backend() if backend is None else backend,
        patcher=pytest.MonkeyPatch(),
    )


def _named(recording: Recording) -> dict[str, Stage]:
    return {stage.name: stage for stage in recording.stages}


def _holds(calls: list[LockCall]) -> list[tuple[int, int]]:
    """Every hold of the root's lock as `(position acquired, position released)`: a hold
    ends when the descriptor that took the lock is closed."""
    closed = {call.descriptor: call.position for call in calls if call.call == "close_fd"}
    return [
        (call.position, closed[call.descriptor]) for call in calls if call.call == "lock_exclusive"
    ]


# --- the root's lock traffic, noted beside the stream --------------------------------


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_roots_lock_traffic_is_noted_beside_the_stream(ext4_volume, variant):
    log = SeamLog(select_backend())

    recording = _recorded(ext4_volume, variant, backend=log)

    lock = f"{recording.workload.root.metadata_root}/lock"
    # What passed the seam on the root's lock, each descriptor numbered as it first appears.
    numbered: dict[int, int] = {}
    passed = [
        (name, numbered.setdefault(opening, len(numbered)))
        for name, path, opening in log.calls
        if path == lock and name in ("lock_exclusive", "close_fd")
    ]
    noted = recording.stream.lock_calls
    renumbered: dict[int, int] = {}
    assert [(call.call, renumbered.setdefault(call.descriptor, len(renumbered))) for call in noted] == passed
    assert Counter(name for name, _descriptor in passed)["lock_exclusive"] >= 3
    # The bystander's lock really was taken through the seam, and none of it is noted.
    bystander_lock = f"{recording.workload.bystanders[0].metadata_root}/lock"
    assert ("lock_exclusive", bystander_lock) in log.named()

    # Noted against the stream, never in it: no event is a lock call, and a call's
    # position is the number of events recorded before it.
    stream = recording.stream
    assert {type(event) for event in stream.events} == {Seed, Mutation, Barrier, Commit}
    positions = [call.position for call in noted]
    assert positions == sorted(positions)
    assert positions[0] == 1, "the first lock is taken before the act records anything"
    assert positions[-1] == len(stream.events), "the last close follows every event"


# --- commit labels -----------------------------------------------------------------------


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_commit_labels_are_listed_in_stream_order_with_the_stand_ins_effect_ids(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    commits = [stage for stage in recording.stages if stage.kind == "commit"]
    assert [stage.name for stage in commits] == COMMITS
    # A commit's position is the first cut that holds it: one past its event.
    stream = recording.stream
    assert [stage.position for stage in commits] == [stream.commit_index(label) + 1 for label in COMMITS]
    assert [type(stream.events[stage.position - 1]) for stage in commits] == [Commit] * len(COMMITS)
    assert all(not stage.ordering_only for stage in commits)


# --- derived marks -------------------------------------------------------------------------


@pytest.mark.parametrize("variant", VARIANTS)
def test_each_derived_mark_occurs_once(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    marks = [stage.name for stage in recording.stages if stage.kind == "mark"]
    assert sorted(marks) == sorted(MARKS)
    assert {stage.kind for stage in recording.stages} == {"commit", "mark"}
    names = [stage.name for stage in recording.stages]
    assert len(names) == len(set(names)), "a stage name occurs twice"


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_stages_are_in_the_order_the_act_passes_them(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    names = [stage.name for stage in recording.stages]
    assert names == STAGES
    positions = [stage.position for stage in recording.stages]
    assert positions == sorted(positions)
    # Settlement is durable before the lease is released (the order L1 turns on).
    stages = _named(recording)
    assert names.index("settlement-durable") < names.index("lease-released")
    assert stages["settlement-durable"].position < stages["lease-released"].position
    assert stages["lease-acquired"].position < stages["prepared"].position < stages["lease-released"].position


def _chain_entries_of(recording: Recording, cut: int, kind: type[RegisteredEntry | SettledEntry]) -> list[str]:
    """The paths of the durable chain entries of `kind` for the act's txid at `cut`."""
    found = []
    for path, value in durable_state(recording.stream, cut).tree.items():
        if not path.startswith("project/.#~chain/") or value[0] != "file":
            continue
        try:
            _previous, entry = decode_entry(value[1])
        except ChainStateInvalid:
            continue
        if isinstance(entry, kind) and entry.txid == recording.txid:
            found.append(path)
    return found


@pytest.mark.parametrize(
    ("mark", "kind"),
    [("registration-durable", RegisteredEntry), ("settlement-durable", SettledEntry)],
)
def test_a_chain_mark_is_the_barrier_that_makes_the_acts_entry_durable(ext4_volume, mark, kind):
    recording = _recorded(ext4_volume, "clean")

    stage = _named(recording)[mark]
    assert type(recording.stream.events[stage.position - 1]) is Barrier
    assert _chain_entries_of(recording, stage.position - 1, kind) == []
    assert len(_chain_entries_of(recording, stage.position, kind)) == 1
    assert not stage.ordering_only, "the barrier changes the durable state"


def test_a_chain_mark_belongs_to_the_acts_own_transaction(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    other = _recorded(ext4_volume, "clean").txid
    assert other != recording.txid

    # Read for another transaction, the stream's chain entries are not its marks; the
    # commits and the lease marks, which name no transaction, are as before.
    names = [stage.name for stage in derive_stages(recording.stream, other)]
    assert names == [name for name in STAGES if name not in ("registration-durable", "settlement-durable")]


@pytest.mark.parametrize("variant", VARIANTS)
def test_lease_marks_pick_the_enclosing_hold(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    stages = _named(recording)
    prepared = stages["prepared"].position
    holds = _holds(recording.stream.lock_calls)
    # The stand-in takes and releases the root's lock before its transaction and after
    # it too: those holds are not the marks.
    earlier = [hold for hold in holds if hold[1] < prepared]
    later = [hold for hold in holds if hold[0] >= stages["detach"].position]
    enclosing = [hold for hold in holds if hold[0] < prepared <= hold[1]]
    assert earlier, "no hold released before the transaction"
    assert later, "no hold taken after the transaction"
    assert len(enclosing) == 1, "one hold encloses the prepared commit"

    assert (stages["lease-acquired"].position, stages["lease-released"].position) == enclosing[0]
    assert stages["lease-acquired"].position > min(hold[0] for hold in earlier)
    assert stages["lease-released"].position < max(hold[1] for hold in later)
    # The first close of the root's lock after the act begins ends an earlier hold, and
    # the first close after the lease is taken is a second descriptor's on the lock file.
    closes = [call.position for call in recording.stream.lock_calls if call.call == "close_fd"]
    assert closes[0] < prepared
    after_acquiring = next(position for position in closes if position >= stages["lease-acquired"].position)
    assert after_acquiring < prepared


@pytest.mark.parametrize("variant", VARIANTS)
def test_the_lease_marks_are_ordering_only_and_shared_events_are_co_located(ext4_volume, variant):
    recording = _recorded(ext4_volume, variant)

    assert {stage.name for stage in recording.stages if stage.ordering_only} == {
        "lease-acquired",
        "lease-released",
    }
    at = Counter(stage.position for stage in recording.stages)
    assert all(stage.co_located == (at[stage.position] > 1) for stage in recording.stages)
    # The engine closes the lease directly after its last commit: the release adds no
    # cut of its own.
    assert {stage.name for stage in recording.stages if stage.co_located} == {"detach", "lease-released"}


# --- the commit decision -------------------------------------------------------------------


def test_the_decision_position_is_the_committed_commit(ext4_volume):
    recording = _recorded(ext4_volume, "clean")

    assert recording.decision_position == _named(recording)["committed"].position
    assert recording.decision_position == recording.stream.commit_index("committed") + 1


def test_a_rolled_back_recording_has_no_decision_position(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    # Built by hand: the same stream with its decision commit labelled as the transaction
    # state a rollback commits instead.
    stream = copy.copy(recording.stream)
    stream.events = [
        Commit("rolling_back", event.backup_id)
        if type(event) is Commit and event.label == "committed"
        else event
        for event in recording.stream.events
    ]
    stages = derive_stages(stream, recording.txid)
    rolled_back = dataclasses.replace(
        recording, stream=stream, stages=stages, decision_position=decision_position(stages)
    )

    assert rolled_back.decision_position is None
    assert "committed" not in [stage.name for stage in rolled_back.stages]
    assert sorted(stage.name for stage in rolled_back.stages if stage.kind == "mark") == sorted(MARKS)
    cells, _accounting = enumerate_cells(rolled_back)
    assert not any(position.decided for cell in cells for position in cell.positions)


def test_two_stages_of_one_name_are_refused(ext4_volume):
    recording = _recorded(ext4_volume, "clean")
    # Built by hand: a position is labelled by a stage's name, so two commits of one label
    # could not be told apart.
    stream = copy.copy(recording.stream)
    stream.events = [
        Commit("applying", event.backup_id) if type(event) is Commit and event.label == "applied" else event
        for event in recording.stream.events
    ]

    with pytest.raises(ValueError, match="applying"):
        derive_stages(stream, recording.txid)
