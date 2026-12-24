"""Builders shared by every coordinator tier.

Plain functions, not fixtures: the fixture-registry guard requires every fixture to live
in `tests/conftest.py`, and these are values a test constructs rather than resources a
test needs torn down.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import cast

from atoms.coordinator.lease import Lease
from atoms.core.canonical import canonical_json
from atoms.core.compiler import CompiledSpec, compile_spec
from atoms.core.effects import (
    CreateDirectory,
    CreateFileNoClobber,
    DeletePath,
    MoveNoClobber,
    ReplaceFile,
)
from atoms.core.fingerprint import ABSENT, DirectoryState, FileState
from atoms.core.recovery import (
    OBSERVED_ABSENT,
    CommitDecision,
    EffectJournalState,
    EntryIdentity,
    FileBuildRelation,
    JournalState,
    ObservedEntry,
    ObservedFile,
    PersistentNode,
    PersistentObservation,
    ProjectRoot,
    RecoverySnapshot,
    RecoveryTopology,
    ScratchNode,
    ScratchObservation,
    ScratchRole,
    TopologyParent,
    TransactionState,
    build_recovery_snapshot,
    classify_recovery,
)
from atoms.core.recovery.plan import ActionPlan, HaltPlan, RecoveryPlan
from atoms.core.spec import TransactionSpec, build_spec
from atoms.fs.approval import ProjectApprovedSpec
from atoms.store.blobs import StagedBlob
from atoms.store.workspace import Workspace
from tests.fixtures.store.store_support import digest_of, file_state, registration_digest, stage

AFTER = b"after"
BEFORE = b"before"
PRE = file_state(BEFORE)
POST = file_state(AFTER)
DIRECTORY_POST = DirectoryState(mode=0o755)


def make_child_directory(lease: Lease, name: str = "d") -> None:
    """Create one directory in project space, tolerating an existing one.

    `compiled_for` declares `d/f.txt`, whose parent must already exist for path resolution and project approval to
    approve it as an `ApprovedExistingDirectory` -- the branch of the specification that has an
    identity to compare against.
    """
    try:
        os.mkdir(name, dir_fd=lease._binding.project_root_fd)
    except FileExistsError:
        pass


def file_spec() -> TransactionSpec:
    """One `CreateFileNoClobber` under an existing directory.

    Measured shape: parent node `TopologyDirectory(node_id=0)`, scratch leaf
    `.#~<txid>.e1.staging`, `work_base` None.
    """
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "1" * 64,
        initial_surface={"d/f.txt": ABSENT},
        final_surface={"d/f.txt": POST},
        effects=[CreateFileNoClobber(effect_id="e1", path="d/f.txt", post=POST)],
    )


def directory_spec() -> TransactionSpec:
    """A created directory with a child, so all three the specification branches appear at once.

    Measured shape: `ApprovedExistingDirectory(ProjectRoot())`,
    `ApprovedPlannedDirectory(PersistentNode('d'))`,
    `ApprovedPlannedDirectory(WorkRoot())`, and a populated `work_base`.
    """
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "2" * 64,
        initial_surface={"d": ABSENT, "d/f.txt": ABSENT},
        final_surface={"d": DIRECTORY_POST, "d/f.txt": POST},
        effects=[
            CreateDirectory(effect_id="e1", path="d", post=DIRECTORY_POST),
            CreateFileNoClobber(effect_id="e2", path="d/f.txt", post=POST),
        ],
    )


def nested_directory_spec() -> TransactionSpec:
    """Two DIRECTLY NESTED planned directories, then files beneath the inner one.

    The corpus-write shape of authority the specification: "data" and "data/records" are both
    absent when the transaction opens, so the initial descent can stop only at "data" --
    "data/records" has no parent descriptor to be looked up from until "data" exists.
    Its `WalkStop` can therefore only be born from the forward `CreateDirectory` that
    publishes "data", which is what the specification descendant-descriptor handoff requires.
    """
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "b" * 64,
        initial_surface={
            "data": ABSENT,
            "data/records": ABSENT,
            "data/records/one.txt": ABSENT,
            "data/records/two.txt": ABSENT,
            "index.txt": PRE,
        },
        final_surface={
            "data": DIRECTORY_POST,
            "data/records": DIRECTORY_POST,
            "data/records/one.txt": POST,
            "data/records/two.txt": POST,
            "index.txt": POST,
        },
        effects=[
            CreateDirectory(effect_id="e1", path="data", post=DIRECTORY_POST),
            CreateDirectory(effect_id="e2", path="data/records", post=DIRECTORY_POST),
            CreateFileNoClobber(effect_id="e3", path="data/records/one.txt", post=POST),
            CreateFileNoClobber(effect_id="e4", path="data/records/two.txt", post=POST),
            ReplaceFile(effect_id="e5", path="index.txt", pre=PRE, post=POST),
        ],
    )


def deep_directory_spec() -> TransactionSpec:
    """Three planned directories in one chain: depth beyond two, so the handoff is general."""
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "c" * 64,
        initial_surface={
            "a": ABSENT,
            "a/b": ABSENT,
            "a/b/c": ABSENT,
            "a/b/c/f.txt": ABSENT,
        },
        final_surface={
            "a": DIRECTORY_POST,
            "a/b": DIRECTORY_POST,
            "a/b/c": DIRECTORY_POST,
            "a/b/c/f.txt": POST,
        },
        effects=[
            CreateDirectory(effect_id="e1", path="a", post=DIRECTORY_POST),
            CreateDirectory(effect_id="e2", path="a/b", post=DIRECTORY_POST),
            CreateDirectory(effect_id="e3", path="a/b/c", post=DIRECTORY_POST),
            CreateFileNoClobber(effect_id="e4", path="a/b/c/f.txt", post=POST),
        ],
    )


def replace_spec(post: FileState = POST, pre: FileState = PRE) -> TransactionSpec:
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "4" * 64,
        initial_surface={"d/f.txt": pre},
        final_surface={"d/f.txt": post},
        effects=[ReplaceFile(effect_id="e1", path="d/f.txt", pre=pre, post=post)],
    )


def delete_spec() -> TransactionSpec:
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "5" * 64,
        initial_surface={"d/f.txt": PRE},
        final_surface={"d/f.txt": ABSENT},
        effects=[DeletePath(effect_id="e1", path="d/f.txt", pre=PRE)],
    )


def move_spec() -> TransactionSpec:
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "6" * 64,
        initial_surface={"d/source.txt": PRE, "d/destination.txt": ABSENT},
        final_surface={"d/source.txt": ABSENT, "d/destination.txt": PRE},
        effects=[
            MoveNoClobber(
                effect_id="e1",
                source="d/source.txt",
                destination="d/destination.txt",
                source_pre=PRE,
            )
        ],
    )


def create_file_spec(post: FileState = POST) -> TransactionSpec:
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "7" * 64,
        initial_surface={"d/f.txt": ABSENT},
        final_surface={"d/f.txt": post},
        effects=[CreateFileNoClobber(effect_id="e1", path="d/f.txt", post=post)],
    )


def spec_digest(spec: TransactionSpec) -> str:
    """A short stable identity for a spec, for comparison across a process boundary.

    `canonical_json` is the same encoding the metadata store stores and re-verifies, so two specs share
    a digest exactly when the store would treat them as one. Hashed rather than sent
    whole so the child's JSON stays small and an assertion failure stays readable.
    """
    return hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest()


def compiled_for(lease: Lease) -> CompiledSpec:
    make_child_directory(lease)
    return compile_spec(file_spec())


def compiled_creating_a_directory(lease: Lease) -> CompiledSpec:
    """`d` must NOT exist: path resolution and project approval approves it as planned only while it is absent."""
    _ = lease
    return compile_spec(directory_spec())


def admission_for(lease: Lease) -> ProjectApprovedSpec:
    from atoms.coordinator.admission import admit

    return admit(lease, compiled_for(lease))


def stage_manifest(
    workspace: Workspace, contents: tuple[bytes, ...] = (AFTER,)
) -> tuple[StagedBlob, ...]:
    """Stage each content through the workspace and describe it for promotion.

    the metadata store's coherence barrier requires a `blob` row for every digest the record
    references, so a spec whose final surface names a file cannot be published without
    this.
    """
    manifest = []
    for index, content in enumerate(contents):
        name = f"blob-{index}"
        stage(workspace, name, content)
        manifest.append(
            StagedBlob(name=name, digest=digest_of(content), byte_len=len(content))
        )
    return tuple(manifest)


def prepared(lease: Lease) -> ProjectApprovedSpec:
    """An admitted, prepared, published transaction with its workspace released."""
    from atoms.coordinator.prepare import open_workspace, prepare_transaction

    approved = admission_for(lease)
    workspace = open_workspace(lease, approved)
    try:
        prepare_transaction(lease, approved, workspace, stage_manifest(workspace))
    finally:
        workspace.close()
    with lease._store.transaction() as txn:
        txn.set_registration_digest(approved.txid, registration_digest(approved.txid))
    return approved


def flattened_topology(approved: ProjectApprovedSpec) -> RecoveryTopology:
    """The proof's persistent and scratch nodes, re-parented at the project root."""
    project = ProjectRoot()
    return RecoveryTopology(
        parents=tuple(
            TopologyParent(node=edge.node, parent=project)
            for edge in approved.topology.parents
            if type(edge.node) in (PersistentNode, ScratchNode)
        )
    )


