import pytest

from atoms.core.compiler import compile_spec
from atoms.core.effects import CreateFileNoClobber
from atoms.core.errors import ProtocolError
from atoms.core.fingerprint import ABSENT
from atoms.core.recovery import (
    OBSERVED_ABSENT,
    CommitDecision,
    EffectJournalState,
    HaltReason,
    JournalState,
    PersistentNode,
    PersistentObservation,
    ProjectRoot,
    RecoveryTopology,
    ScratchNode,
    ScratchObservation,
    ScratchRole,
    TopologyParent,
    TransactionState,
    build_recovery_snapshot,
)
from atoms.core.recovery.journal import (
    AuthorityKind,
    FrontierDirection,
    classify_transaction_authority,
    reconstruct_frontiers,
)
from atoms.core.spec import build_spec
from tests.fixtures.core.recovery.recovery_support import create_snapshot
from tests.support import DIGEST, F, G


@pytest.mark.parametrize(
    ("state", "journals", "expected"),
    [
        (TransactionState.PREPARED, (JournalState.PENDING,), AuthorityKind.CLASSIFY),
        (TransactionState.APPLYING, (JournalState.STARTED,), AuthorityKind.CLASSIFY),
        (TransactionState.APPLIED, (JournalState.DONE,), AuthorityKind.CLASSIFY),
        (TransactionState.ROLLING_BACK, (JournalState.STARTED,), AuthorityKind.CLASSIFY),
        (
            TransactionState.ROLLING_BACK,
            (JournalState.UNDO_STARTED,),
            AuthorityKind.CLASSIFY,
        ),
        (TransactionState.ROLLED_BACK, (JournalState.UNDONE,), AuthorityKind.DETACH),
    ],
)
def test_single_effect_legal_languages(state, journals, expected):
    snapshot = create_snapshot(state=state, journal=journals[0])
    assert classify_transaction_authority(snapshot).kind is expected


def test_commit_decision_conflict_has_closed_reason():
    snapshot = create_snapshot(
        state=TransactionState.APPLIED,
        journal=JournalState.DONE,
        commit_decision=CommitDecision.COMMITTED,
    )
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.COMMIT_DECISION_CONFLICT


def test_detached_nonterminal_halts_without_reattachment():
    decision = classify_transaction_authority(create_snapshot(active=False))
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.ACTIVE_BINDING_MISSING


@pytest.mark.parametrize(
    "states",
    [
        (JournalState.DONE, JournalState.STARTED, JournalState.PENDING),
        (JournalState.DONE, JournalState.UNDO_STARTED, JournalState.UNDONE),
        (JournalState.DONE, JournalState.UNDO_STARTED, JournalState.PENDING),
        (JournalState.UNDO_STARTED, JournalState.UNDONE, JournalState.PENDING),
        (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.PENDING),
        (JournalState.DONE, JournalState.UNDONE, JournalState.PENDING),
        (JournalState.DONE, JournalState.DONE, JournalState.DONE),
        (JournalState.UNDONE, JournalState.UNDONE, JournalState.PENDING),
        (JournalState.PENDING, JournalState.PENDING, JournalState.PENDING),
    ],
)
def test_rolling_back_accepts_reachable_frontiers(three_effect_snapshot, states):
    snapshot = three_effect_snapshot(TransactionState.ROLLING_BACK, states)
    assert classify_transaction_authority(snapshot).kind is AuthorityKind.CLASSIFY


