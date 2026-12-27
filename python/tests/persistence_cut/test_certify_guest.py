"""The certification guest's use of the persistence-cut model, run on this host.

The certify self-check patches `_recover_cell` out, and the function otherwise runs only
inside the QEMU guest, so without this test nothing would notice the guest losing the
reconstruction and judgment helpers it imports.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from atoms.core.errors import TransactionHalted
from atoms.core.scratch import CHAIN_LEAF
from atoms.persistence_cut.cells import Cell
from atoms.persistence_cut.rebuild import realign_durable_identities, reconstruct
from atoms.persistence_cut.sweep import enumerate_cells
from tests.persistence_cut import synthetic
from tools.certify import __main__ as cli
from tools.certify import guest, guest_init


def _rebuilt(cell: Cell, volume: Path) -> Path:
    """`cell` reconstructed where the guest looks for a replayed prefix's roots."""
    project, metadata = volume / "project", volume / "metadata"
    project.mkdir(parents=True)
    metadata.mkdir()
    reconstruct(cell.state, project, metadata)
    realign_durable_identities(project, metadata)
    return volume


def _remove_the_approved_directory(project: Path) -> None:
    shutil.rmtree(project / "d")


def _halting_volume(
    cut_matrix, volume: Path, kind: str, drift: Callable[[Path], None] | None = None
) -> Path:
    """The first cell of a replacement that halts recovery the way `kind` counts, rebuilt
    untouched. The independent rename model reaches worlds ext4 cannot, which is what
    supplies a halt here."""
    stream = cut_matrix.record("minimal-replace")
    prepared = stream.commit_index("prepared")
    cells, _ = enumerate_cells(stream)
    # Before `prepared` there is no record, so nothing to halt on.
    for index, cell in enumerate(cell for cell in cells if cell.cut > prepared):
        if cut_matrix.judge_cell(cell, f"{kind}-{index}", drift=drift).counts[kind]:
            _rebuilt(cell, volume)
            if drift is not None:
                drift(volume / "project")
            return volume
    raise AssertionError(f"no cell was {kind}")


def _violations(verdict: dict[str, object]) -> list[str]:
    found = verdict["violations"]
    assert isinstance(found, list)
    return found


def test_the_guest_recovers_a_reconstructed_cell(cut_matrix, ext4_volume) -> None:
    stream = cut_matrix.record("minimal-create")
    prepared = stream.commit_index("prepared")
    cells, _ = enumerate_cells(stream)
    cell = next(cell for cell in cells if cell.cut > prepared)

    volume = ext4_volume / "guest-volume"
    project, metadata = volume / "project", volume / "metadata"
    project.mkdir(parents=True)
    metadata.mkdir()
    reconstruct(cell.state, project, metadata)
    assert realign_durable_identities(project, metadata) > 0, (
        "nothing was realigned: the cell holds no durable record"
    )

    verdict = guest_init._recover_cell(volume)

    assert verdict["violations"] == []
    assert verdict["classified"] == 1


def test_a_halt_the_model_agrees_with_is_a_violation_in_both_entries(
    cut_matrix, ext4_volume
) -> None:
    """The halt is the classifier's own, its projection and stored diagnostic match, and the
    second entry repeats it: every comparison passes, and the standard still forbids it."""
    volume = _halting_volume(cut_matrix, ext4_volume / "guest-volume", "plan_halted")

    verdict = guest_init._recover_cell(volume)

    first, second = _violations(verdict)
    assert first.startswith("the first recovery entry ended in halt: TransactionHalted: ")
    assert second.startswith("the second recovery entry ended in halt: TransactionHalted: ")
    assert "effect_tuple_unattributable" in first
    assert verdict["classified"] == 1


def test_a_halt_before_classification_is_a_violation_in_both_entries(
    cut_matrix, ext4_volume
) -> None:
    volume = _halting_volume(
        cut_matrix,
        ext4_volume / "guest-volume",
        "assembly_halted",
        _remove_the_approved_directory,
    )

    verdict = guest_init._recover_cell(volume)

    first, second = _violations(verdict)
    assert first.startswith("the first recovery entry ended in halt: TransactionHalted: ")
    assert second.startswith("the second recovery entry ended in halt: TransactionHalted: ")
    assert "RESTORE_APPROVED_TOPOLOGY" in first
    assert verdict["classified"] == 0


def _settling_volume(cut_matrix, volume: Path) -> Path:
    stream = cut_matrix.record("minimal-create")
    prepared = stream.commit_index("prepared")
    cells, _ = enumerate_cells(stream)
    return _rebuilt(next(cell for cell in cells if cell.cut > prepared), volume)


