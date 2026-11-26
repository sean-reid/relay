import os
import stat
from pathlib import Path

import pytest

from relay_controller import sandbox_tree
from relay_controller.sandbox_tree import Limits, RefusedError


def test_opening_up_follows_no_symlink(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    outside.chmod(0)
    copy = tmp_path / "copy"
    copy.mkdir()
    inside = copy / "inside.txt"
    inside.write_text("x")
    inside.chmod(0)
    (copy / "to-outside").symlink_to(outside)
    (copy / "to-inside").symlink_to("inside.txt")
    sandbox_tree.open_up(copy)
    assert stat.S_IMODE(outside.stat().st_mode) == 0
    assert stat.S_IMODE(inside.stat().st_mode) == 0o400
    assert os.readlink(copy / "to-outside") == str(outside)
    outside.chmod(0o644)


def test_a_walk_over_a_budget_stops_at_the_limit(tmp_path: Path) -> None:
    for number in range(200):
        (tmp_path / f"f{number}").write_text("x")
    budget = sandbox_tree.Budget("out", Limits(max_bytes=1 << 20, max_entries=10))
    with pytest.raises(RefusedError, match="out holds more than 10 entries"):
        sandbox_tree._entries(tmp_path, skip_git=False, budget=budget)
