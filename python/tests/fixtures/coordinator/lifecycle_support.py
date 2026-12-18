"""Raw carrier fabrication for the lifecycle tiers.

Plain functions, not fixtures (the fixture registry lives in conftest.py).
These write metadata carriers with raw sqlite, deliberately outside every
engine path: the shapes under test are exactly the ones cooperative code
never commits — a pre-lifecycle v2 store, an operation row with no lifecycle
row — plus the exact v2 vintage the migration command accepts.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

from atoms.store.schema import APPLICATION_ID
from tests.fixtures.coordinator.coordinator_support import _enable_commands, _register

GENESIS = b"lifecycle genesis payload"


def _fabricate(metadata_root: str, statements: tuple[str, ...], version: int) -> Path:
    root = Path(metadata_root)
    root.mkdir(parents=True, exist_ok=True)
    database = root / "atoms.db"
    connection = sqlite3.connect(database, isolation_level=None)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        for statement in statements:
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {version}")
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    finally:
        connection.close()
    os.chmod(database, 0o600)
    return database


def fabricate_v2_store(metadata_root: str) -> Path:
    """An exact pre-lifecycle store: the frozen v2 catalog at user_version 2."""
    from atoms.store.schema import V2_SCHEMA_STATEMENTS

    return _fabricate(metadata_root, V2_SCHEMA_STATEMENTS, 2)


def fabricate_v3_store(metadata_root: str) -> Path:
    from atoms.store.schema import V3_SCHEMA_STATEMENTS

    return _fabricate(metadata_root, V3_SCHEMA_STATEMENTS, 3)


def fabricate_current_store(metadata_root: str) -> Path:
    """A bare current-version carrier with no lifecycle or operation row."""
    from atoms.store.schema import SCHEMA_STATEMENTS, SCHEMA_VERSION

    return _fabricate(metadata_root, SCHEMA_STATEMENTS, SCHEMA_VERSION)


def claim_operation_id(root: str) -> str:
    """The operation_id a durable root claim names, read with raw json."""
    import json

    payload = (Path(root) / ".#~root-claim").read_bytes()
    return json.loads(payload)["operation_id"]


def _seed_source(ingredients, monkeypatch) -> str:
    """A registered source with payload spanning the closed vocabulary.

    Returns the source's validated chain tip.
    """
    from atoms.coordinator.commands import append_intent as _intent
    from atoms.coordinator.commands import read_chain

    _enable_commands(ingredients, monkeypatch)
    backend, project_root, metadata_root, storage = ingredients
    root = Path(project_root)
    (root / "data").mkdir(mode=0o750)
    (root / "data" / "payload.bin").write_bytes(b"payload bytes")
    (root / "data" / "payload.bin").chmod(0o640)
    (root / "empty").mkdir(mode=0o700)
    (root / "link").symlink_to("data/payload.bin")
    _register(ingredients, GENESIS, ())
    _intent(backend, project_root, metadata_root, storage, b"seeded intent")
    return read_chain(backend, project_root, metadata_root, storage).tip


def _copy_targets(ingredients, tag: str) -> tuple[str, str]:
    """Fresh sibling destination root/metadata spellings on the same volume."""
    _backend, project_root, _metadata_root, _storage = ingredients
    parent = Path(project_root).parent
    return (
        str(parent / f"{Path(project_root).name}-{tag}-copy"),
        str(parent / f"{Path(project_root).name}-{tag}-copy-metadata"),
    )


def _replicate(ingredients, dest_root: str, dest_metadata: str):
    from atoms.coordinator.commands import replicate_root

    backend, project_root, metadata_root, storage = ingredients
    return replicate_root(
        backend, project_root, metadata_root, dest_root, dest_metadata, storage
    )


def _cut(monkeypatch, seam: str):
    """Cut one lifecycle seam; returns the exception type the cut raises."""
    from atoms.coordinator import lifecycle

    real = getattr(lifecycle, seam)

    class Cut(BaseException):
        pass

    def failing(*args, **kwargs):
        raise Cut(f"cut at {seam}")

    failing._cut_of = real
    monkeypatch.setattr(lifecycle, seam, failing)
    return Cut


def _uncut(monkeypatch, seam: str):
    from atoms.coordinator import lifecycle

    current = getattr(lifecycle, seam)
    monkeypatch.setattr(lifecycle, seam, current._cut_of)


def _grant(backend, root: str, metadata_root: str, storage) -> None:
    from atoms.coordinator.commands import grant_read_serviceability

    grant_read_serviceability(backend, root, metadata_root, storage)


def _cold_copy(ingredients, monkeypatch, tag: str) -> tuple[str, str]:
    """A completed replica whose carrier is then discarded: a validated,
    metadata-less cold root, the restore arrival shape."""
    dest_root, dest_metadata = _copy_targets(ingredients, tag)
    _replicate(ingredients, dest_root, dest_metadata)
    shutil.rmtree(dest_metadata)
    return dest_root, dest_metadata
