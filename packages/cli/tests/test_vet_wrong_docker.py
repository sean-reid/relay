"""Wrong implementations checked in the real image of the task's environment, through the real
vet. The model is a script that writes fixed files; the container and the checks are real."""

import contextlib
import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from vet_wrong_support import (
    HARD_CODED,
    MISSED_LOW,
    OFF_BY_ONE,
    Scripted,
    build,
)

from relay_controller import vet_wrong_main
from relay_controller.container_checks import ContainerRunner
from relay_controller.dockerio import available
from relay_controller.main import main as controller
from relay_controller.vet_runner import container_runner
from relay_domain.vetting import VETTING_FILE, VettingRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        pytest.skip("Docker is not available")


def test_each_check_runs_in_the_task_image_on_the_code_laid_over_the_tree(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "exact"), python="python3")
    made: list[Scripted] = []

    @contextlib.contextmanager
    def attempting(
        handoff: Any, sandboxes: Any, commit: Any, args: Any, tasks: int
    ) -> Iterator[Any]:
        made.append(Scripted(commit, [OFF_BY_ONE, MISSED_LOW, HARD_CODED]))
        yield made[0]

    real = container_runner
    runners: list[Any] = []

    def spying(sandboxes: Any, handoff: Any) -> Any:
        runners.append(real(sandboxes, handoff))
        return runners[-1]

    monkeypatch.setattr(vet_wrong_main, "attempting", attempting)
    monkeypatch.setattr(vet_wrong_main, "container_runner", spying)
    assert controller(["vet", str(out), "--wrong-implementations"]) == 0
    assert isinstance(runners[0], ContainerRunner)
    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    (found,) = record.wrong
    by = {item.label: item for item in found.implementations}
    assert by["wrong-1"].passed_by == ("basic",)
    assert by["wrong-1"].rejected_by == ("exact",)
    assert by["wrong-2"].rejected_by == ("basic", "exact")
    assert by["wrong-3"].passed_by == ("basic",)
    assert [item.id for item in found.weak] == ["basic"]
    assert found.unproven is None
    assert found.spent_usd == Decimal("0.06")