def snapshot_for(
    approved: ProjectApprovedSpec,
    *,
    state: TransactionState,
    journal: JournalState,
    live: ObservedEntry,
    staged: ObservedEntry,
    relation: FileBuildRelation | None = None,
    path: str = "d/f.txt",
    topology: RecoveryTopology | None = None,
) -> RecoverySnapshot:
    """Build a recovery snapshot over the proof's compiled spec and topology."""
    return build_recovery_snapshot(
        compiled=approved.compiled,
        topology=approved.topology if topology is None else topology,
        transaction_state=state,
        commit_decision=CommitDecision.UNCOMMITTED,
        rollback_result=None,
        halt_diagnostic=None,
        active=True,
        journals=(EffectJournalState("e1", journal),),
        persistent_observations=(PersistentObservation(path, live),),
        scratch_observations=(
            ScratchObservation("e1", ScratchRole.STAGING, staged, relation),
        ),
    )


def prepared_with(
    lease: Lease,
    *,
    state: TransactionState = TransactionState.PREPARED,
    journal: JournalState = JournalState.PENDING,
    live: ObservedEntry = OBSERVED_ABSENT,
    staged: ObservedEntry = OBSERVED_ABSENT,
    relation: FileBuildRelation | None = None,
) -> tuple[ProjectApprovedSpec, RecoveryPlan]:
    """Publish a record, align its durable state, and classify its recovery plan."""
    approved = prepared(lease)
    if state is not TransactionState.PREPARED or journal is not JournalState.PENDING:
        with lease._store.transaction() as txn:
            txn.set_transaction_state(approved.txid, state)
            txn.set_journal_state(approved.txid, "e1", journal)
    snapshot = snapshot_for(
        approved,
        state=state,
        journal=journal,
        live=live,
        staged=staged,
        relation=relation,
    )
    return approved, classify_recovery(snapshot)


