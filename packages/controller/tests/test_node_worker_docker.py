"""A Cloudflare Worker's tests, run by vitest in the Node image: workerd comes from the locked
platform package, so the install runs no script and the sandbox has no network."""

from pathlib import Path

import pytest
from box_support import copy_of
from node_support import WORKER, run, toy_source
from node_support import node_box as node_box

from relay_controller.container import DockerSandbox

pytestmark = pytest.mark.docker


def test_the_workers_test_passes_in_workerd_offline(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = copy_of(toy_source(WORKER), tmp_path)
    status, log = run(node_box, tree, "npx vitest run", tmp_path, seconds=300)
    assert status == 0, log
    assert "1 passed" in log, log


def test_a_worker_that_answers_wrongly_fails_the_test_by_assertion(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = copy_of(toy_source(WORKER), tmp_path)
    source = tree / "src" / "index.ts"
    source.write_text(source.read_text().replace("hello ${name}", "stub"))
    status, log = run(node_box, tree, "npx vitest run", tmp_path, seconds=300)
    assert status == 1, log
    assert "expected 'stub' to be 'hello relay'" in log, log
