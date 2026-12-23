from dataclasses import fields, is_dataclass
from itertools import pairwise, product

import pytest

import atoms.core.recovery.classifier as classifier_module
from atoms.core.compiler import compile_spec
from atoms.core.effects import (
    CreateDirectory,
    CreateFileNoClobber,
    DeletePath,
    MoveNoClobber,
    ReplaceFile,
)
from atoms.core.errors import ProtocolError
from atoms.core.fingerprint import ABSENT, FileState
from atoms.core.recovery import (
    OBSERVED_ABSENT,
    ActionPlan,
    CommitDecision,
    DetachActive,
    EffectJournalState,
    EntryIdentity,
    FileBuildRelation,
    HaltPlan,
    JointObservation,
    JournalState,
    NoRecoveryPlan,
    ObservedAbsent,
    ObservedDirectory,
    ObservedFile,
    ObservedSymlink,
    PersistentNode,
    PersistentObservation,
    PlanDisposition,
    PreserveExternal,
    ProjectRoot,
    RecoverySnapshot,
    RecoveryTopology,
    RemoveScratch,
    RollbackResult,
    ScratchNode,
    ScratchObservation,
    ScratchRole,
    TopologyParent,
    TransactionState,
    TransformEffectTuple,
    TransitionEffectState,
    TransitionTransactionState,
    WorkRoot,
    apply_recovery_plan,
    build_recovery_snapshot,
    classify_recovery,
    reduce_recovery_plan_prefix,
)
from atoms.core.recovery.variants import EffectDecision, classify_effect
from atoms.core.spec import build_spec
from tests.fixtures.core.recovery.recovery_support import make_directory_descendant_case
from tests.support import DIGEST, D, F, G

_PLAN_TYPES = {ActionPlan, HaltPlan, NoRecoveryPlan}
_FILE_OBSERVATION_CLASSES = ("absent", "pre", "post", "prefix", "foreign")
_RELEVANT_JOURNALS = (
    JournalState.STARTED,
    JournalState.DONE,
    JournalState.UNDO_STARTED,
    JournalState.PRESERVING,
    JournalState.PRESERVED,
)
_NON_IDENTITY_STEPS = {
    TransitionTransactionState,
    TransitionEffectState,
    PreserveExternal,
    DetachActive,
}


def plan_projection(plan):
    identity_labels: dict[EntryIdentity, int] = {}

    def project(value):
        if type(value) is EntryIdentity:
            if value not in identity_labels:
                identity_labels[value] = len(identity_labels)
            return ("EntryIdentity", identity_labels[value])
        if is_dataclass(value):
            return (
                type(value).__name__,
                tuple(
                    (field.name, project(getattr(value, field.name)))
                    for field in fields(value)
                ),
            )
        if type(value) is tuple:
            return tuple(project(item) for item in value)
        return value

    return project(plan)


def _entry_identity_tokens(entry) -> set[EntryIdentity]:
    if type(entry) in {ObservedAbsent, ObservedSymlink}:
        return set()
    if type(entry) in {ObservedFile, ObservedDirectory}:
        return {entry.identity}
    raise AssertionError("identity walker encountered an open observation variant")


def _joint_identity_tokens(observation: JointObservation) -> set[EntryIdentity]:
    if type(observation) is not JointObservation:
        raise AssertionError("identity walker requires an exact JointObservation")
    return {
        token
        for item in (*observation.persistent, *observation.scratch)
        for token in _entry_identity_tokens(item.entry)
    }


def snapshot_identity_tokens(snapshot: RecoverySnapshot) -> set[EntryIdentity]:
    if type(snapshot) is not RecoverySnapshot:
        raise AssertionError("identity walker requires an exact RecoverySnapshot")
    return {
        token
        for item in (
            *snapshot.persistent_observations,
            *snapshot.scratch_observations,
        )
        for token in _entry_identity_tokens(item.entry)
    }


def plan_identity_tokens(plan) -> set[EntryIdentity]:
    if type(plan) not in _PLAN_TYPES:
        raise AssertionError("identity walker requires a factory-issued recovery plan")
    tokens = snapshot_identity_tokens(plan.bound_snapshot)
    for step in plan.steps:
        if type(step) in {TransformEffectTuple, RemoveScratch}:
            tokens.update(_joint_identity_tokens(step.expected_before))
            tokens.update(_joint_identity_tokens(step.result_after))
        elif type(step) not in _NON_IDENTITY_STEPS:
            raise AssertionError("identity walker encountered an open recovery step")
    return tokens


def _assert_closed_effect_decision(case) -> None:
    snapshot, frontiers = case
    decision = classify_effect(snapshot, 0, frontiers)
    assert type(decision) is EffectDecision


