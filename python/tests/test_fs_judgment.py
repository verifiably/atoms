"""Tier 1 — pure judgment over hand-built resolution tables."""

from __future__ import annotations

import pytest

from atoms.core.effects import (
    CreateDirectory,
    CreateFileNoClobber,
    DeletePath,
    MoveNoClobber,
)
from atoms.core.errors import ProjectApprovalRefused, ProtocolError
from atoms.core.fingerprint import DirectoryState, SymlinkState
from atoms.core.recovery import WorkRoot
from atoms.fs.judgment import (
    bind_scratch,
    require_ancestors_legal,
    require_endpoints_distinct,
)
from atoms.fs.resolve import EntryKind, FilesystemIdentity, PresentFrontier
from atoms.fs.topology import build_topology
from tests.conftest import truncate_to_eight
from tests.fs_support import (
    EXT4,
    WORK_CONSTRAINTS,
    compiled_for,
    file_state,
    resolved_prefix,
)

BLOCKING_FILE = PresentFrontier(
    identity=FilesystemIdentity(device=41, inode=77), kind=EntryKind.REGULAR_FILE, link_count=1
)
BLOCKING_SYMLINK = PresentFrontier(
    identity=FilesystemIdentity(device=41, inode=88), kind=EntryKind.SYMLINK, link_count=1
)


def test_a_fully_resolved_path_needs_no_ancestor_proof():
    compiled = compiled_for(CreateFileNoClobber("e1", "a/b/leaf", file_state()))
    prefixes = {"a/b/leaf": resolved_prefix("a/b/leaf", existing_depth=2)}
    resolved = build_topology(compiled, prefixes, EXT4, None)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_missing_ancestor_no_effect_creates_is_refused():
    compiled = compiled_for(CreateFileNoClobber("e1", "a/b/leaf", file_state()))
    prefixes = {"a/b/leaf": resolved_prefix("a/b/leaf", existing_depth=1)}
    resolved = build_topology(compiled, prefixes, EXT4, None)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "a/b" in str(caught.value)


