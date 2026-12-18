"""`prove --reference` over a real task image: a tiny reference passes the held-out check inside
the container, and one that breaks it is rejected, with no network."""

import os
from pathlib import Path

import pytest
from mutate_support import REFERENCE, build
from sandbox_fixtures import leftovers, named_leftovers

from relay_controller.dockerio import available
from relay_controller.main import main as controller
from repo_fixture import Repo

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        pytest.skip("Docker is not available")


def test_a_reference_passes_held_out_checks_in_the_image_and_a_wrong_one_does_not(
    repo: Repo,
    tmp_path: Path,
    net_mode: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",), python="python3", held=True)
    assert controller(["prove", str(out), "--reference", str(root), "--seeds", "2"]) == 0
    assert capsys.readouterr().out.count("passed 2/2") == 2
    (root / "src/clamp.py").write_text(
        REFERENCE.replace("min(value, high)", "min(value, high - 1)")
    )
    assert controller(["prove", str(out), "--reference", str(root)]) == 1
    assert "FAILED on run 1 of 1" in capsys.readouterr().out
    assert leftovers() == []
    assert named_leftovers() == []
