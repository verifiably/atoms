"""Restart every prefix of a rollback, including cuts within one effect."""

from itertools import product

import pytest

from atoms.core.compiler import compile_spec
from atoms.core.effects import CreateFileNoClobber, ReplaceFile
from atoms.core.fingerprint import ABSENT
from atoms.core.recovery import (
    OBSERVED_ABSENT,
    ActionPlan,
    CommitDecision,
    EffectJournalState,
    EntryIdentity,
    FileBuildRelation,
    JournalState,
    NoRecoveryPlan,
    ObservedAbsent,
    ObservedDirectory,
    ObservedFile,
    ObservedSymlink,
    PersistentNode,
    PersistentObservation,
    ProjectRoot,
    RecoveryTopology,
    RollbackResult,
    ScratchNode,
    ScratchObservation,
    ScratchRole,
    TopologyParent,
    TransactionState,
    apply_recovery_plan,
    build_recovery_snapshot,
    classify_recovery,
    reduce_recovery_plan_prefix,
)
from atoms.core.spec import build_spec
from tests.support import DIGEST, EMPTY, F, G


def _restored_state(entry):
    if type(entry) is ObservedAbsent:
        return ABSENT
    assert isinstance(entry, (ObservedFile, ObservedSymlink, ObservedDirectory))
    return entry.state


def _assert_restarts(source):
    plan = classify_recovery(source)
    assert type(plan) is ActionPlan
    terminal = apply_recovery_plan(source, plan)
    assert terminal.transaction_state is TransactionState.ROLLED_BACK
    assert terminal.rollback_result is RollbackResult.RESTORED
    assert not terminal.active
    assert all(
        end.state is (JournalState.PENDING if start.state is JournalState.PENDING else JournalState.UNDONE)
        for start, end in zip(source.journals, terminal.journals, strict=True)
    )
    assert all(item.entry == OBSERVED_ABSENT for item in terminal.scratch_observations)
    assert {
        item.path: _restored_state(item.entry)
        for item in terminal.persistent_observations
    } == {item.path: item.state for item in source.compiled.spec.initial_surface}

    for cut in range(len(plan.steps) + 1):
        prefix = reduce_recovery_plan_prefix(source, plan, cut)
        resumed = classify_recovery(prefix)
        assert type(resumed) is (NoRecoveryPlan if cut == len(plan.steps) else ActionPlan), (
            cut, prefix.journals, resumed
        )
        assert apply_recovery_plan(prefix, resumed) == terminal, (cut, prefix.journals)


def _file_snapshot(paths, initial, posts, index, phase):
    """All effects before index have landed, all after it are pending."""
    final = dict(initial)
    live = dict(initial)
    effects = []
    journals = []
    scratch = []
    for i, (path, post) in enumerate(zip(paths, posts, strict=True)):
        eid = f"e{i}"
        pre = final[path]
        effects.append(
            CreateFileNoClobber(eid, path, post) if pre == ABSENT
            else ReplaceFile(eid, path, pre, post)
        )
        final[path] = post
        stage = OBSERVED_ABSENT
        relation = None
        step = "done" if i < index else "pending" if i > index else phase
        if step in {"done", "landed"}:
            live[path] = post
            if pre != ABSENT:
                stage = ObservedFile(pre, EntryIdentity())
                if step == "landed" and pre == post:
                    relation = FileBuildRelation.EXACT
        elif step in {"partial", "complete"}:
            stage = ObservedFile(EMPTY if step == "partial" else post, EntryIdentity())
            relation = FileBuildRelation.STRICT_PREFIX if step == "partial" else FileBuildRelation.EXACT
        journal = {"done": JournalState.DONE, "pending": JournalState.PENDING}.get(step, JournalState.STARTED)
        journals.append(EffectJournalState(eid, journal))
        scratch.append(ScratchObservation(eid, ScratchRole.STAGING, stage, relation))

    project = ProjectRoot()
    spec = build_spec(
        consumer_tag="test", intent_digest=DIGEST,
        initial_surface=initial, final_surface=final, effects=effects,
    )
    return build_recovery_snapshot(
        compiled=compile_spec(spec),
        topology=RecoveryTopology(parents=(
            *(TopologyParent(PersistentNode(path), project) for path in live),
            *(TopologyParent(ScratchNode(e.effect_id, ScratchRole.STAGING), project) for e in effects),
        )),
        transaction_state=TransactionState.APPLYING,
        commit_decision=CommitDecision.UNCOMMITTED,
        rollback_result=None,
        halt_diagnostic=None,
        active=True,
        journals=tuple(journals),
        persistent_observations=tuple(
            PersistentObservation(path, OBSERVED_ABSENT if state == ABSENT else ObservedFile(state, EntryIdentity()))
            for path, state in live.items()
        ),
        scratch_observations=tuple(scratch),
    )


@pytest.mark.parametrize("paths", ["a", "aa", "ab", "aaa", "aab", "aba", "abb", "abc"])
@pytest.mark.parametrize("phase", ["pending", "started", "partial", "complete", "landed", "done"])
def test_file_rollback_prefixes(paths, phase):
    """All path-sharing patterns through three effects, with and without no-op replacements."""
    for first, posts, index in product((ABSENT, F), product((F, G), repeat=len(paths)), range(len(paths))):
        source = _file_snapshot(paths, dict.fromkeys(paths, first), posts, index, phase)
        _assert_restarts(source)


def test_partial_staging_can_equal_the_preimage():
    _assert_restarts(_file_snapshot("a", {"a": EMPTY}, (G,), 0, "partial"))


def test_path_rollback_prefixes(delete_case, move_case, directory_case):
    """Include tombstones, each move repair, and both directory names."""
    for source, _ in (
        delete_case("pre", "absent", JournalState.STARTED),
        delete_case("absent", "pre", JournalState.DONE),
        delete_case("absent", "pre", JournalState.STARTED, symlink=True),
        move_case("pre", "absent", "absent", None),
        move_case("pre", "absent", "pre", "source_anchor_same"),
        move_case("absent", "pre", "pre", "destination_anchor_same", JournalState.DONE),
        move_case("pre", "pre", "pre", "all_same"),
        move_case("absent", "absent", "pre", None),
        directory_case("absent", "absent", None, False),
        directory_case("absent", "scaffold", None, False),
        directory_case("absent", "post", None, False),
        directory_case("post", "post", "same", False),
        directory_case("post", "absent", None, False, JournalState.DONE),
    ):
        _assert_restarts(source)
