"""Checks of the toy script project made by the real init and prepare and run in the real sandbox:
each one fails when it should, passes when the code is right, and the defaults refuse an edit to the
files it is judged by."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest
from ops_handoff import ops_handoff, ops_repo
from ops_support import ops_box as ops_box

from relay_cli.source import write_bundle
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove_handoff import Handoff
from relay_controller.verify import scope_problems
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_store.gitio import git
from repo_fixture import Repo

pytestmark = pytest.mark.docker

CHECKS = ["lint", "format", "unit", "workflows", "audit"]


class Ran(NamedTuple):
    outcomes: dict[str, CheckOutcome]
    problems: list[str]
    changed: list[str]
    logs: dict[str, str]


def candidate(
    box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    edit: Callable[[Path], object],
    names: list[str] = CHECKS,
) -> Ran:
    """The outcome of each named check on a commit that applies `edit` to the toy project, the
    scope problems of that commit and the files it changed."""
    handoff: Handoff = ops_handoff(tmp_path / "handoff", ops_repo(repo))[1]
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    edit(tree)
    commit = workspace.commit_all(tree, "change the project")
    outcomes: dict[str, CheckOutcome] = {}
    logs: dict[str, str] = {}
    for item in handoff.acceptance.checks:
        if item.id not in names:
            continue
        record = run_check(item, tree, commit, tmp_path / "run", "evidence", ContainerRunner(box))
        outcomes[item.id] = record.outcome
        assert record.output is not None
        logs[item.id] = (tmp_path / "run" / record.output).read_text(errors="replace")
    task = handoff.manifest.tasks[0]
    problems = scope_problems(workspace, task, base, commit, handoff.acceptance.checks)
    changed = git(tree, "diff", "--name-only", base, commit).stdout.decode().split()
    return Ran(outcomes, problems, changed, logs)


def append(path: str, text: str) -> Callable[[Path], None]:
    def edit(tree: Path) -> None:
        target = tree / path
        target.write_text(target.read_text() + text)

    return edit


def replace(path: str, old: str, new: str) -> Callable[[Path], None]:
    def edit(tree: Path) -> None:
        target = tree / path
        text = target.read_text()
        assert old in text
        target.write_text(text.replace(old, new))

    return edit


SCRIPT = "bin/greet.sh"
WORKFLOW = ".github/workflows/ci.yml"
BREAKS = [
    ("shellcheck", "lint", replace(SCRIPT, 'greet "$@" |', "greet $@ |"), "SC2068"),
    (
        "shfmt",
        "format",
        replace(SCRIPT, "\tprintf 'hello, %s\\n' \"$name\"", "    printf 'hello, %s\\n' \"$name\""),
        "+\t",
    ),
    ("bats", "unit", replace(SCRIPT, "hello, %s", "goodbye, %s"), "not ok 1"),
    (
        "actionlint",
        "workflows",
        replace(WORKFLOW, "runs-on: ubuntu-latest", "runs-on: [ubuntu-latest\n"),
        "[syntax-check]",
    ),
    (
        "actionlint",
        "workflows",
        replace(WORKFLOW, "      - run: bats test", "      - run: echo ${{ github.evnt.name }}"),
        "is not defined in object type",
    ),
    (
        "zizmor",
        "audit",
        replace(WORKFLOW, "3d3c42e5aac5ba805825da76410c181273ba90b1", "v4"),
        "unpinned-uses",
    ),
    (
        "zizmor",
        "audit",
        replace(
            WORKFLOW,
            "      - run: bats test",
            "      - run: echo ${{ github.event.pull_request.title }}",
        ),
        "template-injection",
    ),
]


def test_the_toy_project_passes_every_check(
    ops_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(ops_box, repo, tmp_path, append(SCRIPT, "# done\n"), names=CHECKS)
    assert ran.outcomes == dict.fromkeys(CHECKS, CheckOutcome.PASSED), ran.logs
    assert ran.problems == []
    assert "ok 3 shouts when asked" in ran.logs["unit"]


@pytest.mark.parametrize(
    ("tool", "check", "edit", "message"), BREAKS, ids=[f"{b[0]}-{i}" for i, b in enumerate(BREAKS)]
)
def test_each_check_fails_when_its_tool_has_something_to_say(
    ops_box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    tool: str,
    check: str,
    edit: Callable[[Path], object],
    message: str,
) -> None:
    ran = candidate(ops_box, repo, tmp_path, edit)
    assert ran.outcomes[check] is CheckOutcome.FAILED, ran.logs[check]
    assert message in ran.logs[check], ran.logs[check]
    assert "no such file or directory" not in ran.logs[check].lower()


PROTECTED = [
    ("a bats test", append("test/greet.bats", "\n"), "test/greet.bats is protected by check unit"),
    (
        "a new bats file",
        lambda tree: (tree / "extra.bats").write_text("@test x { true; }\n"),
        "extra.bats is protected by check unit",
    ),
    (
        "a workflow",
        append(WORKFLOW, "\n"),
        f"{WORKFLOW} is protected by check audit",
    ),
    (
        "a shellcheck configuration",
        lambda tree: (tree / ".shellcheckrc").write_text("disable=SC2086\n"),
        ".shellcheckrc is protected by check lint",
    ),
    (
        "an editorconfig",
        lambda tree: (tree / ".editorconfig").write_text("[*.sh]\nindent_style = space\n"),
        ".editorconfig is protected by check format",
    ),
]


@pytest.mark.parametrize(
    ("edit", "problem"), [p[1:] for p in PROTECTED], ids=[p[0] for p in PROTECTED]
)
def test_the_defaults_refuse_an_edit_to_a_file_the_checks_are_judged_by(
    ops_box: DockerSandbox, repo: Repo, tmp_path: Path, edit: Callable[[Path], object], problem: str
) -> None:
    ran = candidate(ops_box, repo, tmp_path, edit, names=[])
    assert problem in ran.problems


def test_editing_the_script_alone_raises_no_scope_problem(
    ops_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(ops_box, repo, tmp_path, append(SCRIPT, "# done\n"), names=[])
    assert ran.problems == []
    assert ran.changed == [SCRIPT]