@pytest.mark.parametrize(
    ("transaction_state", "commit_decision", "active", "journal_states"),
    tuple(
        product(
            tuple(TransactionState),
            tuple(CommitDecision),
            (False, True),
            product(tuple(JournalState), repeat=3),
        )
    ),
)
def test_every_well_formed_state_vector_classifies(
    generated_snapshots,
    transaction_state,
    commit_decision,
    active,
    journal_states,
):
    snapshot = generated_snapshots.try_build(
        transaction_state,
        commit_decision,
        active,
        journal_states,
    )
    if snapshot is None:
        return
    plan = classify_recovery(snapshot)
    assert type(plan) in _PLAN_TYPES


def test_state_vector_generator_is_nonvacuous(generated_snapshots):
    accepted, refused = generated_snapshots.count_three_effect_cases()
    assert accepted + refused == 9_604
    assert accepted > 0
    assert refused > 0


def test_replace_create_and_delete_cover_every_joint_observation(
    replace_case,
    create_file_case,
    delete_case,
):
    for live_name, scratch_name, journal in product(
        _FILE_OBSERVATION_CLASSES,
        _FILE_OBSERVATION_CLASSES,
        _RELEVANT_JOURNALS,
    ):
        _assert_closed_effect_decision(
            replace_case(live_name, scratch_name, journal)
        )
        _assert_closed_effect_decision(
            create_file_case(live_name, scratch_name, journal)
        )
        _assert_closed_effect_decision(
            delete_case(live_name, scratch_name, journal)
        )


def test_noop_replace_covers_every_staging_class_and_relevant_journal(
    noop_replace_case,
):
    staging_classes = (
        "absent",
        "same",
        "prefix",
        "diverged",
        "foreign",
    )
    for staging_name, journal in product(
        staging_classes,
        _RELEVANT_JOURNALS,
    ):
        _assert_closed_effect_decision(
            noop_replace_case(staging_name, journal)
        )


def test_move_covers_every_identity_partition_and_presence_tuple(move_case):
    identity_partitions = (
        "different",
        "source_destination_same",
        "source_anchor_same",
        "destination_anchor_same",
        "all_same",
    )
    entry_classes = ("absent", "pre", "external", "foreign")
    for (
        source_name,
        destination_name,
        anchor_name,
        relation,
        journal,
    ) in product(
        entry_classes,
        entry_classes,
        entry_classes,
        identity_partitions,
        _RELEVANT_JOURNALS,
    ):
        _assert_closed_effect_decision(
            move_case(
                source_name,
                destination_name,
                anchor_name,
                relation,
                journal,
            )
        )


def test_directory_covers_identity_occupancy_and_descendant_partitions(
    directory_case,
):
    for live_name, work_name, relation, unmodeled, journal in product(
        ("absent", "post", "external"),
        ("absent", "post", "external"),
        ("different", "same"),
        (False, True),
        _RELEVANT_JOURNALS,
    ):
        _assert_closed_effect_decision(
            directory_case(
                live_name,
                work_name,
                relation,
                unmodeled,
                journal,
            )
        )
    for descendant_present in (False, True):
        _assert_closed_effect_decision(
            make_directory_descendant_case(
                descendant_present=descendant_present
            )
        )


def test_identity_alpha_renaming_preserves_classification(identity_case):
    original, renamed = identity_case
    assert plan_projection(classify_recovery(original)) == plan_projection(
        classify_recovery(renamed)
    )


def test_plan_conserves_source_identity_tokens(generated_snapshots):
    source = generated_snapshots.valid_case_with_identity()
    plan = classify_recovery(source)
    assert plan_identity_tokens(plan) <= snapshot_identity_tokens(source)


def test_halt_diagnostic_round_trips_across_token_universe(
    halt_restart_case,
):
    before, after_restart = halt_restart_case
    assert before.halt_diagnostic == after_restart.halt_diagnostic
    assert (
        before.persistent_observations
        != after_restart.persistent_observations
    )


def test_classification_is_deterministic(generated_snapshots):
    snapshot = generated_snapshots.valid_case()
    assert classify_recovery(snapshot) == classify_recovery(snapshot)


def test_reducer_reaches_second_pass_fixed_point(generated_snapshots):
    source = generated_snapshots.valid_case()
    next_snapshot = apply_recovery_plan(
        source,
        classify_recovery(source),
    )
    fixed = apply_recovery_plan(
        next_snapshot,
        classify_recovery(next_snapshot),
    )
    assert fixed == next_snapshot


@pytest.mark.parametrize(
    "case",
    ("restored", "refused", "committed", "halt"),
)
def test_every_recovery_outcome_reaches_a_second_pass_fixed_point(
    recovery_case,
    case,
):
    source = recovery_case(case)
    next_snapshot = apply_recovery_plan(
        source,
        classify_recovery(source),
    )
    assert (
        apply_recovery_plan(
            next_snapshot,
            classify_recovery(next_snapshot),
        )
        == next_snapshot
    )


