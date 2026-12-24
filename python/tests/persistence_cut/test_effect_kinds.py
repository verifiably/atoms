"""The effect kinds the physical tier certifies: what a consumer's recording may be held to."""

from __future__ import annotations

import pytest

from atoms.core.effects import variant_name
from atoms.fs.platform import select_backend
from atoms.persistence_cut import CERTIFIED_EFFECT_KINDS, Workload, allocate_workspace, record
from tests.exerciser import scenario
from tests.persistence_cut import publisher
from tools.certify.record import CERTIFICATION_SCENARIOS


def test_the_certified_kinds_are_those_the_certified_scenarios_exercise():
    exercised = {
        variant_name(effect)
        for name in CERTIFICATION_SCENARIOS
        for effect in scenario(name).build_spec().effects
    }

    assert type(CERTIFIED_EFFECT_KINDS) is frozenset
    assert CERTIFIED_EFFECT_KINDS == exercised


@pytest.mark.parametrize("variant", ["clean", "known-halts"])
def test_the_stand_ins_kinds_are_certified(ext4_volume, variant):
    workspace = allocate_workspace(ext4_volume)
    root, bystander = publisher.build_seed(workspace, variant=variant)
    workload = Workload(
        name=f"stand-in-{variant}",
        workspace=workspace,
        root=root,
        bystanders=(bystander,),
        act=lambda backend: publisher.publish(
            backend, root, bystander, {"a.txt": b"alpha"}, "next", variant=variant
        ),
    )

    recording = record(workload, backend=select_backend(), patcher=pytest.MonkeyPatch())

    assert recording.effect_kinds
    assert recording.effect_kinds <= CERTIFIED_EFFECT_KINDS
