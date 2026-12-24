import tomllib
from pathlib import Path

import atoms.core

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def test_py_typed_marker_present_in_source_package():
    # Necessary-but-not-sufficient: proves the marker sits next to the package
    # source. That it actually ships in the built wheel is proven separately, by
    # building and inspecting the wheel (see the packaging-verification step).
    marker = Path(atoms.core.__file__).with_name("py.typed")
    assert marker.is_file(), "PEP 561 py.typed marker must sit in atoms.core"


def test_py_typed_marker_present_in_fs_package():
    import atoms.fs

    marker = Path(atoms.fs.__file__).with_name("py.typed")
    assert marker.is_file(), "PEP 561 py.typed marker must sit in atoms.fs"


def test_py_typed_marker_present_in_persistence_cut_package():
    import atoms.persistence_cut

    marker = Path(atoms.persistence_cut.__file__).with_name("py.typed")
    assert marker.is_file(), "PEP 561 py.typed marker must sit in atoms.persistence_cut"


def test_every_shipped_subpackage_is_declared_as_an_import_name():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["import-names"] == [
        "atoms.chain",
        "atoms.coordinator",
        "atoms.core",
        "atoms.fs",
        "atoms.persistence_cut",
        "atoms.store",
    ]


def test_the_persistence_cut_package_exports_the_approved_public_names():
    from atoms import persistence_cut

    assert persistence_cut.__all__ == [
        "CERTIFIED_EFFECT_KINDS",
        "Cell",
        "CutPolicy",
        "CutRoot",
        "KillPoint",
        "PendingCapExceeded",
        "Position",
        "PositionIdentity",
        "Recording",
        "RecordingRefused",
        "Stage",
        "SweepAccounting",
        "SweepReport",
        "Unobserved",
        "Workload",
        "Workspace",
        "WorkspaceRefused",
        "allocate_workspace",
        "arm_kill",
        "enumerate_cells",
        "halt_cause",
        "kill_points",
        "record",
        "require_ext4_jbd2",
        "sweep",
    ]
    missing = [name for name in persistence_cut.__all__ if not hasattr(persistence_cut, name)]
    assert missing == []


def test_the_coordinator_command_module_exports_the_approved_public_names():
    from atoms.chain import inspect as chain_inspect
    from atoms.chain.model import Entry as ChainEntry
    from atoms.coordinator import commands

    assert commands.__all__ == (
        "AbsentChain",
        "ChainDefect",
        "ChainInspection",
        "ChainView",
        "DefectKind",
        "DestinationOverride",
        "EnsureRefusal",
        "EnsureRefused",
        "Entry",
        "LifecycleState",
        "MalformedChain",
        "NotAttemptedReason",
        "PathObserved",
        "PathReadResult",
        "ReadNotAttempted",
        "ReadUnestablished",
        "RootOperationId",
        "RootOperationInvalid",
        "RootOperationMismatch",
        "SourceSnapshotMoved",
        "SourceSnapshotRefused",
        "TransactionOutcome",
        "UnestablishedReason",
        "WellFormedChain",
        "append_intent",
        "capture_states",
        "ensure_files",
        "fork_root",
        "grant_read_serviceability",
        "inspect_chain",
        "inspect_chain_detached",
        "migrate_root_to_lifecycle_v3",
        "migrate_root_to_store_v4",
        "read_chain",
        "read_lifecycle_state",
        "read_path_state",
        "read_pending_fork_genesis_payload",
        "read_pending_fork_operation",
        "read_preimage",
        "register_root",
        "replicate_root",
        "resume_fork_root",
        "run_transaction",
    )
    missing = [name for name in commands.__all__ if not hasattr(commands, name)]
    assert missing == []
    # `Entry` is promoted, not redeclared: the exported union IS the chain model's.
    assert commands.Entry is ChainEntry
    # So are the inspection arms: they are re-exported unchanged from the core, never
    # copied, narrowed, or wrapped. Adding a second spelling is how a vocabulary forks.
    for name in ("AbsentChain", "ChainDefect", "DefectKind", "MalformedChain", "WellFormedChain"):
        assert getattr(commands, name) is getattr(chain_inspect, name)
    # `PathState` is deliberately NOT re-exported: it stays `atoms.core.fingerprint`'s,
    # which is how this module's `Entry` re-export leaves the four entry arms behind too.
    assert "PathState" not in commands.__all__
