"""The declared variables of an environment, read back inside the real sandbox."""

from dataclasses import replace
from pathlib import Path

import pytest
from check_support import sh

from relay_controller.checks import run_check
from relay_controller.container import PATH, DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import ENVIRONMENTS, Sandboxes
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

AWKWARD = "a=b #c  "
DECLARED = {"TOOLCHAIN_MARK": "declared-value", "GOFLAGS": "-mod=mod", "AWKWARD": AWKWARD}
SCRIPT = (
    '[ "$TOOLCHAIN_MARK" = declared-value ] && [ "$GOFLAGS" = -mod=mod ]'
    f' && [ "$AWKWARD" = "{AWKWARD}" ]'
)


def test_a_declared_variable_reaches_the_agent_and_a_check(
    docker_image: str, tmp_path: Path
) -> None:
    box = DockerSandbox(docker_image, variables=DECLARED)
    tree, out, run_dir = tmp_path / "tree", tmp_path / "out", tmp_path / "run"
    for path in (tree, out, run_dir):
        path.mkdir()
    log = tmp_path / "agent.log"
    status = box.run(
        ["sh", "-c", 'echo "$TOOLCHAIN_MARK $GOFLAGS $PATH"; printf "[%s]" "$AWKWARD"'],
        tree,
        env={"GOFLAGS": "-mod=vendor"},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=log,
    )
    assert status == 0
    first, second = log.read_text().splitlines()
    assert first.split() == ["declared-value", "-mod=vendor", PATH]
    assert second == f"[{AWKWARD}]"
    record = run_check(sh(SCRIPT), tree, "b" * 40, run_dir, "evidence", ContainerRunner(box))
    assert record.outcome is CheckOutcome.PASSED


def test_a_variable_in_the_table_reaches_a_container_built_from_it(
    docker_image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = ENVIRONMENTS["shell@project"]
    monkeypatch.setitem(ENVIRONMENTS, "shell@project", replace(shell, env=DECLARED))
    box = Sandboxes(build=lambda dockerfile, name, seconds, args: docker_image).get("shell@project")
    tree, run_dir = tmp_path / "tree", tmp_path / "run"
    tree.mkdir()
    run_dir.mkdir()
    record = run_check(sh(SCRIPT), tree, "b" * 40, run_dir, "evidence", ContainerRunner(box))
    assert record.outcome is CheckOutcome.PASSED
