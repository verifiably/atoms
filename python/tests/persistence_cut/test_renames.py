"""The ext4 assumption applies to exact configurations and exact rename histories."""

from dataclasses import replace

import pytest

import atoms.persistence_cut as cuts
from atoms.core.errors import CapabilityUnavailable
from atoms.core.scratch import scratch_leaf
from atoms.fs.volume import CERTIFIED_ALLOWLIST, DurabilityAllowlist, StorageProfile
from atoms.persistence_cut.renames import Rename, choices
from atoms.persistence_cut.stages import decision_position, derive_stages
from atoms.persistence_cut.state import apply_survivors, durable_state
from atoms.persistence_cut.stream import Barrier, Commit, Mutation, Unit
from atoms.persistence_cut.sweep import SweepReport, with_accounting
from tests.persistence_cut.test_enumeration import _positions, _recorded, _stage, _unflushed_staging_file


def test_reviewed_domain_is_independent_of_allowlist_growth():
    for entry in CERTIFIED_ALLOWLIST.entries:
        cuts.require_ext4_jbd2(entry)
        config = entry.configuration
        for changed in (
            replace(config, backend_id="another"),
            replace(config, backend_revision="linux-5"),
            replace(config, kernel_identifier="future"),
            replace(config, filesystem_type="xfs"),
            replace(config, barrier_options=("async",)),
            replace(config, durability_features=()),
        ):
            future = DurabilityAllowlist(frozenset({replace(entry, configuration=changed)}))
            accepted = future.require_match(changed, entry.storage)
            with pytest.raises(CapabilityUnavailable):
                cuts.require_ext4_jbd2(accepted)
        with pytest.raises(CapabilityUnavailable):
            cuts.require_ext4_jbd2(replace(entry, storage=StorageProfile("unknown")))


PAIRED = cuts.CutPolicy(pre_record="boundary", rename_model="ext4-jbd2")


def _pointer_pair(recording):
    leaf = scratch_leaf(recording.txid, "pointer", "staging")
    return next(
        (index, event) for index, event in enumerate(recording.stream.events)
        if isinstance(event, Mutation) and len(event.units) == 2
        and any(unit.key[-1] == leaf for unit in event.units)
    )


def test_forward_pairs_have_all_three_worlds_and_reconcile(ext4_volume):
    prior = None
    for _ in range(2):
        recording = _recorded(ext4_volume, "known-halts")
        cells, counts = cuts.enumerate_cells(recording, policy=PAIRED)
        independent, original = cuts.enumerate_cells(recording, policy=cuts.CutPolicy(pre_record="boundary"))
        prepared = _stage(recording, "prepared").position
        assert counts.left_out == original.left_out
        assert [p for p in _positions(cells) if p.cut < prepared] == [
            p for p in _positions(independent) if p.cut < prepared
        ]
        ids = [p.identity for p in _positions(cells) if p.cut >= prepared]
        assert len(ids) == len(set(ids))
        if prior is not None:
            assert ids == prior
        prior = ids
        assert counts.rename_model == "ext4-jbd2"
        assert counts.positions_covered == len(_positions(cells)) == counts.cells + counts.deduped
        assert {row.stage for row in counts.rename_cuts} == {
            "file-0-started", "file-1-started", "file-2-started", "pointer-started",
        }
        for row in counts.rename_cuts:
            pair, = row.pairs
            assert (row.independent, row.removed, row.added, row.legal) == (4, 2, 1, 3)
            assert pair.predecessor == pair.scratch
            assert row.new_cells + row.deduped == 3 and not row.skips
        for effect_id, live, old, new in (("pointer", "current", b"seed", b"next"), ("file-1", "b.txt", None, b"beta")):
            stage = scratch_leaf(recording.txid, effect_id, "staging")
            worlds = set()
            for cell in cells:
                for pos in cell.positions:
                    identity = pos.identity
                    if pos.stage != effect_id + "-started" or identity is None or identity.offset != 5:
                        continue
                    tree = cell.state.tree
                    worlds.add((
                        tree.get("project/" + live, (None, None))[1],
                        tree.get("project/" + stage, (None, None))[1],
                        len(identity.survivors), identity.predecessors,
                    ))
            predecessor = (("entry", effect_id, "staging"),)
            assert worlds == {(old, None, 0, ()), (old, new, 0, predecessor), (new, old, 2, predecessor)}


def test_predecessor_precedes_pending_inode_changes(ext4_volume):
    rec = _recorded(ext4_volume, "known-halts", files={}, sabotage=_unflushed_staging_file())
    cells, counts = cuts.enumerate_cells(rec, policy=PAIRED)
    row, = [row for row in counts.rename_cuts if row.stage == "pointer-started"]
    assert (row.independent, row.removed, row.added, row.legal) == (16, 8, 4, 12)
    assert row.skips == {"orphan-object-state": 3}
    assert row.new_cells + row.deduped == 9
    assert sum(1 for p in _positions(cells) if p.identity and p.identity.stage == row.stage
               and p.identity.offset == row.offset and p.identity.predecessors) == 8
    for cell in cells:
        for pos in cell.positions:
            if pos.predecessors:
                state = apply_survivors(durable_state(rec.stream, pos.cut), rec.stream, pos.cut,
                                        pos.survivors, pos.predecessors)
                assert state == cell.state
    with pytest.raises(cuts.PendingCapExceeded):
        cuts.enumerate_cells(rec, policy=replace(PAIRED, pending_cap=3))