def observed_file(content: bytes = AFTER) -> ObservedFile:
    return ObservedFile(file_state(content), EntryIdentity())


def other_file_spec() -> TransactionSpec:
    """A second spec over the same existing parent."""
    return build_spec(
        consumer_tag="test",
        intent_digest="sha256:" + "3" * 64,
        initial_surface={"d/g.txt": ABSENT},
        final_surface={"d/g.txt": POST},
        effects=[CreateFileNoClobber(effect_id="e1", path="d/g.txt", post=POST)],
    )


def reapproved_under(
    lease: Lease, txid: str, compiled: CompiledSpec
) -> ProjectApprovedSpec:
    """Approve a second compiled spec under an existing transaction's txid."""
    from atoms.fs.approval import ProjectContext, approve_for_project

    return approve_for_project(compiled, ProjectContext(lease._binding, txid))


def prepared_metadata_only(
    lease: Lease,
) -> tuple[ProjectApprovedSpec, ActionPlan]:
    """ActionPlan ROLL_BACK: two transitions, then DetachActive."""
    return cast(tuple[ProjectApprovedSpec, ActionPlan], prepared_with(lease))


def prepared_with_preserve_external(
    lease: Lease,
) -> tuple[ProjectApprovedSpec, ActionPlan]:
    """ActionPlan ROLL_BACK_REFUSED with PreserveExternal at index 1."""
    return cast(
        tuple[ProjectApprovedSpec, ActionPlan],
        prepared_with(lease, live=observed_file(b"someone else's bytes")),
    )


def prepared_with_halt(lease: Lease) -> tuple[ProjectApprovedSpec, HaltPlan]:
    """HaltPlan with one PREPARED-to-HALTED transition."""
    return cast(
        tuple[ProjectApprovedSpec, HaltPlan],
        prepared_with(lease, staged=observed_file()),
    )


def prepared_with_remove_scratch(
    lease: Lease,
) -> tuple[ProjectApprovedSpec, ActionPlan]:
    """ActionPlan whose first mutating step is RemoveScratch at index 2."""
    return cast(
        tuple[ProjectApprovedSpec, ActionPlan],
        prepared_with(
            lease,
            state=TransactionState.APPLYING,
            journal=JournalState.STARTED,
            staged=observed_file(),
            relation=FileBuildRelation.EXACT,
        ),
    )


