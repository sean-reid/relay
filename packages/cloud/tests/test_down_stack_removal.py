"""The removal of a stack's install from the first run to the end: `down` empties and turns off,
the owner takes the module block out of the stack and applies, and `down` removes the rest."""

import pytest
from down_world import left
from finish_world import Applied
from stack_down import (
    HOME_FOLDER,
    down,
    fresh,
    gone,
    outputs_of,
    without_the_block,
)

from stand_in_world import Moto

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def applied(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Applied:
    return fresh(stand_in_server, tmp_path_factory, finished=True)


def test_after_the_stacks_apply_without_the_block_down_removes_the_keys_the_files_and_the_bucket(
    applied: Applied,
) -> None:
    moto = applied.moto
    home = applied.sandbox.home / ".relay"
    assert (home / "env").exists()

    first = down(applied, *outputs_of(applied))
    assert first.code == 3, first.output[-3000:]

    without_the_block(applied)
    assert left(moto)["tables"] == []
    assert left(moto)["functions"] == []
    assert left(moto)["pools"] == []

    final = down(applied, "--outputs", str(applied.outputs.with_name("none.json")))
    assert final.code == 0, final.output[-3000:]
    assert "Removed. I checked " in final.output
    assert gone(moto)
    assert not (home / "env").exists()
    assert not (home / "cloud" / HOME_FOLDER).exists()
