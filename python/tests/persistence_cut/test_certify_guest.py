"""The certification guest's use of the persistence-cut model, run on this host.

The certify self-check patches `_recover_cell` out, and the function otherwise runs only
inside the QEMU guest, so without this test nothing would notice the guest losing the
reconstruction and judgment helpers it imports.
"""

from __future__ import annotations

from atoms.persistence_cut.cells import enumerate_cells
from atoms.persistence_cut.rebuild import realign_durable_identities, reconstruct
from tools.certify import guest_init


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