def test_stable_halt_and_detached_terminal_are_fixed_points(
    halted_snapshot,
    terminal_snapshot,
):
    halted = apply_recovery_plan(
        halted_snapshot,
        classify_recovery(halted_snapshot),
    )
    assert halted == halted_snapshot

    detached = apply_recovery_plan(
        terminal_snapshot,
        classify_recovery(terminal_snapshot),
    )
    assert not detached.active
    assert (
        apply_recovery_plan(detached, classify_recovery(detached))
        == detached
    )


def test_unexpected_internal_fault_propagates(
    monkeypatch,
    generated_snapshots,
):
    class InjectedFault(RuntimeError):
        pass

    def fail(*args, **kwargs):
        raise InjectedFault("injected")

    monkeypatch.setattr(classifier_module, "reconstruct_frontiers", fail)
    with pytest.raises(InjectedFault, match="injected"):
        classify_recovery(generated_snapshots.valid_case())


def test_classifier_gathers_all_evidence_before_returning_a_halt(
    two_effect_snapshot,
    monkeypatch,
):
    seen: list[int] = []
    original = classifier_module.classify_effect

    def recording(snapshot, effect_index, frontiers):
        seen.append(effect_index)
        return original(snapshot, effect_index, frontiers)

    monkeypatch.setattr(classifier_module, "classify_effect", recording)
    plan = classify_recovery(
        two_effect_snapshot(first="halt", second="repairable")
    )

    assert seen == [1, 0]
    assert type(plan) is HaltPlan
    assert not any(
        type(step) in {TransformEffectTuple, RemoveScratch}
        for step in plan.steps
    )


def test_committed_recovery_never_rolls_back(committed_snapshot):
    plan = classify_recovery(committed_snapshot)
    assert plan.disposition is PlanDisposition.COMMITTED_CLEANUP
    assert all(
        not (
            type(step) is TransitionTransactionState
            and step.to_state is TransactionState.ROLLING_BACK
        )
        for step in plan.steps
    )


def test_committed_repeated_path_cleanup_preserves_the_final_surface(
    committed_repeated_replace_snapshot,
):
    source = committed_repeated_replace_snapshot
    plan = classify_recovery(source)
    terminal = apply_recovery_plan(source, plan)

    assert plan.disposition is PlanDisposition.COMMITTED_CLEANUP
    assert terminal.persistent_observations == source.persistent_observations
    assert all(
        type(step) is not TransformEffectTuple for step in plan.steps
    )


def test_external_drift_is_preserved(prepared_drift_snapshot):
    source = prepared_drift_snapshot
    terminal = apply_recovery_plan(source, classify_recovery(source))

    assert terminal.persistent_observations == source.persistent_observations
    assert (
        terminal.rollback_result
        is RollbackResult.EXTERNAL_DRIFT_PRESERVED
    )


def test_dependencies_are_irrelevant_to_recovery_order(
    snapshot_pair_differing_only_dependencies,
):
    left, right = snapshot_pair_differing_only_dependencies
    assert left.persistent_observations is right.persistent_observations
    assert left.scratch_observations is right.scratch_observations

    left_plan = classify_recovery(left)
    right_plan = classify_recovery(right)
    assert left_plan.disposition == right_plan.disposition
    assert left_plan.steps == right_plan.steps


def test_plan_is_bound_to_its_exact_source(identity_case):
    original, renamed = identity_case
    plan = classify_recovery(original)

    with pytest.raises(
        ProtocolError,
        match="bound source snapshot",
    ):
        apply_recovery_plan(renamed, plan)


def test_scratch_absence_has_variant_specific_semantics(
    replace_case,
    create_file_case,
):
    lost_replace_preimage, _ = replace_case(
        "post",
        "absent",
        JournalState.DONE,
    )
    landed_create, _ = create_file_case(
        "post",
        "absent",
        JournalState.DONE,
    )

    assert type(classify_recovery(lost_replace_preimage)) is HaltPlan
    assert type(classify_recovery(landed_create)) is ActionPlan


def test_1100_component_topology_classifies_without_recursion_failure(
    generated_snapshots,
):
    source = generated_snapshots.deep_topology_case()
    assert type(classify_recovery(source)) in _PLAN_TYPES


_THIRD_FILE = FileState(
    content_hash="sha256:" + "5" * 64,
    mode=0o644,
    byte_len=7,
)
_EXTERNAL_FILE = FileState(
    content_hash="sha256:" + "9" * 64,
    mode=0o600,
    byte_len=19,
)