def _entries_that(monkeypatch, *raised: BaseException | None) -> None:
    """Each lease entry in turn raises its exception, or enters where that is `None`."""
    opened, remaining = synthetic.open_lease, iter(raised)

    def entered(*args, **kwargs) -> None:
        if (fault := next(remaining)) is not None:
            raise fault
        opened(*args, **kwargs)

    monkeypatch.setattr(synthetic, "open_lease", entered)


@pytest.mark.parametrize(
    ("raised", "kind"),
    [(TransactionHalted("injected"), "halt"), (PermissionError("injected"), "refusal")],
)
def test_a_second_entry_that_does_not_resolve_is_a_violation(
    cut_matrix, ext4_volume, monkeypatch, raised, kind
) -> None:
    """The first entry settles the world and the second moves nothing, so only what the
    second entry raised can show the fault."""
    volume = _settling_volume(cut_matrix, ext4_volume / "guest-volume")
    _entries_that(monkeypatch, None, raised)

    ended, changed = _violations(guest_init._recover_cell(volume))

    assert ended.startswith(f"the second recovery entry ended in {kind}: ")
    assert "injected" in ended
    assert changed.startswith("the second pass gave ")


def test_a_refusal_no_mode_explains_that_does_not_repeat_says_both(
    cut_matrix, ext4_volume, monkeypatch
) -> None:
    volume = _settling_volume(cut_matrix, ext4_volume / "guest-volume")
    _entries_that(monkeypatch, PermissionError("injected"), None)

    ended, unexplained, changed = _violations(guest_init._recover_cell(volume))

    assert ended.startswith("the first recovery entry ended in refusal: ")
    assert unexplained.startswith("unexplained refusal with every mode accessible: ")
    assert changed.startswith("first pass refused ")


def test_a_second_entry_that_resolves_and_moves_the_world_is_a_violation(
    cut_matrix, ext4_volume, monkeypatch
) -> None:
    volume = _settling_volume(cut_matrix, ext4_volume / "guest-volume")
    opened, entries = synthetic.open_lease, []

    def moves_the_second_time(*args, **kwargs) -> None:
        opened(*args, **kwargs)
        entries.append(None)
        if len(entries) == 2:
            (volume / "project" / "moved").write_bytes(b"")

    monkeypatch.setattr(synthetic, "open_lease", moves_the_second_time)

    assert _violations(guest_init._recover_cell(volume)) == ["the second pass moved the world"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a leaf of any mode")
def test_a_refusal_the_modes_explain_is_a_violation_in_both_entries(
    cut_matrix, ext4_volume
) -> None:
    volume = _settling_volume(cut_matrix, ext4_volume / "guest-volume")
    chain = volume / "project" / CHAIN_LEAF
    denied = min(chain.iterdir())
    denied.chmod(0)

    violations = _violations(guest_init._recover_cell(volume))

    first, second = violations
    assert first.startswith("the first recovery entry ended in refusal: ")
    assert second.startswith("the second recovery entry ended in refusal: ")


def test_a_halted_prefix_reaches_the_host_and_is_refused(
    cut_matrix, ext4_volume, monkeypatch
) -> None:
    """Everything between the verdict and the record, with only the devices replaced."""
    volume = _halting_volume(cut_matrix, ext4_volume / "guest-volume", "plan_halted")

    @contextlib.contextmanager
    def replayed(*_args):
        yield volume

    trace = SimpleNamespace(configuration=None, harness={})
    monkeypatch.setattr(guest_init, "_record_workload", lambda *_args: trace)
    monkeypatch.setattr(guest_init, "_log_entries", lambda _device: [])
    monkeypatch.setattr(guest_init, "_replayed_volume", replayed)
    monkeypatch.setattr(guest_init, "_recover_subprocess", guest_init._recover_cell)

    row, _, _ = guest_init.run_scenario(
        ext4_volume,
        Path("/unused"),
        Path("/unused"),
        name="minimal-replace",
        masks=guest_init.FeatureMasks(0, 0, 0),
        mount_options="",
        declared_cap=None,
    )

    assert row["violations"] == 2
    details = row["violation_details"]
    assert isinstance(details, list)
    assert all(text.startswith("prefix 0: the ") and " ended in halt: " in text for text in details)
    with pytest.raises(guest.GuestRunError, match="did not report zero violations"):
        cli._validate_scenario_row(row, "minimal-replace", None)
