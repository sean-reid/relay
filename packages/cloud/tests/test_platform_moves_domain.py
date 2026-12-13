"""The dashboard on its own domain: the move plan of this checkout's files plans no difference for
what the files before the move made. The other cases are in test_platform_moves.py and
test_platform_moves_options.py."""

from pathlib import Path

import pytest
from platform_moves import plan_no_difference_for

from aws_sandbox import Sandbox
from stand_in_world import Moto

pytestmark = pytest.mark.tofu

CASES = ("the dashboard on its own domain",)


@pytest.mark.parametrize("case", CASES)
def test_the_files_of_the_move_plan_no_difference_for_what_the_base_files_made(
    world: tuple[Moto, Sandbox], tmp_path: Path, case: str
) -> None:
    plan_no_difference_for(world, tmp_path, case)
