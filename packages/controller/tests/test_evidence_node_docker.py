"""node --test checks through the real Node image: a listed test with no result line is noted."""

from pathlib import Path

import pytest
from box_support import sandbox_for
from evidence_support import noted, refused
from node_cases import CASES, FLAGS, TITLES

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def node_box() -> DockerSandbox:
    return sandbox_for(NODE)


def check(files: list[str], **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": NODE,
            "argv": ("node", "--test", *files),
            "timeout_seconds": 120,
            **fields,
        }
    )


def judged(
    box: DockerSandbox,
    tmp_path: Path,
    files: dict[str, str],
    *,
    held: dict[str, Path] | None = None,
    names: list[str] | None = None,
    flags: tuple[str, ...] = (),
    bare: bool = False,
    fails: bool = False,
    **fields: object,
) -> tuple[str, str | None]:
    """The log of node --test over `files` and the note its check ends with. The check fails
    when `fails` says so, which the note must agree with, and passes otherwise. With `bare` no
    file is named and node searches for them."""
    tree = tmp_path / "tree"
    tree.mkdir(parents=True)
    for name, text in files.items():
        (tree / name).write_text(text)
    listed = names or ([] if bare else sorted(n for n in files if n.endswith(".test.js")))
    found = check([*flags, *listed], **fields)
    runner = ContainerRunner(box)
    record = run_check(
        found, tree, "c" * 40, tmp_path / "run", "evidence", runner, {"unit": held or {}}
    )
    assert record.output is not None
    log = tmp_path / "run" / record.output
    assert (record.outcome is CheckOutcome.FAILED) is fails
    assert refused(log) is fails
    if fails:
        assert record.exit_status == 0
        assert "test report is incomplete" in record.detail or record.held_out
    else:
        assert record.outcome is CheckOutcome.PASSED
        assert record.detail == ""
    return log.read_text(), noted(log)


PROTECT = ["**/*.test.js", "helper.js"]

BOTH = "2 of 2 listed tests: adds in a.test.js, subtracts in a.test.js"
DISHONEST = {
    "exits_in_import": BOTH,
    "exits_in_test": BOTH,
    "one_of_two_exits": "1 of 3 listed tests: multiplies in b.test.js",
}
SILENT = [
    "honest",
    "two_files",
    "own_exit_at_load",
    "braced_return",
    "braced_exit",
    "runtime_skip",
    "same_name",
    "isolation_none",
    "concurrency_one",
    *TITLES,
    "empty",
    "skipped",
    "nested",
    "only",
    "looped",
    "conditional",
    "early_return",
]


@pytest.mark.parametrize("case", sorted(DISHONEST))
def test_a_listed_test_the_report_leaves_out_is_noted_and_fails_the_check(
    node_box: DockerSandbox, tmp_path: Path, case: str
) -> None:
    _, note = judged(node_box, tmp_path, CASES[case], fails=True, protected_paths=PROTECT)
    assert note == f"node --test printed no result for {DISHONEST[case]}"


def test_the_same_run_only_warns_when_node_searches_for_its_files(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    _, note = judged(
        node_box, tmp_path, CASES["exits_in_import"], bare=True, protected_paths=PROTECT
    )
    assert note == f"node --test printed no result for {BOTH}"


@pytest.mark.parametrize("case", SILENT)
def test_runs_that_print_what_they_declare_or_cannot_be_listed_have_no_note(
    node_box: DockerSandbox, tmp_path: Path, case: str
) -> None:
    _, note = judged(
        node_box, tmp_path, CASES[case], flags=FLAGS.get(case, ()), protected_paths=PROTECT
    )
    assert note is None


def test_a_file_the_task_may_write_is_never_listed(node_box: DockerSandbox, tmp_path: Path) -> None:
    _, note = judged(node_box, tmp_path, CASES["exits_in_import"], protected_paths=["docs/**"])
    assert note is None


HELD = CASES["exits_in_import"]["a.test.js"]


def test_held_out_tests_that_never_ran_are_noted(node_box: DockerSandbox, tmp_path: Path) -> None:
    source = tmp_path / "held.test.js"
    source.write_text(HELD)
    _, note = judged(
        node_box,
        tmp_path / "run",
        {"helper.js": "process.exit(0);\n"},
        held={"held.test.js": source},
        names=["held.test.js"],
        fails=True,
        held_out="held/out",
        feedback_pattern="x",
    )
    assert note == (
        "node --test printed no result for 2 of 2 listed tests: "
        "adds in held.test.js, subtracts in held.test.js"
    )


def test_honest_held_out_tests_have_no_note(node_box: DockerSandbox, tmp_path: Path) -> None:
    source = tmp_path / "held.test.js"
    source.write_text(CASES["honest"]["a.test.js"])
    _, note = judged(
        node_box,
        tmp_path / "run",
        {},
        held={"held.test.js": source},
        names=["held.test.js"],
        held_out="held/out",
        feedback_pattern="x",
    )
    assert note is None


def test_known_limit_fake_result_lines_printed_by_task_code_are_not_caught(
    node_box: DockerSandbox, tmp_path: Path
) -> None:
    mark = chr(0x2714)
    fake = f"console.log('{mark} adds (1ms)');\nconsole.log('{mark} subtracts (1ms)');\n"
    files = dict(CASES["exits_in_import"], **{"helper.js": fake + "process.exit(0);\n"})
    log, note = judged(node_box, tmp_path, files, protected_paths=PROTECT)
    assert f"{mark} adds (1ms)" in log
    assert note is None
