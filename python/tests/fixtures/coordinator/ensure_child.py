"""Fresh process for cutting ensure_files before and after backend calls."""

from __future__ import annotations

import json
import os
import sys
from contextlib import nullcontext
from typing import cast
from unittest.mock import patch

from atoms.coordinator import commands, root
from atoms.coordinator.commands import ensure_files
from atoms.fs.backend import Backend
from atoms.fs.linux import LinuxBackend
from atoms.fs.lock import acquire_project_lock
from tests.fixtures.coordinator.capture_support import DictPayloads, digest_of, state_of
from tests.fixtures.coordinator.coordinator_child import STORAGE
from tests.fs_support import KillingBackend, build_test_allowlist

FILES = (("a/b/one", b"first"), ("c/d/two", b"second"))
ITEMS = tuple((path, state_of(data)) for path, data in FILES)
PAYLOADS = DictPayloads({digest_of(data): data for _, data in FILES})


def main(project: str, metadata: str) -> None:
    config = json.loads(os.environ["ATOMS_ENSURE_CONFIG"])
    raw = LinuxBackend()
    with acquire_project_lock(raw, metadata) as probe:
        root.CERTIFIED_ALLOWLIST = build_test_allowlist(probe, project, STORAGE)
    ids = config.pop("ids", None)
    with nullcontext() if ids is None else patch.object(commands, "_new_txid", side_effect=ids):
        ensure_files(cast(Backend, KillingBackend(raw, **config)), project, metadata, STORAGE, ITEMS, PAYLOADS)


if __name__ == "__main__":
    main(*sys.argv[1:])
