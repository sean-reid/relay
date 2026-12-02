"""The declared variables of an environment, read back inside the real sandbox."""

from pathlib import Path

import pytest
from check_support import sh

from relay_controller.checks import run_check
from relay_controller.container import PATH, DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

DECLARED = {"TOOLCHAIN_MARK": "declared-value", "GOFLAGS": "-mod=mod"}


def test_a_declared_variable_reaches_the_agent_and_a_check(
    docker_image: str, tmp_path: Path
) -> None:
    box = DockerSandbox(docker_image, variables=DECLARED)
    tree, out, run_dir = tmp_path / "tree", tmp_path / "out", tmp_path / "run"
    for path in (tree, out, run_dir):
        path.mkdir()
    log = tmp_path / "agent.log"
    status = box.run(
        ["sh", "-c", 'echo "$TOOLCHAIN_MARK $GOFLAGS $PATH"'],
        tree,
        env={"GOFLAGS": "-mod=vendor"},
        files={},
        out=out,
        gateway_port=None,
        timeout_seconds=60,
        log=log,
    )
    assert status == 0
    assert log.read_text().split() == ["declared-value", "-mod=vendor", PATH]
    script = '[ "$TOOLCHAIN_MARK" = declared-value ] && [ "$GOFLAGS" = -mod=mod ]'
    record = run_check(sh(script), tree, "b" * 40, run_dir, "evidence", ContainerRunner(box))
    assert record.outcome is CheckOutcome.PASSED
