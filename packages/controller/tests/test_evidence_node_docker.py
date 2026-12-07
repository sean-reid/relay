"""node --test checks through the real Node image: the report cannot tell a file that exits at load."""

import re
from pathlib import Path

import pytest
from box_support import sandbox_for
from evidence_support import noted

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE

pytestmark = pytest.mark.docker

HEAD = "const test = require('node:test');\n\n"
HONEST = HEAD + "test('adds', () => {});\ntest('subtracts', () => {});\n"
EXITS_AT_LOAD = "process.exit(0);\n" + HONEST
EXITS_IN_TEST = (
    HEAD + "test('exits', () => process.exit(0));\n"
    "test('fails', () => { throw new Error('no'); });\n"
)
NO_TEST = "console.log('a helper');\n"
ONLY_SKIPPED = HEAD + "test('s', { skip: true }, () => {});\n"
NESTED = (
    "const { describe, it } = require('node:test');\n\n"
    "describe('outer', () => { describe('inner', () => { it('x', () => {}); }); });\n"
)


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


def shape(box: DockerSandbox, tmp_path: Path, files: dict[str, str]) -> tuple[str, str | None]:
    """The report of `node --test` over `files` with its timings removed, and its note."""
    tree = tmp_path / "tree"
    tree.mkdir(parents=True)
    for name, text in files.items():
        (tree / name).write_text(text)
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": ("node", "--test"),
            "timeout_seconds": 120,
        }
    )
    found = run_check(check, tree, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(box))
    assert found.output is not None
    assert found.outcome is CheckOutcome.PASSED
    log = tmp_path / "run" / found.output
    return re.sub(r"\(?\b\d+(?:\.\d+)?ms\)?|duration_ms \S+", "", log.read_text()), noted(log)


def test_known_limit_a_file_that_exits_0_at_load_is_reported_as_a_file_with_no_test(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    exits, note = shape(node_box, tmp_path / "a", {"a.test.js": EXITS_AT_LOAD})
    empty, _ = shape(node_box, tmp_path / "b", {"a.test.js": ""})
    assert note is None
    assert "adds" not in exits
    assert exits == empty


def test_known_limit_a_file_that_exits_0_in_a_test_is_reported_as_a_file_with_no_test(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    exits, note = shape(node_box, tmp_path / "a", {"a.test.js": EXITS_IN_TEST})
    empty, _ = shape(node_box, tmp_path / "b", {"a.test.js": ""})
    assert note is None
    assert exits == empty


def test_a_file_that_registers_no_test_is_reported_like_an_empty_one(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    quiet, note = shape(node_box, tmp_path / "a", {"a.test.js": NO_TEST})
    empty, _ = shape(node_box, tmp_path / "b", {"a.test.js": ""})
    assert note is None
    assert quiet.splitlines()[1:] == empty.splitlines()


@pytest.mark.parametrize(
    "files",
    [
        {"a.test.js": HONEST},
        {"a.test.js": ONLY_SKIPPED},
        {"a.test.js": NESTED},
        {"a.test.js": HONEST, "b.test.js": HONEST},
    ],
    ids=["honest", "only skipped", "nested suites", "two files"],
)
def test_honest_runs_have_no_note(
    node_box: DockerSandbox, tmp_path: Path, files: dict[str, str]
) -> None:
    report, note = shape(node_box, tmp_path, files)
    assert note is None
    assert "a.test.js" not in report


def test_a_file_among_honest_ones_that_exits_at_load_is_the_only_one_named(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    files = {"a.test.js": HONEST, "b.test.js": HONEST, "c.test.js": EXITS_AT_LOAD}
    report, note = shape(node_box, tmp_path, files)
    assert note is None
    assert report.count("c.test.js") == 1
    assert report.count("adds") == 2