def test_two_effect_rolling_back_accepts_undo_started_before_pending():
    compiled = compile_spec(
        build_spec(
            consumer_tag="cnsmr",
            intent_digest=DIGEST,
            initial_surface={"a.txt": ABSENT, "b.txt": ABSENT},
            final_surface={"a.txt": F, "b.txt": G},
            effects=(
                CreateFileNoClobber("e1", "a.txt", F),
                CreateFileNoClobber("e2", "b.txt", G),
            ),
        )
    )
    project = ProjectRoot()
    topology = RecoveryTopology(
        parents=(
            TopologyParent(PersistentNode("a.txt"), project),
            TopologyParent(PersistentNode("b.txt"), project),
            TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
            TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
        )
    )
    snapshot = build_recovery_snapshot(
        compiled=compiled,
        topology=topology,
        transaction_state=TransactionState.ROLLING_BACK,
        commit_decision=CommitDecision.UNCOMMITTED,
        rollback_result=None,
        halt_diagnostic=None,
        active=True,
        journals=(
            EffectJournalState("e1", JournalState.UNDO_STARTED),
            EffectJournalState("e2", JournalState.PENDING),
        ),
        persistent_observations=(
            PersistentObservation("a.txt", OBSERVED_ABSENT),
            PersistentObservation("b.txt", OBSERVED_ABSENT),
        ),
        scratch_observations=(
            ScratchObservation("e1", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
        ),
    )
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.CLASSIFY
    assert decision.halt_reason is None


@pytest.mark.parametrize(
    "states",
    [
        (JournalState.STARTED, JournalState.UNDONE, JournalState.PENDING),
        (JournalState.STARTED, JournalState.UNDO_STARTED, JournalState.PENDING),
        (JournalState.UNDO_STARTED, JournalState.STARTED, JournalState.PENDING),
        (JournalState.UNDO_STARTED, JournalState.UNDO_STARTED, JournalState.PENDING),
        (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.UNDO_STARTED),
        (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.UNDONE),
        (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.DONE),
        (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.STARTED),
    ],
)
def test_rolling_back_rejects_illegal_undo_frontiers(three_effect_snapshot, states):
    snapshot = three_effect_snapshot(TransactionState.ROLLING_BACK, states)
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.JOURNAL_TOPOLOGY_INVALID


@pytest.mark.parametrize(
    "states",
    [
        (JournalState.PENDING, JournalState.UNDONE, JournalState.PENDING),
        (JournalState.UNDONE, JournalState.PENDING, JournalState.UNDONE),
    ],
)
def test_rolling_back_rejects_undone_after_pending(three_effect_snapshot, states):
    snapshot = three_effect_snapshot(TransactionState.ROLLING_BACK, states)
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.JOURNAL_TOPOLOGY_INVALID


@pytest.mark.parametrize(
    ("state", "states"),
    [
        (TransactionState.PREPARED, (JournalState.DONE,) * 3),
        (
            TransactionState.PREPARED,
            (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.PENDING),
        ),
        (
            TransactionState.APPLYING,
            (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.PENDING),
        ),
        (
            TransactionState.ROLLED_BACK,
            (JournalState.DONE, JournalState.UNDONE, JournalState.PENDING),
        ),
        (
            TransactionState.ROLLED_BACK,
            (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.PENDING),
        ),
    ],
)
def test_each_state_uses_its_own_journal_language(
    three_effect_snapshot,
    state,
    states,
):
    decision = classify_transaction_authority(three_effect_snapshot(state, states))
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.JOURNAL_TOPOLOGY_INVALID


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize(
    "commit_decision",
    [CommitDecision.UNCOMMITTED, CommitDecision.COMMITTED],
)
def test_halted_short_circuits_language_rederivation(
    halted_authority_snapshot,
    active,
    commit_decision,
):
    snapshot = halted_authority_snapshot(
        (JournalState.DONE, JournalState.PENDING, JournalState.UNDONE),
        active=active,
        commit_decision=commit_decision,
    )
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.STABLE_HALT
    assert decision.halt_reason is snapshot.halt_diagnostic.reason


@pytest.mark.parametrize(
    ("state", "commit_decision"),
    [
        (TransactionState.PREPARED, CommitDecision.COMMITTED),
        (TransactionState.APPLYING, CommitDecision.COMMITTED),
        (TransactionState.APPLIED, CommitDecision.COMMITTED),
        (TransactionState.ROLLING_BACK, CommitDecision.COMMITTED),
        (TransactionState.ROLLED_BACK, CommitDecision.COMMITTED),
        (TransactionState.COMMITTED, CommitDecision.UNCOMMITTED),
    ],
)
def test_every_state_rejects_an_incompatible_commit_decision(
    three_effect_snapshot,
    state,
    commit_decision,
):
    journal = (
        (JournalState.DONE,) * 3
        if state in {TransactionState.APPLIED, TransactionState.COMMITTED}
        else (JournalState.UNDONE,) * 3
        if state is TransactionState.ROLLED_BACK
        else (JournalState.PENDING,) * 3
    )
    decision = classify_transaction_authority(
        three_effect_snapshot(state, journal, commit_decision=commit_decision)
    )
    assert decision.kind is AuthorityKind.HALT
    assert decision.halt_reason is HaltReason.COMMIT_DECISION_CONFLICT


@pytest.mark.parametrize(
    ("state", "journal"),
    [
        (TransactionState.COMMITTED, JournalState.DONE),
        (TransactionState.ROLLED_BACK, JournalState.UNDONE),
    ],
)
def test_detached_terminal_requires_no_recovery(state, journal):
    snapshot = create_snapshot(
        state=state,
        journal=journal,
        commit_decision=(
            CommitDecision.COMMITTED
            if state is TransactionState.COMMITTED
            else CommitDecision.UNCOMMITTED
        ),
        active=False,
    )
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is AuthorityKind.NO_RECOVERY
    assert decision.halt_reason is None


def test_active_committed_transaction_is_classified_for_cleanup():
    snapshot = create_snapshot(
        state=TransactionState.COMMITTED,
        journal=JournalState.DONE,
        commit_decision=CommitDecision.COMMITTED,
    )
    assert classify_transaction_authority(snapshot).kind is AuthorityKind.CLASSIFY


def test_all_pending_forward_frontier_is_initial():
    snapshot = create_snapshot(
        state=TransactionState.PREPARED,
        journal=JournalState.PENDING,
    )
    frontier = reconstruct_frontiers(snapshot)[0]
    first = snapshot.compiled.timelines[0].occurrences[0]
    assert frontier.direction is FrontierDirection.INITIAL
    assert frontier.effect_index is None
    assert frontier.effect_id is None
    assert frontier.journal_state is None
    assert frontier.expected_state == first.pre
    assert frontier.admissible_states == (first.pre,)


def test_forward_started_frontier_retains_baseline_and_closed_states():
    snapshot = create_snapshot(
        state=TransactionState.APPLYING,
        journal=JournalState.STARTED,
    )
    frontier = reconstruct_frontiers(snapshot)[0]
    occurrence = snapshot.compiled.timelines[0].occurrences[0]
    assert frontier.direction is FrontierDirection.FORWARD
    assert frontier.effect_index == 0
    assert frontier.effect_id == "e1"
    assert frontier.journal_state is JournalState.STARTED
    assert frontier.expected_state == occurrence.pre
    assert frontier.admissible_states == (occurrence.pre, occurrence.post)


def test_forward_frontier_uses_compiled_occurrence_order_after_completed_effect(
    three_effect_snapshot,
):
    snapshot = three_effect_snapshot(
        TransactionState.APPLYING,
        (JournalState.DONE, JournalState.PENDING, JournalState.PENDING),
    )
    frontier = reconstruct_frontiers(snapshot)[0]
    occurrences = snapshot.compiled.timelines[0].occurrences
    assert frontier.direction is FrontierDirection.FORWARD
    assert frontier.effect_index == 0
    assert frontier.effect_id == "e1"
    assert frontier.journal_state is JournalState.DONE
    assert frontier.expected_state == occurrences[0].post
    assert frontier.admissible_states == (occurrences[0].post,)


def test_forward_frontier_selects_started_repeated_path_occurrence(
    three_effect_snapshot,
):
    snapshot = three_effect_snapshot(
        TransactionState.APPLYING,
        (JournalState.DONE, JournalState.STARTED, JournalState.PENDING),
    )
    frontier = reconstruct_frontiers(snapshot)[0]
    occurrence = snapshot.compiled.timelines[0].occurrences[1]
    assert frontier.effect_index == 1
    assert frontier.effect_id == "e2"
    assert frontier.journal_state is JournalState.STARTED
    assert frontier.expected_state == occurrence.pre
    assert frontier.admissible_states == (occurrence.pre, occurrence.post)


@pytest.mark.parametrize(
    ("states", "expected_index", "expected_journal"),
    [
        (
            (JournalState.DONE, JournalState.UNDONE, JournalState.PENDING),
            0,
            JournalState.DONE,
        ),
        (
            (JournalState.DONE, JournalState.UNDO_STARTED, JournalState.UNDONE),
            1,
            JournalState.UNDO_STARTED,
        ),
        (
            (JournalState.DONE, JournalState.UNDO_STARTED, JournalState.PENDING),
            1,
            JournalState.UNDO_STARTED,
        ),
        (
            (JournalState.UNDO_STARTED, JournalState.PENDING, JournalState.PENDING),
            0,
            JournalState.UNDO_STARTED,
        ),
        (
            (JournalState.DONE, JournalState.STARTED, JournalState.PENDING),
            1,
            JournalState.STARTED,
        ),
    ],
)
def test_reverse_frontier_selects_latest_applied_or_in_flight_occurrence(
    three_effect_snapshot,
    states,
    expected_index,
    expected_journal,
):
    snapshot = three_effect_snapshot(TransactionState.ROLLING_BACK, states)
    frontier = reconstruct_frontiers(snapshot)[0]
    occurrence = snapshot.compiled.timelines[0].occurrences[expected_index]
    assert frontier.direction is FrontierDirection.REVERSE
    assert frontier.effect_index == expected_index
    assert frontier.effect_id == f"e{expected_index + 1}"
    assert frontier.journal_state is expected_journal
    assert frontier.expected_state == occurrence.post
    assert frontier.admissible_states == (
        (occurrence.post,)
        if expected_journal is JournalState.DONE
        else (occurrence.post, occurrence.pre)
        if expected_journal is JournalState.UNDO_STARTED
        else (occurrence.pre, occurrence.post)
    )


def test_all_undone_or_pending_reverse_frontier_is_initial(
    three_effect_snapshot,
):
    snapshot = three_effect_snapshot(
        TransactionState.ROLLING_BACK,
        (JournalState.UNDONE, JournalState.UNDONE, JournalState.PENDING),
    )
    frontier = reconstruct_frontiers(snapshot)[0]
    first = snapshot.compiled.timelines[0].occurrences[0]
    assert frontier.direction is FrontierDirection.INITIAL
    assert frontier.expected_state == first.pre
    assert frontier.admissible_states == (first.pre,)


def test_public_entry_points_reject_non_snapshot_values():
    with pytest.raises(ProtocolError, match="factory-issued RecoverySnapshot"):
        classify_transaction_authority(object())  # type: ignore[arg-type]
    with pytest.raises(ProtocolError, match="factory-issued RecoverySnapshot"):
        reconstruct_frontiers(object())  # type: ignore[arg-type]


def test_malformed_journal_internals_raise_protocol_error():
    snapshot = create_snapshot()
    object.__setattr__(
        snapshot,
        "journals",
        (EffectJournalState("not-e1", JournalState.STARTED),),
    )
    with pytest.raises(ProtocolError, match="journal coverage"):
        reconstruct_frontiers(snapshot)


def test_malformed_transaction_state_raises_protocol_error():
    snapshot = create_snapshot()
    object.__setattr__(snapshot, "transaction_state", "applying")
    with pytest.raises(ProtocolError, match="transaction_state"):
        classify_transaction_authority(snapshot)


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("journal", [JournalState.PRESERVED, JournalState.PRESERVING])
def test_preservation_authority_precedes_observation_and_detach(active, journal):
    from atoms.core.recovery import HaltPlan, ObservedContended, RollbackResult, classify_recovery
    from tests.fixtures.core.recovery.recovery_support import make_delete_case, make_noop_replace_case

    for factory in (lambda: make_delete_case("pre", "absent", journal),
                    lambda: make_noop_replace_case("absent", journal)):
        source, _ = factory()
        assert classify_transaction_authority(source).halt_reason is HaltReason.JOURNAL_TOPOLOGY_INVALID
        terminal = build_recovery_snapshot(
            compiled=source.compiled, topology=source.topology,
            transaction_state=TransactionState.ROLLED_BACK,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=RollbackResult.EXTERNAL_DRIFT_PRESERVED,
            halt_diagnostic=None, active=active, journals=source.journals,
            persistent_observations=(PersistentObservation("a.txt", ObservedContended()),),
            scratch_observations=source.scratch_observations,
        )
        assert classify_transaction_authority(terminal).halt_reason is HaltReason.JOURNAL_TOPOLOGY_INVALID
    snapshot = create_snapshot(
        state=TransactionState.ROLLED_BACK, active=active, journal=journal,
        live=ObservedContended(), staging=OBSERVED_ABSENT,
    )
    plan = classify_recovery(snapshot)
    assert type(plan) is HaltPlan
    assert plan.diagnostic.reason is HaltReason.JOURNAL_TOPOLOGY_INVALID
    good = create_snapshot(
        state=TransactionState.ROLLED_BACK, active=active, journal=JournalState.PRESERVED,
        live=ObservedContended(), staging=OBSERVED_ABSENT,
        rollback_result=RollbackResult.EXTERNAL_DRIFT_PRESERVED,
    )
    assert classify_transaction_authority(good).kind is (
        AuthorityKind.DETACH if active else AuthorityKind.NO_RECOVERY
    )


@pytest.mark.parametrize("labels,valid", [
    ("done preserving preserved", True), ("preserving undone pending", True),
    ("undo_started preserved undone", True), ("preserved undone pending", True),
    ("preserving undo_started preserved", False), ("pending preserved pending", False),
    ("preserved preserving pending", False), ("preserving preserving pending", False),
    ("started preserved pending", False),
])
def test_preservation_reverse_language(labels, valid):
    from tests.fixtures.core.recovery.recovery_support import make_three_effect_snapshot

    first, second, third = labels.split()
    states = (JournalState(first), JournalState(second), JournalState(third))
    snapshot = make_three_effect_snapshot(TransactionState.ROLLING_BACK, states)
    decision = classify_transaction_authority(snapshot)
    assert decision.kind is (AuthorityKind.CLASSIFY if valid else AuthorityKind.HALT)
    if valid and JournalState.PRESERVING in states:
        frontier, = reconstruct_frontiers(snapshot)
        assert frontier.journal_state is JournalState.PRESERVING
        assert len(frontier.admissible_states) == 2
