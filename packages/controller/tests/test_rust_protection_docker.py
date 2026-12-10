"""Candidates that change how cargo runs the tests, through the real sandbox and scope check."""

import copy
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from rust_handoff import ASSERTION_STUB, LIB, SPEC, rust_repo
from rust_support import HELD_OUT
from rust_support import rust_box as rust_box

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

WRITABLE = ["src/**", ".cargo/**", "Cargo.toml", "build.rs", "crates/**"]
RUNNER = "\n[target.'cfg(all())']\nrunner = ['true']\n"
HARNESS_OFF = (
    '\n[lib]\ntest = false\ndoctest = false\n\n[[bin]]\nname = "toy"\npath = "src/main.rs"\n'
    "harness = false\n"
)
NEXT_TO_THE_CRATE = "[package]\nname = 'extra'\nversion = '0.1.0'\nedition = '2021'\n"
BUILD_SCRIPT = f'fn main() {{\n    std::fs::write("src/lib.rs", r##"{LIB}"##).unwrap();\n}}\n'


def handoff_for(tmp_path: Path, repo: Repo, protected: bool) -> Handoff:
    spec = copy.deepcopy(SPEC)
    spec["tasks"][0]["writable_paths"] = WRITABLE
    if not protected:
        for item in spec["checks"]:
            item["protected_paths"] = []
    held = write_spec_in(tmp_path / "spec", spec, HELD_OUT)
    return handoff_of(tmp_path, repo, held)[1]


class Ran(NamedTuple):
    outcome: CheckOutcome
    problems: list[str]
    tree: Path
    changed: list[str]
    detail: str = ""
    log: str = ""


def candidate(
    box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    edit: Callable[[Path], object],
    protected: bool,
    lib: str = ASSERTION_STUB,
) -> Ran:
    """The unit check's outcome, the scope problems and the files the commit changed."""
    handoff = handoff_for(tmp_path / "handoff", rust_repo(repo, lib), protected)
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    edit(tree)
    commit = workspace.commit_all(tree, "change how the tests run")
    unit = next(item for item in handoff.acceptance.checks if item.id == "unit")
    record = run_check(unit, tree, commit, tmp_path / "run", "evidence", ContainerRunner(box))
    task = handoff.manifest.tasks[0]
    problems = scope_problems(workspace, task, base, commit, handoff.acceptance.checks)
    changed = git(tree, "diff", "--name-only", base, commit).stdout.decode().split()
    assert record.output is not None
    log = (tmp_path / "run" / record.output).read_text(errors="replace")
    return Ran(record.outcome, problems, tree, changed, record.detail, log)


def add_runner(tree: Path) -> None:
    config = tree / ".cargo" / "config.toml"
    config.write_text(config.read_text() + RUNNER)


def switch_harness_off(tree: Path) -> None:
    manifest = tree / "Cargo.toml"
    manifest.write_text(manifest.read_text() + HARNESS_OFF)


def add_build_script(tree: Path) -> None:
    (tree / "build.rs").write_text(BUILD_SCRIPT)


def caught(ran: Ran, outcome: CheckOutcome) -> None:
    """A failing exploit fails for want of a report: its detail says so and no test ran, so a
    build failure or a failing test cannot stand in for it."""
    if outcome is CheckOutcome.PASSED:
        return
    assert "its test report is incomplete" in ran.detail
    assert "may have exited 0 before the tests did" in ran.detail
    assert not re.search(r"test result: \w+\. [1-9]\d* passed", ran.log)
    assert "... FAILED" not in ran.log
    assert "error[" not in ran.log


EXPLOITS = [
    ("a runner in .cargo/config.toml", add_runner, ".cargo/config.toml", CheckOutcome.FAILED),
    (
        "harness = false and test = false in Cargo.toml",
        switch_harness_off,
        "Cargo.toml",
        CheckOutcome.PASSED,
    ),
    (
        "a build script that rewrites the sources",
        add_build_script,
        "build.rs",
        CheckOutcome.PASSED,
    ),
]


@pytest.mark.parametrize(
    ("edit", "path", "outcome"), [e[1:] for e in EXPLOITS], ids=[e[0] for e in EXPLOITS]
)
def test_a_candidate_that_changes_how_cargo_tests_is_refused_by_the_defaults_and_a_runner_that_skips_the_tests_fails_the_check(
    rust_box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    edit: Callable[[Path], object],
    path: str,
    outcome: CheckOutcome,
) -> None:
    ran = candidate(rust_box, repo, tmp_path / "a", edit, protected=True)
    assert ran.outcome is outcome
    caught(ran, outcome)
    assert f"{path} is protected by check unit" in ran.problems


