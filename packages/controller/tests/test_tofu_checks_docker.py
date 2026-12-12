"""Checks of the toy module made by the real init and prepare and run in the real sandbox: each one
fails for its own reason, passes when the code is right, and the defaults refuse an edit to the
files it is judged by."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest
from tofu_handoff import tofu_handoff, tofu_repo
from tofu_support import tofu_box as tofu_box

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

CHECKS = ["format", "validate", "unit", "lint", "policy"]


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
    """The outcome of each named check on a commit that applies `edit` to the toy module, the
    scope problems of that commit and the files it changed."""
    handoff: Handoff = tofu_handoff(tmp_path / "handoff", tofu_repo(repo))[1]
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


MAIN = "main.tf"
UNUSED = 'variable "unused" {\n  type = string\n}\n'
BAD_TYPE = (
    'resource "aws_instance" "a" {\n  ami           = "ami-1"\n  instance_type = "t1.nano2"\n}\n'
)
OPEN_RULE = (
    'resource "aws_security_group_rule" "ssh" {\n'
    '  description       = "ssh from anywhere"\n'
    '  type              = "ingress"\n'
    '  cidr_blocks       = ["0.0.0.0/0"]\n'
    "  from_port         = 22\n"
    "  to_port           = 22\n"
    '  protocol          = "tcp"\n'
    '  security_group_id = "sg-1"\n'
    "}\n"
)
BREAKS = [
    (
        "tofu-fmt",
        "format",
        replace(MAIN, "  type    = string", "  type = string"),
        "type    = string",
    ),
    (
        "tofu-validate",
        "validate",
        replace(MAIN, "${var.name}", "${var.nme}"),
        "Reference to undeclared input variable",
    ),
    (
        "tofu-test",
        "unit",
        replace(MAIN, '"hello, ${var.name}"', '"goodbye, ${var.name}"'),
        "the greeting does not use the name",
    ),
    ("tflint-unused", "lint", append(MAIN, UNUSED), "terraform_unused_declarations"),
    ("tflint-aws", "lint", append(MAIN, BAD_TYPE), "aws_instance_invalid_type"),
    ("trivy", "policy", append(MAIN, OPEN_RULE), "AWS-0107"),
]


def test_the_toy_module_passes_every_check(
    tofu_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(tofu_box, repo, tmp_path, append(MAIN, "\n# done\n"))
    assert ran.outcomes == dict.fromkeys(CHECKS, CheckOutcome.PASSED), ran.logs
    assert ran.problems == []
    assert "1 passed, 0 failed" in ran.logs["unit"]


@pytest.mark.parametrize(("tool", "check", "edit", "message"), BREAKS, ids=[b[0] for b in BREAKS])
def test_each_check_fails_for_its_own_reason(
    tofu_box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    tool: str,
    check: str,
    edit: Callable[[Path], object],
    message: str,
) -> None:
    ran = candidate(tofu_box, repo, tmp_path, edit)
    assert ran.outcomes[check] is CheckOutcome.FAILED, ran.logs[check]
    assert message in ran.logs[check], ran.logs[check]
    assert "no such file or directory" not in ran.logs[check].lower()


PROTECTED = [
    (
        "a tofu test",
        append("tests/greeting.tftest.hcl", "\n"),
        "tests/greeting.tftest.hcl is protected by check",
    ),
    (
        "a new tofu test",
        lambda tree: (tree / "tests" / "extra.tftest.hcl").write_text('run "x" {}\n'),
        "tests/extra.tftest.hcl is protected by check",
    ),
    (
        "an opentofu test",
        lambda tree: (tree / "tests" / "extra.tofutest.hcl").write_text('run "x" {}\n'),
        "tests/extra.tofutest.hcl is protected by check",
    ),
    (
        "an override file",
        lambda tree: (tree / "main_override.tf").write_text(
            'resource "terraform_data" "greeting" {\n  input = "hello, relay"\n}\n'
        ),
        "main_override.tf is protected by check",
    ),
    (
        "the tflint configuration",
        lambda tree: (tree / ".tflint.hcl").write_text(
            'rule "terraform_unused_declarations" {\n  enabled = false\n}\n'
        ),
        ".tflint.hcl is protected by check",
    ),
    (
        "a trivy ignore file",
        lambda tree: (tree / ".trivyignore").write_text("AVD-AWS-0107\n"),
        ".trivyignore is protected by check",
    ),
    (
        "a trivy configuration",
        lambda tree: (tree / "trivy.yaml").write_text("severity:\n  - LOW\n"),
        "trivy.yaml is protected by check",
    ),
    (
        "the dependency lock",
        lambda tree: (tree / ".terraform.lock.hcl").write_text("# lock\n"),
        ".terraform.lock.hcl is protected by check",
    ),
]


@pytest.mark.parametrize(
    ("edit", "problem"), [p[1:] for p in PROTECTED], ids=[p[0] for p in PROTECTED]
)
def test_the_defaults_refuse_an_edit_to_a_file_the_checks_are_judged_by(
    tofu_box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    edit: Callable[[Path], object],
    problem: str,
) -> None:
    ran = candidate(tofu_box, repo, tmp_path, edit, names=[])
    assert any(problem in found for found in ran.problems), ran.problems


def test_editing_the_module_alone_raises_no_scope_problem(
    tofu_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(tofu_box, repo, tmp_path, append(MAIN, "\n# done\n"), names=[])
    assert ran.problems == []
    assert ran.changed == [MAIN]