def prepared_with_transform(
    lease: Lease,
) -> tuple[ProjectApprovedSpec, ActionPlan]:
    """ActionPlan whose first mutating step is TransformEffectTuple at index 2."""
    return cast(
        tuple[ProjectApprovedSpec, ActionPlan],
        prepared_with(
            lease,
            state=TransactionState.APPLYING,
            journal=JournalState.DONE,
            live=observed_file(),
        ),
    )


def create_the_planned_directory(lease: Lease, approved: ProjectApprovedSpec) -> None:
    """Make an ApprovedPlannedDirectory exist after its proof was issued."""
    _ = approved
    os.mkdir("d", dir_fd=lease._binding.project_root_fd)


def replace_the_parent_directory(lease: Lease, approved: ProjectApprovedSpec) -> None:
    """Give the approved scratch parent a new inode at the same path.

    Measured on the ext4 test volume: rmdir followed by mkdir returns the *same*
    `st_ino` every time, because the inode is freed and immediately reallocated. So the
    replacement is built beside `d` while `d` still holds its inode -- which forces a
    distinct one -- and then renamed over the emptied name. The spelling is identical
    either way; only the identity moves, which is precisely the drift the boundary contract names.
    """
    _ = approved
    root_fd = lease._binding.project_root_fd
    before = os.stat("d", dir_fd=root_fd).st_ino
    os.mkdir("d.replacement", dir_fd=root_fd)
    os.rmdir("d", dir_fd=root_fd)
    os.rename("d.replacement", "d", src_dir_fd=root_fd, dst_dir_fd=root_fd)
    assert os.stat("d", dir_fd=root_fd).st_ino != before, (
        "the replacement reused the original inode, so the test would pass vacuously"
    )


def project_state(project_root: str) -> dict[str, tuple[object, ...]]:
    """The project root and every path under it, with the state a mutation would move.

    Three things beyond kind/mode/content, each closing a hole the others leave open:

    * `st_dev` and `st_ino`, because a path replaced by an inode of identical kind,
      mode, and content is otherwise invisible. These are already how path resolution and project approval states path
      identity, so this is the project's own vocabulary rather than a new one.
    * the root itself, keyed `"."`, because nothing under it records a `chmod` on it --
      and against an empty root, nothing under it records anything at all.
    * `lstat` throughout, so a symlink is compared as a symlink rather than followed.

    Content is hashed rather than compared inline so a failure message stays readable.
    """
    state: dict[str, tuple[object, ...]] = {}

    def record(full: str) -> None:
        info = os.lstat(full)
        if stat.S_ISLNK(info.st_mode):
            payload: object = os.readlink(full)
        elif stat.S_ISDIR(info.st_mode):
            payload = None
        else:
            payload = hashlib.sha256(Path(full).read_bytes()).hexdigest()
        state[os.path.relpath(full, project_root)] = (
            stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode),
            info.st_dev,
            info.st_ino,
            info.st_size,
            payload,
        )

    record(project_root)
    for directory, directories, files in os.walk(project_root):
        directories.sort()
        for name in sorted(directories) + sorted(files):
            record(os.path.join(directory, name))
    return state


def occupy_the_scratch_leaf(lease: Lease, approved: ProjectApprovedSpec) -> str:
    """Create the file the proof's staging leaf names, and return its relative path."""
    scratch = next(
        entry for entry in approved.scratch if entry.role is ScratchRole.STAGING
    )
    relative = f"d/{scratch.leaf}"
    os.close(
        os.open(
            relative,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
            dir_fd=lease._binding.project_root_fd,
        )
    )
    return relative


def _enable_commands(ingredients, monkeypatch) -> None:
    from atoms.coordinator import root
    from atoms.fs.lock import acquire_project_lock
    from tests.fs_support import build_test_allowlist

    backend, project_root, metadata_root, storage = ingredients
    with acquire_project_lock(backend, metadata_root) as lock:
        allowlist = build_test_allowlist(lock, project_root, storage)
    monkeypatch.setattr(root, "CERTIFIED_ALLOWLIST", allowlist)


def _register(ingredients, payload, surface):
    from atoms.coordinator.commands import register_root

    backend, project_root, metadata_root, storage = ingredients
    return register_root(
        backend, project_root, metadata_root, storage, payload, surface
    )