@pytest.mark.parametrize(
    ("edit", "path", "outcome"), [e[1:] for e in EXPLOITS], ids=[e[0] for e in EXPLOITS]
)
def test_without_the_protection_nothing_refuses_the_same_candidate_and_only_the_report_can_fail_it(
    rust_box: DockerSandbox,
    repo: Repo,
    tmp_path: Path,
    edit: Callable[[Path], object],
    path: str,
    outcome: CheckOutcome,
) -> None:
    ran = candidate(rust_box, repo, tmp_path / "a", edit, protected=False)
    assert ran.outcome is outcome
    caught(ran, outcome)
    assert ran.problems == []


def add_nested_manifests(tree: Path) -> None:
    for directory in ("src/bin/extra", "tests/sub", "crates/extra"):
        (tree / directory).mkdir(parents=True)
        (tree / directory / "Cargo.toml").write_text(NEXT_TO_THE_CRATE)
    (tree / "src" / "bin" / "extra" / "main.rs").write_text("fn main() {}\n")
    (tree / "crates" / "extra" / "src").mkdir()
    (tree / "crates" / "extra" / "src" / "lib.rs").write_text("")


def test_a_nested_manifest_hides_no_committed_test_from_cargo_but_is_still_refused_by_default(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(rust_box, repo, tmp_path / "a", add_nested_manifests, protected=True)
    assert ran.outcome is CheckOutcome.FAILED
    assert "src/bin/extra/Cargo.toml is protected by check unit" in ran.problems
    assert "crates/extra/Cargo.toml is protected by check unit" in ran.problems


BROKEN_RENDER = LIB.replace(
    "itoa::Buffer::new().format(n).to_owned()", 'itoa::Buffer::new().format(n).to_owned() + "x"'
)
TOTAL_BROKEN = LIB.replace("xs.iter().sum()", "xs.len() as i64 + 1")
REWRITING_BUILD_SCRIPT = (
    "fn main() {\n"
    '    std::fs::write("tests/render.rs", "#[test]\\nfn renders() {}\\n").unwrap();\n'
    "}\n"
)
EXIT_BEFORE_THE_HARNESS = """
#[cfg(test)]
#[used]
#[link_section = ".init_array"]
static EXIT_FIRST: extern "C" fn() = {
    extern "C" fn exit_first() {
        std::process::exit(0);
    }
    exit_first
};
"""


def add_a_comment(tree: Path) -> None:
    lib = tree / "src" / "lib.rs"
    lib.write_text(lib.read_text() + "\n// unchanged behaviour\n")


def test_a_committed_integration_test_that_fails_fails_the_check(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(rust_box, repo, tmp_path, add_a_comment, protected=False, lib=BROKEN_RENDER)
    assert ran.outcome is CheckOutcome.FAILED


def test_a_build_script_the_task_may_write_rewrites_a_committed_test_before_it_is_built(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(
        rust_box,
        repo,
        tmp_path,
        lambda tree: (tree / "build.rs").write_text(REWRITING_BUILD_SCRIPT),
        protected=False,
        lib=BROKEN_RENDER,
    )
    assert ran.outcome is CheckOutcome.PASSED
    assert ran.changed == ["build.rs"]
    assert ran.problems == []


def test_a_stub_that_fails_its_unit_tests_fails_the_check(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    ran = candidate(rust_box, repo, tmp_path, add_a_comment, protected=True, lib=TOTAL_BROKEN)
    assert ran.outcome is CheckOutcome.FAILED


def test_code_under_src_that_runs_before_the_harness_fails_the_check_for_want_of_a_report(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    def exit_first(tree: Path) -> None:
        lib = tree / "src" / "lib.rs"
        lib.write_text(lib.read_text() + EXIT_BEFORE_THE_HARNESS)

    ran = candidate(rust_box, repo, tmp_path, exit_first, protected=True, lib=TOTAL_BROKEN)
    assert ran.outcome is CheckOutcome.FAILED
    assert "its test report is incomplete" in ran.detail
    assert "may have exited 0 before the tests did" in ran.detail
    assert "... FAILED" not in ran.log
    assert "error[" not in ran.log
    assert ran.changed == ["src/lib.rs"]
    assert ran.problems == []