def _pending_tail_case(name: str) -> tuple[RecoverySnapshot, RollbackResult]:
    """Build a partly applied multi-effect snapshot whose rollback has a PENDING tail.

    Returns `(snapshot, expected_rollback_result)`. Every prefix of the rollback plan
    must settle without a halt to the exact restored surface and the expected
    `rollback_result`.
    """
    project = ProjectRoot()
    if name in {"create-done-pending", "create-done-pending-drift"}:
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
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        b_live = (
            ObservedFile(_EXTERNAL_FILE, EntryIdentity())
            if name == "create-done-pending-drift"
            else OBSERVED_ABSENT
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", ObservedFile(F, EntryIdentity())),
                PersistentObservation("b.txt", b_live),
            ),
            scratch_observations=(
                ScratchObservation("e1", ScratchRole.STAGING, OBSERVED_ABSENT, None),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return (
            snapshot,
            RollbackResult.EXTERNAL_DRIFT_PRESERVED
            if name == "create-done-pending-drift"
            else RollbackResult.RESTORED,
        )

    if name in {"replace-started-pending", "replace-done-pending"}:
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": F, "b.txt": ABSENT},
                final_surface={"a.txt": G, "b.txt": G},
                effects=(
                    ReplaceFile("e1", "a.txt", F, G),
                    CreateFileNoClobber("e2", "b.txt", G),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        started = name == "replace-started-pending"
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState(
                    "e1", JournalState.STARTED if started else JournalState.DONE
                ),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation(
                    "a.txt", ObservedFile(F if started else G, EntryIdentity())
                ),
                PersistentObservation("b.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation(
                    "e1",
                    ScratchRole.STAGING,
                    ObservedFile(G if started else F, EntryIdentity()),
                    FileBuildRelation.EXACT if started else None,
                ),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "delete-done-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": F, "b.txt": ABSENT},
                final_surface={"a.txt": ABSENT, "b.txt": G},
                effects=(
                    DeletePath("e1", "a.txt", F),
                    CreateFileNoClobber("e2", "b.txt", G),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.TOMBSTONE), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", OBSERVED_ABSENT),
                PersistentObservation("b.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation(
                    "e1",
                    ScratchRole.TOMBSTONE,
                    ObservedFile(F, EntryIdentity()),
                    None,
                ),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "move-done-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={
                    "src.txt": F,
                    "dst.txt": ABSENT,
                    "b.txt": ABSENT,
                },
                final_surface={"src.txt": ABSENT, "dst.txt": F, "b.txt": G},
                effects=(
                    MoveNoClobber("e1", "src.txt", "dst.txt", F),
                    CreateFileNoClobber("e2", "b.txt", G),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("src.txt"), project),
                TopologyParent(PersistentNode("dst.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.ANCHOR), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        moved = ObservedFile(F, EntryIdentity())
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("src.txt", OBSERVED_ABSENT),
                PersistentObservation("dst.txt", moved),
                PersistentObservation("b.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation("e1", ScratchRole.ANCHOR, moved, None),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "mkdir-done-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"dir": ABSENT, "dir/child.txt": ABSENT},
                final_surface={"dir": D, "dir/child.txt": F},
                effects=(
                    CreateDirectory("e1", "dir", D),
                    CreateFileNoClobber("e2", "dir/child.txt", F),
                ),
                dependencies=(("e1", "e2"),),
            )
        )
        work = WorkRoot()
        dir_node = PersistentNode("dir")
        topology = RecoveryTopology(
            parents=(
                TopologyParent(work, project),
                TopologyParent(dir_node, project),
                TopologyParent(ScratchNode("e1", ScratchRole.WORK), work),
                TopologyParent(PersistentNode("dir/child.txt"), dir_node),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), dir_node),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation(
                    "dir", ObservedDirectory(D, EntryIdentity(), False)
                ),
                PersistentObservation("dir/child.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation("e1", ScratchRole.WORK, OBSERVED_ABSENT, None),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "three-effect-done-done-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": F, "b.txt": F, "c.txt": ABSENT},
                final_surface={"a.txt": G, "b.txt": ABSENT, "c.txt": G},
                effects=(
                    ReplaceFile("e1", "a.txt", F, G),
                    DeletePath("e2", "b.txt", F),
                    CreateFileNoClobber("e3", "c.txt", G),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(PersistentNode("c.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.TOMBSTONE), project),
                TopologyParent(ScratchNode("e3", ScratchRole.STAGING), project),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.DONE),
                EffectJournalState("e3", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", ObservedFile(G, EntryIdentity())),
                PersistentObservation("b.txt", OBSERVED_ABSENT),
                PersistentObservation("c.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation(
                    "e1", ScratchRole.STAGING, ObservedFile(F, EntryIdentity()), None
                ),
                ScratchObservation(
                    "e2", ScratchRole.TOMBSTONE, ObservedFile(F, EntryIdentity()), None
                ),
                ScratchObservation("e3", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "three-effect-done-pending-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": ABSENT, "b.txt": ABSENT, "c.txt": ABSENT},
                final_surface={"a.txt": F, "b.txt": G, "c.txt": F},
                effects=(
                    CreateFileNoClobber("e1", "a.txt", F),
                    CreateFileNoClobber("e2", "b.txt", G),
                    CreateFileNoClobber("e3", "c.txt", F),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(PersistentNode("c.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e3", ScratchRole.STAGING), project),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.PENDING),
                EffectJournalState("e3", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", ObservedFile(F, EntryIdentity())),
                PersistentObservation("b.txt", OBSERVED_ABSENT),
                PersistentObservation("c.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation("e1", ScratchRole.STAGING, OBSERVED_ABSENT, None),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
                ScratchObservation("e3", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name in {"same-path-started-pending", "same-path-done-pending"}:
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": F},
                final_surface={"a.txt": _THIRD_FILE},
                effects=(
                    ReplaceFile("e1", "a.txt", F, G),
                    ReplaceFile("e2", "a.txt", G, _THIRD_FILE),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        started = name == "same-path-started-pending"
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState(
                    "e1", JournalState.STARTED if started else JournalState.DONE
                ),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation(
                    "a.txt", ObservedFile(F if started else G, EntryIdentity())
                ),
            ),
            scratch_observations=(
                ScratchObservation(
                    "e1",
                    ScratchRole.STAGING,
                    OBSERVED_ABSENT if started else ObservedFile(F, EntryIdentity()),
                    None,
                ),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "same-path-three-effect-done-done-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": F, "b.txt": ABSENT},
                final_surface={"a.txt": _THIRD_FILE, "b.txt": G},
                effects=(
                    ReplaceFile("e1", "a.txt", F, G),
                    CreateFileNoClobber("e2", "b.txt", G),
                    ReplaceFile("e3", "a.txt", G, _THIRD_FILE),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(PersistentNode("b.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e3", ScratchRole.STAGING), project),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.DONE),
                EffectJournalState("e2", JournalState.DONE),
                EffectJournalState("e3", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", ObservedFile(G, EntryIdentity())),
                PersistentObservation("b.txt", ObservedFile(G, EntryIdentity())),
            ),
            scratch_observations=(
                ScratchObservation(
                    "e1", ScratchRole.STAGING, ObservedFile(F, EntryIdentity()), None
                ),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
                ScratchObservation("e3", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    if name == "same-path-create-started-pending":
        compiled = compile_spec(
            build_spec(
                consumer_tag="cnsmr",
                intent_digest=DIGEST,
                initial_surface={"a.txt": ABSENT},
                final_surface={"a.txt": G},
                effects=(
                    CreateFileNoClobber("e1", "a.txt", F),
                    ReplaceFile("e2", "a.txt", F, G),
                ),
            )
        )
        topology = RecoveryTopology(
            parents=(
                TopologyParent(PersistentNode("a.txt"), project),
                TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
                TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
            )
        )
        snapshot = build_recovery_snapshot(
            compiled=compiled,
            topology=topology,
            transaction_state=TransactionState.APPLYING,
            commit_decision=CommitDecision.UNCOMMITTED,
            rollback_result=None,
            halt_diagnostic=None,
            active=True,
            journals=(
                EffectJournalState("e1", JournalState.STARTED),
                EffectJournalState("e2", JournalState.PENDING),
            ),
            persistent_observations=(
                PersistentObservation("a.txt", OBSERVED_ABSENT),
            ),
            scratch_observations=(
                ScratchObservation("e1", ScratchRole.STAGING, OBSERVED_ABSENT, None),
                ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
            ),
        )
        return snapshot, RollbackResult.RESTORED

    raise AssertionError(f"unknown pending-tail case: {name}")


@pytest.mark.parametrize(
    "case_name",
    [
        "create-done-pending",
        "create-done-pending-drift",
        "replace-started-pending",
        "replace-done-pending",
        "delete-done-pending",
        "move-done-pending",
        "mkdir-done-pending",
        "three-effect-done-done-pending",
        "three-effect-done-pending-pending",
        "same-path-started-pending",
        "same-path-done-pending",
        "same-path-three-effect-done-done-pending",
        "same-path-create-started-pending",
    ],
)
def test_every_prefix_of_pending_tail_rollback_reclassifies_without_halting(
    case_name,
):
    source, expected_rollback_result = _pending_tail_case(case_name)
    plan = classify_recovery(source)
    assert type(plan) is ActionPlan
    expected_terminal = apply_recovery_plan(source, plan)
    assert expected_terminal.transaction_state is TransactionState.ROLLED_BACK
    assert expected_terminal.rollback_result is expected_rollback_result
    assert not expected_terminal.active

    saw_undo_before_pending = False
    for completed in range(len(plan.steps) + 1):
        prefix = reduce_recovery_plan_prefix(source, plan, completed)
        journal_states = tuple(journal.state for journal in prefix.journals)
        if any(
            left is JournalState.UNDO_STARTED and right is JournalState.PENDING
            for left, right in pairwise(journal_states)
        ):
            saw_undo_before_pending = True

        resumed = classify_recovery(prefix)
        expected_plan_type = (
            NoRecoveryPlan if completed == len(plan.steps) else ActionPlan
        )
        assert type(resumed) is expected_plan_type, (
            f"{case_name} prefix {completed} ({prefix.transaction_state.value}, "
            f"{tuple(s.value for s in journal_states)}): got {resumed}"
        )

        terminal = apply_recovery_plan(prefix, resumed)
        assert terminal.transaction_state is TransactionState.ROLLED_BACK
        assert not terminal.active
        assert (
            terminal.persistent_observations
            == expected_terminal.persistent_observations
        )
        assert (
            terminal.scratch_observations == expected_terminal.scratch_observations
        )
        assert terminal.rollback_result is expected_rollback_result

    assert saw_undo_before_pending, (
        f"{case_name} never visited UNDO_STARTED directly before PENDING"
    )


def test_same_path_preservation_with_pending_tail():
    project = ProjectRoot()
    compiled = compile_spec(
        build_spec(
            consumer_tag="cnsmr",
            intent_digest=DIGEST,
            initial_surface={"a.txt": F},
            final_surface={"a.txt": _THIRD_FILE},
            effects=(
                ReplaceFile("e1", "a.txt", F, G),
                ReplaceFile("e2", "a.txt", G, _THIRD_FILE),
            ),
        )
    )
    topology = RecoveryTopology(
        parents=(
            TopologyParent(PersistentNode("a.txt"), project),
            TopologyParent(ScratchNode("e1", ScratchRole.STAGING), project),
            TopologyParent(ScratchNode("e2", ScratchRole.STAGING), project),
        )
    )
    external_entry = ObservedFile(_EXTERNAL_FILE, EntryIdentity())
    source = build_recovery_snapshot(
        compiled=compiled,
        topology=topology,
        transaction_state=TransactionState.APPLYING,
        commit_decision=CommitDecision.UNCOMMITTED,
        rollback_result=None,
        halt_diagnostic=None,
        active=True,
        journals=(
            EffectJournalState("e1", JournalState.STARTED),
            EffectJournalState("e2", JournalState.PENDING),
        ),
        persistent_observations=(
            PersistentObservation("a.txt", ObservedFile(G, EntryIdentity())),
        ),
        scratch_observations=(
            ScratchObservation("e1", ScratchRole.STAGING, external_entry, None),
            ScratchObservation("e2", ScratchRole.STAGING, OBSERVED_ABSENT, None),
        ),
    )
    _check_preservation_cuts(
        source, (PersistentObservation("a.txt", external_entry),),
        (JournalState.PRESERVED, JournalState.PENDING),
    )


def _check_preservation_cuts(source, expected_live, expected_journals):
    plan = classify_recovery(source)
    assert type(plan) is ActionPlan
    assert plan.disposition is PlanDisposition.ROLL_BACK_REFUSED
    expected = apply_recovery_plan(source, plan)
    assert expected.transaction_state is TransactionState.ROLLED_BACK
    assert expected.rollback_result is RollbackResult.EXTERNAL_DRIFT_PRESERVED
    assert not expected.active
    assert expected.persistent_observations == expected_live
    assert all(item.entry == OBSERVED_ABSENT for item in expected.scratch_observations)
    for first in range(len(plan.steps) + 1):
        prefix = reduce_recovery_plan_prefix(source, plan, first)
        resumed = classify_recovery(prefix)
        if first == len(plan.steps):
            assert type(resumed) is NoRecoveryPlan
            assert apply_recovery_plan(prefix, resumed) == expected
            continue
        assert type(resumed) is ActionPlan, (first, prefix.journals)
        if first == len(plan.steps) - 1:
            assert resumed.steps == (DetachActive(),)
        for second in range(len(resumed.steps) + 1):
            cut = reduce_recovery_plan_prefix(prefix, resumed, second)
            if cut.transaction_state is not TransactionState.ROLLED_BACK:
                assert cut.rollback_result is None
            last = classify_recovery(cut)
            assert type(last) is not HaltPlan, (first, second, cut.journals)
            terminal = apply_recovery_plan(cut, last)
            assert terminal == expected
            fixed = classify_recovery(terminal)
            assert type(fixed) is NoRecoveryPlan
            assert apply_recovery_plan(terminal, fixed) == terminal
    assert tuple(j.state for j in expected.journals) == expected_journals
    return plan


@pytest.mark.parametrize("case", [
    "replacement", "directory", "directory-undo", "directory-scaffold",
    "move", "move-undo", "file", "partial", "external", "external-absent",
])
def test_preservation_survives_every_second_cut(case):
    from tests.fixtures.core.recovery import recovery_support as support

    origin = JournalState.UNDO_STARTED if case.endswith("-undo") else JournalState.STARTED
    if case == "replacement":
        source, _ = support.make_replace_case("post", "external", origin)
        live = (PersistentObservation("a.txt", source.scratch_observations[0].entry),)
    elif case.startswith("directory"):
        work = "scaffold" if case.endswith("scaffold") else "post"
        target = "external" if case.endswith("scaffold") else "post"
        source, _ = support.make_directory_case(target, work, "different", False, origin)
        live = source.persistent_observations
    elif case.startswith("move"):
        source, _ = support.make_move_case("pre", "external", "pre", "source_anchor_same", origin)
        live = source.persistent_observations
    else:
        staging = {"partial": "prefix", "external-absent": "absent"}.get(case, "post")
        target = "external" if case.startswith("external") else "post"
        source, _ = support.make_create_file_case(target, staging, origin)
        live = source.persistent_observations
    plan = _check_preservation_cuts(source, live, (JournalState.PRESERVED,))
    steps = [s for s in plan.steps if type(s) is not TransitionTransactionState]
    assert steps[0] == TransitionEffectState("e1", origin, JournalState.PRESERVING)
    assert steps[-2] == TransitionEffectState("e1", JournalState.PRESERVING, JournalState.PRESERVED)
    assert sum(type(s) is PreserveExternal for s in steps) == 1


def _mixed_preservation(last, *, move=False):
    stage = ScratchRole.STAGING
    tail = ScratchRole.ANCHOR if move else stage
    project = ProjectRoot()
    h = _THIRD_FILE
    compiled = compile_spec(build_spec(
        consumer_tag="cnsmr", intent_digest=DIGEST,
        initial_surface={"x": F, "y": ABSENT},
        final_surface={"x": ABSENT, "y": h} if move else {"x": h, "y": G},
        effects=(
            ReplaceFile("e1", "x", F, G),
            ReplaceFile("e2", "x", G, h),
            MoveNoClobber("e3", "x", "y", h) if move else CreateFileNoClobber("e3", "y", G),
        ),
    ))
    x = ObservedFile(h, EntryIdentity())
    y = ObservedFile(_EXTERNAL_FILE, EntryIdentity())
    original = ObservedFile(F, EntryIdentity())
    topology = RecoveryTopology(parents=tuple(
        TopologyParent(node, project) for node in (
            PersistentNode("x"), PersistentNode("y"), ScratchNode("e1", stage),
            ScratchNode("e2", stage), ScratchNode("e3", tail),
        )
    ))
    source = build_recovery_snapshot(
        compiled=compiled, topology=topology, transaction_state=TransactionState.APPLYING,
        commit_decision=CommitDecision.UNCOMMITTED, rollback_result=None, halt_diagnostic=None,
        active=True,
        journals=(
            EffectJournalState("e1", JournalState.DONE),
            EffectJournalState("e2", JournalState.DONE),
            EffectJournalState("e3", last),
        ),
        persistent_observations=(PersistentObservation("x", x), PersistentObservation("y", y)),
        scratch_observations=(
            ScratchObservation("e1", stage, original, None),
            ScratchObservation("e2", stage, ObservedFile(G, EntryIdentity()), None),
            ScratchObservation("e3", tail, x if move else OBSERVED_ABSENT, None),
        ),
    )
    return source, (PersistentObservation("x", original), PersistentObservation("y", y))


@pytest.mark.parametrize("last,move", [
    (JournalState.PENDING, False), (JournalState.STARTED, False), (JournalState.STARTED, True),
])
def test_preservation_with_repeated_paths_and_shared_move_source(last, move):
    source, live = _mixed_preservation(last, move=move)
    tail = JournalState.PENDING if last is JournalState.PENDING else JournalState.PRESERVED
    plan = _check_preservation_cuts(source, live, (JournalState.UNDONE, JournalState.UNDONE, tail))
    if last is JournalState.PENDING:
        assert not any(type(s) is TransitionEffectState and s.effect_id == "e3" for s in plan.steps)
    assert any(type(s) is TransformEffectTuple and s.effect_id == "e1" for s in plan.steps)


@pytest.mark.parametrize("completed", [False, True])
def test_preservation_rejects_an_earlier_transform_of_protected_path(monkeypatch, completed):
    from dataclasses import replace

    from atoms.core.recovery import HaltReason

    source, _ = _mixed_preservation(JournalState.STARTED, move=True)
    if completed:
        plan = classify_recovery(source)
        assert type(plan) is ActionPlan
        end = next(i for i, step in enumerate(plan.steps, 1)
                   if type(step) is TransitionEffectState and step.to_state is JournalState.PRESERVED)
        source = reduce_recovery_plan_prefix(source, plan, end)
    real = classifier_module.classify_effect

    def propose_overlap(snapshot, index, frontiers):
        # Model a later refusal protecting x too. The earlier exchange must never run.
        decision = real(snapshot, index, frontiers)
        if index != 2:
            return decision
        return replace(decision, steps=tuple(
            PreserveExternal((PersistentNode("x"),)) if type(step) is PreserveExternal else step
            for step in decision.steps
        ))

    monkeypatch.setattr(classifier_module, "classify_effect", propose_overlap)
    rejected = classify_recovery(source)
    assert type(rejected) is HaltPlan
    assert rejected.diagnostic.reason is HaltReason.EFFECT_TUPLE_UNATTRIBUTABLE
    assert rejected.diagnostic.effect_id == "e2"
    assert len(rejected.steps) == 1 and type(rejected.steps[0]) is TransitionTransactionState


@pytest.mark.parametrize("journal", [JournalState.PRESERVING, JournalState.PRESERVED])
def test_preservation_cannot_authorize_hostile_evidence(journal):
    from atoms.core.recovery import HaltReason
    from tests.fixtures.core.recovery import recovery_support as support

    cases = [
        support.make_create_file_case("absent", "post", journal),
        support.make_create_file_case("post", "diverged", journal),
        support.make_replace_case("post", "pre", journal),
        support.make_replace_case("pre", "absent", journal),
        support.make_move_case("pre", "external", "pre", "different", journal),
        support.make_move_case("external", "external", "absent", None, journal),
        support.make_directory_case("post", "post", "same", False, journal),
        support.make_directory_case("absent", "post", None, False, journal),
        support.make_directory_case("post", "hostile", "different", False, journal),
    ]
    if journal is JournalState.PRESERVED:
        cases.extend([
            support.make_create_file_case("post", "post", journal),
            support.make_replace_case("external", "post", journal),
            support.make_move_case("pre", "external", "pre", "source_anchor_same", journal),
            support.make_directory_case("post", "post", "different", False, journal),
        ])
    for source, _ in cases:
        plan = classify_recovery(source)
        assert type(plan) is HaltPlan, source
        assert plan.diagnostic.reason is HaltReason.EFFECT_TUPLE_UNATTRIBUTABLE
        halted = apply_recovery_plan(source, plan)
        assert halted.persistent_observations == source.persistent_observations
        assert halted.scratch_observations == source.scratch_observations
        assert classify_recovery(halted).steps == ()


def test_preservation_requires_empty_work():
    from atoms.core.recovery import HaltReason
    from tests.fixtures.core.recovery.recovery_support import make_directory_case

    source, _ = make_directory_case("post", "post", "different", True, JournalState.PRESERVING)
    plan = classify_recovery(source)
    assert type(plan) is HaltPlan
    assert plan.diagnostic.reason is HaltReason.DIRECTORY_NOT_EMPTY


def test_preservation_keeps_unmarked_matching_creation_on_ordinary_undo():
    from tests.fixtures.core.recovery import recovery_support as support

    for journal in (JournalState.STARTED, JournalState.UNDO_STARTED):
        for source, _ in (
            support.make_create_file_case("post", "absent", journal),
            support.make_directory_case("post", "absent", None, False, journal),
        ):
            terminal = apply_recovery_plan(source, classify_recovery(source))
            assert terminal.persistent_observations[0].entry == OBSERVED_ABSENT
            assert terminal.journals[0].state is JournalState.UNDONE
            assert terminal.rollback_result is RollbackResult.RESTORED


def test_preservation_does_not_excuse_unrelated_undone_drift():
    from atoms.core.recovery import HaltReason
    from atoms.core.recovery.reducer import _rebuild

    source, _ = _mixed_preservation(JournalState.STARTED)
    plan = classify_recovery(source)
    assert type(plan) is ActionPlan
    prefix = reduce_recovery_plan_prefix(source, plan, len(plan.steps) - 2)
    assert prefix.journals[1].state is JournalState.UNDONE
    drifted = _rebuild(prefix, persistent=(
        PersistentObservation("x", ObservedFile(G, EntryIdentity())),
        prefix.persistent_observations[1],
    ))
    halt = classify_recovery(drifted)
    assert type(halt) is HaltPlan
    assert halt.diagnostic.reason is HaltReason.EFFECT_TUPLE_UNATTRIBUTABLE


def test_preservation_detects_a_change_of_identity_at_equal_state():
    from dataclasses import replace

    from atoms.core.recovery.journal import reconstruct_frontiers
    from tests.fixtures.core.recovery.recovery_support import make_replace_case

    source, _ = make_replace_case("post", "pre", JournalState.DONE)
    proposal = classify_effect(source, 0, reconstruct_frontiers(source))
    transform = proposal.steps[0]
    assert type(transform) is TransformEffectTuple
    after = replace(transform.result_after, persistent=(
        PersistentObservation("a.txt", ObservedFile(G, EntryIdentity())),
    ))
    decision = replace(proposal, steps=(replace(transform, result_after=after), *proposal.steps[1:]))
    assert classifier_module._changes_protected_entry(decision, {"a.txt"})
