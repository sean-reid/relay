import re
from pathlib import Path

import pytest
from check_support import sh

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker


def test_a_check_in_a_container_leaves_the_copy_measure_in_its_log(
    docker_image: str, tmp_path: Path
) -> None:
    tree = tmp_path / "work" / "relay-candidate-tree"
    (tree / "src").mkdir(parents=True)
    for number in range(50):
        (tree / "src" / f"f{number}.txt").write_bytes(b"x" * 1024)
    record = run_check(
        sh("test -s src/f49.txt && echo fine"),
        tree,
        "a" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(DockerSandbox(docker_image)),
    )
    assert (record.outcome, record.detail) == (CheckOutcome.PASSED, "")
    assert record.output is not None
    assert (tmp_path / "run" / record.output).read_text() == "fine\n"
    log = (tmp_path / "run" / "evidence" / "unit.copy").read_text()
    found = re.search(
        r"^\d+\.\d\ds entries 51 bytes 51200 free_before \d+ free_after \d+ directory ",
        log,
        re.MULTILINE,
    )
    assert found is not None, log
    assert sorted(path.name for path in tree.parent.iterdir()) == ["relay-candidate-tree"]
