"""The other cases of the move plan, and that every resource of the base layout has a move into the
module. The first cases are in test_platform_moves.py
and test_platform_moves_domain.py."""

from pathlib import Path

import pytest
from platform_moves import plan_no_difference_for
from platform_world import MOVED, RESOURCE, old_resources

from aws_sandbox import Sandbox
from relay_cloud.checkout import find
from stand_in_world import Moto

pytestmark = pytest.mark.tofu

CASES = ("worker on", "every option on")


@pytest.mark.parametrize("case", CASES)
def test_the_files_of_the_move_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox], tmp_path: Path, case: str
) -> None:
    plan_no_difference_for(world, tmp_path, case)


def test_every_resource_of_the_base_layout_has_a_move_into_the_module(tmp_path: Path) -> None:
    root = find().root
    old = old_resources(root, tmp_path)
    assert len(old) > 100
    declared = set(MOVED.findall((root / "infra" / "platform" / "moved.tf").read_text()))
    missing = sorted(
        f"{kind}.{name}"
        for kind, name in old
        if (f"{kind}.{name}", f"module.relay.{kind}.{name}") not in declared
    )
    assert missing == []
    inside: set[str] = set()
    for path in (root / "infra" / "relay").glob("*.tf"):
        inside |= {
            f"module.relay.{kind}.{name}" for kind, name in RESOURCE.findall(path.read_text())
        }
    assert sorted(to for _, to in declared if to not in inside) == []