@pytest.mark.parametrize("fault", ["partial", "overlap", "parent", "token", "missing", "ambiguous", "half"])
def test_malformed_pair_is_refused_before_a_report(ext4_volume, fault):
    rec = _recorded(ext4_volume, "known-halts")
    events = rec.stream.events
    index, pair = _pointer_pair(rec)
    live, stage = pair.units
    if fault == "partial":
        events.insert(index + 1, Barrier(frozenset({live.key})))
    elif fault == "overlap":
        events.insert(index + 1, Mutation((live,)))
    elif fault == "parent":
        events[index] = Mutation((live, replace(stage, key=("entry", -1, stage.key[2]))))
    elif fault == "token":
        events[index] = Mutation((replace(live, object_token=stage.object_token), stage))
    elif fault == "half":
        events[index] = Mutation((live,))
    else:
        insert = next(i for i, e in enumerate(events) if isinstance(e, Mutation)
                      and any(u.key == stage.key and u.change == "insert" for u in e.units))
        events[insert] = Mutation(()) if fault == "missing" else events[insert]
        if fault == "ambiguous":
            events.insert(insert, events[insert])
    with pytest.raises(ValueError, match="rename"):
        cuts.enumerate_cells(rec, policy=PAIRED)


@pytest.mark.parametrize("fault", ["stage-half", "window", "alias", "double-parent"])
def test_rename_history_requires_both_endpoints_and_fresh_input(ext4_volume, fault):
    rec = _recorded(ext4_volume, "known-halts")
    events = rec.stream.events
    index, pair = _pointer_pair(rec)
    live, stage = pair.units
    if fault == "window":
        i = rec.stream.commit_index("pointer-started")
        events[i] = Commit("unknown", 0)
    elif fault == "stage-half":
        events[index] = Mutation((stage,))
    elif fault == "alias":
        key = ("entry", stage.key[1], "other")
        events.insert(index, Mutation((Unit(key, "insert", live.object_token),)))
    else:
        events[index] = Mutation(tuple(replace(u, key=("entry", -1, u.key[2])) for u in pair.units))
    with pytest.raises(ValueError, match="rename"):
        cuts.enumerate_cells(rec, policy=PAIRED)


def test_rename_product_is_disjoint_and_preserves_unrelated_keys(ext4_volume):
    rec = _recorded(ext4_volume, "known-halts")
    events = rec.stream.events
    index, pair = _pointer_pair(rec)
    live, stage = pair.units
    root = live.key[1]
    before = next(i for i, event in enumerate(events) if isinstance(event, Mutation)
                  and any(u.key == stage.key and u.change == "insert" for u in event.units))
    events.insert(index, Barrier(frozenset({stage.key})))
    assert before < index
    # A different parent's entry with the same spelling is unrelated.
    elsewhere = ("entry", rec.stream.roots["metadata"], stage.key[-1])
    events.insert(index + 2, Mutation((Unit(elsewhere, "insert", live.object_token),)))
    events.insert(index + 3, Barrier(frozenset({("entry", root, "irrelevant")})))
    stages = derive_stages(rec.stream, rec.txid)
    rec = replace(rec, stages=stages, decision_position=decision_position(stages))
    _, accounting = cuts.enumerate_cells(rec, policy=PAIRED)
    rows = [r for r in accounting.rename_cuts if r.stage == "pointer-started"]
    assert [r.legal for r in rows] == [2, 4, 4]
    assert all(r.added == 0 and r.pairs[0].predecessor is None for r in rows)
    subset = SweepReport(cells=1)
    assert subset.rename_model is None and not subset.rename_cuts
    with pytest.raises(ValueError, match="coverage"):
        with_accounting(subset, accounting)


def test_two_disjoint_rename_axes_keep_unrelated_move_independent():
    a, b, c, d, src, dst = (("entry", 2, name) for name in "abcdef")
    prior = (3, Unit(b, "insert", 7))
    pairs = (Rename(a, b, prior), Rename(c, d, None))
    found = {(frozenset(combo), earlier) for combo, earlier in choices((a, b, c, d, src, dst), range(7), pairs)}
    assert found == {
        (frozenset(first + second + move), earlier)
        for first, earlier in [((), ()), ((), (prior,)), ((a, b), (prior,))]
        for second in [(), (c, d)]
        for move in [(), (src,), (dst,), (src, dst)]
    }
    with pytest.raises(ValueError, match="rename"):
        list(choices((a, b, c), range(4), pairs))


@pytest.mark.parametrize("fault", ["none", "wrong-token", "insert", "live-inode"])
def test_unpublished_staging_cleanup_requires_its_own_inode(ext4_volume, fault):
    rec = _recorded(ext4_volume, "known-halts", files={})
    index, pair = _pointer_pair(rec)
    live, stage = pair.units
    events = rec.stream.events
    build = next(i for i, e in enumerate(events) if isinstance(e, Mutation)
                 and any(u.key == stage.key and u.change == "insert" for u in e.units))
    if fault == "live-inode":
        events[build:] = [Mutation((Unit(stage.key, "insert", stage.object_token),))]
    else:
        cleanup = Unit(stage.key, "insert" if fault == "insert" else "remove",
                       stage.object_token if fault == "wrong-token" else live.object_token)
        events[index:] = [Commit("rolling_back", 1), Commit("pointer-undo_started", 2), Mutation((cleanup,))]
    rec = replace(rec, stages=derive_stages(rec.stream, rec.txid), decision_position=None)
    if fault == "none":
        _, accounting = cuts.enumerate_cells(rec, policy=PAIRED)
        assert accounting.rename_cuts == ()
    else:
        with pytest.raises(ValueError, match="rename"):
            cuts.enumerate_cells(rec, policy=PAIRED)