def test_a_created_ancestor_ordered_before_its_descendant_is_admitted():
    compiled = compiled_for(
        CreateDirectory("mk", "a/b", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "a/b/leaf", file_state()),
    )
    prefixes = {
        "a/b": resolved_prefix("a/b", existing_depth=1),
        "a/b/leaf": resolved_prefix("a/b/leaf", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_planned_ancestor_over_its_parents_name_max_is_refused():
    wide = "x" * 256
    compiled = compiled_for(
        CreateDirectory("outer", "a", DirectoryState(mode=0o755)),
        CreateDirectory("inner", f"a/{wide}", DirectoryState(mode=0o755)),
        CreateFileNoClobber("put", f"a/{wide}/leaf", file_state()),
    )
    prefixes = {
        timeline.path: resolved_prefix(timeline.path, existing_depth=0)
        for timeline in compiled.timelines
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)

    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)

    assert "NAME_MAX" in str(caught.value)


def test_a_folding_ancestor_created_first_is_admitted(injected_equivalence):
    """Contract:  case, end to end through the two phases that decide it. the spec compiler admits
    the pair — its phase 4 key is the whole path, and `A` differs from `a/x` — so the
    resolved judgment is the only thing that can accept or refuse it."""
    injected_equivalence(str.casefold)
    compiled = compiled_for(
        CreateDirectory("mk", "A", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "a/x", file_state()),
    )
    prefixes = {
        "A": resolved_prefix("A", existing_depth=0),
        "a/x": resolved_prefix("a/x", existing_depth=0),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_the_same_pair_is_refused_under_exact_bytes():
    """Without the folding key `a` is a second directory that nothing creates. The pair
    proves the acceptance above is the equivalence function's doing."""
    compiled = compiled_for(
        CreateDirectory("mk", "A", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "a/x", file_state()),
    )
    prefixes = {
        "A": resolved_prefix("A", existing_depth=0),
        "a/x": resolved_prefix("a/x", existing_depth=0),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "no CreateDirectory effect creates" in str(caught.value)


def test_a_created_ancestor_ordered_after_its_descendant_is_refused(
    injected_equivalence,
):
    """the spec compiler phase 13 is lexical: it sees CreateDirectory("A") and an effect on "a/x" as
    unrelated paths and admits this. Under a folding parent they are one directory and
    the creation is too late. This is the only shape that reaches the ordering branch —
    under exact bytes the spec compiler's verdict and the resolved verdict provably agree,
    so a test that compiles cannot disagree with the spec compiler unless the key relation differs."""
    injected_equivalence(str.casefold)
    compiled = compiled_for(
        CreateFileNoClobber("e1", "a/x", file_state()),
        CreateDirectory("mk", "A", DirectoryState(mode=0o755)),
    )
    prefixes = {
        "a/x": resolved_prefix("a/x", existing_depth=0),
        "A": resolved_prefix("A", existing_depth=0),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "must precede" in str(caught.value)


def test_a_regular_file_ancestor_the_timeline_converts_is_admitted():
    compiled = compiled_for(
        DeletePath("rm", "p", file_state()),
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "p/q", file_state()),
    )
    prefixes = {
        "p": resolved_prefix("p", existing_depth=0, frontier=BLOCKING_FILE),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=BLOCKING_FILE),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_move_source_can_be_converted_from_a_file_to_a_directory():
    compiled = compiled_for(
        MoveNoClobber("mv", "p", "moved", file_state()),
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("put", "p/q", file_state()),
    )
    prefixes = {
        "moved": resolved_prefix("moved", existing_depth=0),
        "p": resolved_prefix("p", existing_depth=0, frontier=BLOCKING_FILE),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=BLOCKING_FILE),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)

    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_regular_file_ancestor_the_timeline_leaves_alone_is_refused():
    compiled = compiled_for(
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "p/q", file_state()),
    )
    prefixes = {
        "p": resolved_prefix("p", existing_depth=0, frontier=BLOCKING_FILE),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=BLOCKING_FILE),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "removes" in str(caught.value)


def test_a_symlink_ancestor_the_timeline_converts_is_admitted():
    """Criterion 9 names SYMLINK beside REGULAR_FILE, and the two reach _REMOVABLE_KINDS
    by different routes -- DeletePath.pre is `FileState | SymlinkState`, so a symlink is
    removable only because of the second arm."""
    compiled = compiled_for(
        DeletePath("rm", "p", SymlinkState(target="x", mode=0o777)),
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "p/q", file_state()),
    )
    prefixes = {
        "p": resolved_prefix("p", existing_depth=0, frontier=BLOCKING_SYMLINK),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=BLOCKING_SYMLINK),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_symlink_ancestor_the_timeline_leaves_alone_is_refused():
    compiled = compiled_for(
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "p/q", file_state()),
    )
    prefixes = {
        "p": resolved_prefix("p", existing_depth=0, frontier=BLOCKING_SYMLINK),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=BLOCKING_SYMLINK),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "removes" in str(caught.value)


def test_a_move_carries_no_path_attribute_and_is_still_judged():
    """MoveNoClobber has `source` and `destination` and no `path`. The creator scan must
    narrow the variant before reading one; the first draft did not, and every move raised
    AttributeError before any rule ran."""
    compiled = compiled_for(MoveNoClobber("mv", "src/a", "dst/b", file_state()))
    prefixes = {
        "src/a": resolved_prefix("src/a", existing_depth=1),
        "dst/b": resolved_prefix("dst/b", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_a_move_beneath_a_created_directory_is_ordered():
    compiled = compiled_for(
        CreateDirectory("mk", "dst", DirectoryState(mode=0o755)),
        MoveNoClobber("mv", "src/a", "dst/b", file_state()),
    )
    prefixes = {
        "dst": resolved_prefix("dst", existing_depth=0),
        "dst/b": resolved_prefix("dst/b", existing_depth=0),
        "src/a": resolved_prefix("src/a", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    require_ancestors_legal(compiled, prefixes, resolved)


def test_an_other_ancestor_is_refused_whatever_the_timeline_says():
    """No closed effect variant accepts an OTHER precondition — DeletePath.pre is a file
    or a symlink — so no admissible timeline can turn a socket into a directory."""
    compiled = compiled_for(
        CreateDirectory("mk", "p", DirectoryState(mode=0o755)),
        CreateFileNoClobber("e1", "p/q", file_state()),
    )
    blocked = PresentFrontier(
        identity=FilesystemIdentity(device=41, inode=77), kind=EntryKind.OTHER, link_count=1
    )
    prefixes = {
        "p": resolved_prefix("p", existing_depth=0, frontier=blocked),
        "p/q": resolved_prefix("p/q", existing_depth=0, frontier=blocked),
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_ancestors_legal(compiled, prefixes, resolved)
    assert "other" in str(caught.value)


def test_a_directory_frontier_with_a_remainder_is_a_protocol_error():
    """open_child_directory succeeds on a directory, so the walk would not have stopped.
    Asserted rather than assumed, because it is a claim about openat2 and not about this
    module."""
    compiled = compiled_for(CreateFileNoClobber("e1", "p/q", file_state()))
    blocked = resolved_prefix(
        "p/q",
        existing_depth=0,
        frontier=PresentFrontier(
            identity=FilesystemIdentity(device=41, inode=77), kind=EntryKind.DIRECTORY, link_count=2
        ),
    )
    prefixes = {"p/q": blocked}
    resolved = build_topology(compiled, prefixes, EXT4, None)
    with pytest.raises(ProtocolError):
        require_ancestors_legal(compiled, prefixes, resolved)


def test_distinct_leaves_in_one_parent_are_admitted():
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/one", file_state()),
        CreateFileNoClobber("e2", "d/two", file_state()),
    )
    prefixes = {
        "d/one": resolved_prefix("d/one", existing_depth=1),
        "d/two": resolved_prefix("d/two", existing_depth=1),
    }
    require_endpoints_distinct(build_topology(compiled, prefixes, EXT4, None))


def test_a_planned_leaf_over_its_parents_name_max_is_refused():
    wide = "x" * 256
    compiled = compiled_for(
        CreateDirectory("mk", "a", DirectoryState(mode=0o755)),
        CreateFileNoClobber("put", f"a/{wide}", file_state()),
    )
    prefixes = {
        timeline.path: resolved_prefix(timeline.path, existing_depth=0)
        for timeline in compiled.timelines
    }
    resolved = build_topology(compiled, prefixes, EXT4, WORK_CONSTRAINTS)

    with pytest.raises(ProjectApprovalRefused) as caught:
        require_endpoints_distinct(resolved)

    assert "NAME_MAX" in str(caught.value)


def test_two_paths_colliding_in_one_parent_are_refused(injected_equivalence):
    """Case folding cannot reach this check: two leaves fold in one parent only when
    their whole paths fold too, and the spec compiler phase 4 refuses that pair before approval runs.
    A truncating relation — a real filesystem equivalence class the spec compiler's key does not
    subsume — is what makes the check observable."""
    injected_equivalence(truncate_to_eight)
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/sharedprefix-one", file_state()),
        CreateFileNoClobber("e2", "d/sharedprefix-two", file_state()),
    )
    prefixes = {
        "d/sharedprefix-one": resolved_prefix(
            "d/sharedprefix-one", existing_depth=1
        ),
        "d/sharedprefix-two": resolved_prefix(
            "d/sharedprefix-two", existing_depth=1
        ),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    with pytest.raises(ProjectApprovalRefused) as caught:
        require_endpoints_distinct(resolved)
    assert "one entry" in str(caught.value)


def test_scratch_leaves_bind_to_their_effects_parent():
    compiled = compiled_for(CreateFileNoClobber("e1", "d/leaf", file_state()))
    prefixes = {"d/leaf": resolved_prefix("d/leaf", existing_depth=1)}
    resolved = build_topology(compiled, prefixes, EXT4, None)
    bound = bind_scratch(compiled, "tx01", resolved)

    assert len(bound) == 1
    assert bound[0].effect_id == "e1"
    assert bound[0].leaf == ".#~tx01.e1.staging"
    assert bound[0].parent_node == resolved.parent_of("d/leaf")


def test_a_work_scratch_leaf_binds_to_the_work_root():
    compiled = compiled_for(CreateDirectory("mk", "a", DirectoryState(mode=0o755)))
    prefixes = {"a": resolved_prefix("a", existing_depth=0)}
    resolved = build_topology(
        compiled,
        prefixes,
        EXT4,
        WORK_CONSTRAINTS,
    )
    bound = bind_scratch(compiled, "tx01", resolved)
    assert bound[0].parent_node == WorkRoot()
    assert bound[0].leaf == ".#~tx01.mk.work"


def test_a_scratch_leaf_over_its_parents_name_max_is_refused():
    compiled = compiled_for(CreateFileNoClobber("e1", "d/leaf", file_state()))
    prefixes = {
        "d/leaf": resolved_prefix("d/leaf", existing_depth=1, name_max=8)
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    with pytest.raises(ProjectApprovalRefused) as caught:
        bind_scratch(compiled, "tx01", resolved)
    assert "name limit" in str(caught.value)


def test_colliding_scratch_leaves_are_refused(injected_equivalence):
    """Effect IDs are exact-string and portability-key unique after the spec compiler phase 6, so under
    case folding no two scratch leaves can collide. Truncation can: every leaf shares the
    `.#~tx01.` prefix, so an eight-byte key collapses the whole set. Regeneration is
    explicitly not a remedy — an intrinsic collision recurs under every txid."""
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/one", file_state()),
        CreateFileNoClobber("e2", "d/two", file_state()),
    )
    prefixes = {
        "d/one": resolved_prefix("d/one", existing_depth=1),
        "d/two": resolved_prefix("d/two", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    injected_equivalence(truncate_to_eight)
    with pytest.raises(ProjectApprovalRefused) as caught:
        bind_scratch(compiled, "tx01", resolved)
    assert "not a remedy" in str(caught.value)


def test_every_endpoint_leaf_is_asked_about(injected_equivalence):
    """The positive bypass check. A call site that decides `one` against `two` without the
    helper leaves the corresponding name out of this list, and no behavioural assertion
    can see that under an identity key."""
    calls = injected_equivalence(lambda name: name)
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/one", file_state()),
        CreateFileNoClobber("e2", "d/two", file_state()),
    )
    prefixes = {
        "d/one": resolved_prefix("d/one", existing_depth=1),
        "d/two": resolved_prefix("d/two", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    calls.clear()
    require_endpoints_distinct(resolved)
    assert calls == ["one", "two"]


def test_every_scratch_leaf_is_asked_about(injected_equivalence):
    calls = injected_equivalence(lambda name: name)
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/one", file_state()),
        CreateFileNoClobber("e2", "d/two", file_state()),
    )
    prefixes = {
        "d/one": resolved_prefix("d/one", existing_depth=1),
        "d/two": resolved_prefix("d/two", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    calls.clear()
    bind_scratch(compiled, "tx01", resolved)
    assert calls == [".#~tx01.e1.staging", ".#~tx01.e2.staging"]


def test_distinct_scratch_leaves_survive_under_exact_bytes():
    compiled = compiled_for(
        CreateFileNoClobber("e1", "d/one", file_state()),
        CreateFileNoClobber("e2", "d/two", file_state()),
    )
    prefixes = {
        "d/one": resolved_prefix("d/one", existing_depth=1),
        "d/two": resolved_prefix("d/two", existing_depth=1),
    }
    resolved = build_topology(compiled, prefixes, EXT4, None)
    bound = bind_scratch(compiled, "tx01", resolved)
    assert len({entry.leaf for entry in bound}) == len(bound) == 2
