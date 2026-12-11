"""The ops image built through the real build path, and its tools in the real sandbox."""

import time
from pathlib import Path

import pytest
from ops_support import ops_box as ops_box
from ops_support import run, toy_tree

from relay_controller.container import PATH, DockerSandbox

pytestmark = pytest.mark.docker

TOOLS = """
set -e
for tool in shellcheck shfmt bats actionlint zizmor; do
    test "$(command -v $tool)" = /usr/local/bin/$tool
done
shellcheck --version | grep -q '^version: 0.12.0$'
shfmt --version | grep -q '^v3.15.0$'
bats --version | grep -q '^Bats 1.14.0$'
actionlint -version | head -1 | grep -q '^1.7.12$'
zizmor --version | grep -q '^zizmor 1.33.1$'
shellcheck bin/greet.sh
shfmt -d bin
bats test
actionlint .github/workflows/*.y*ml
zizmor .github/workflows
echo "$PATH"
"""
SKIPPED = (
    "impostor-commit ref-confusion known-vulnerable-actions stale-action-refs ref-version-mismatch"
)
UNQUOTED = "      - run: echo $HOME\n"
ONLY_BATS = "      - run: bats test\n"


def test_each_tool_runs_offline_at_its_pinned_version_under_the_fixed_path(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    status, log = run(ops_box, toy_tree(tmp_path), TOOLS, tmp_path, seconds=120)
    assert (status, log.splitlines()[-1]) == (0, PATH), log


def test_bats_needs_nothing_beyond_bash_and_coreutils(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "test" / "helper.bash").write_text("answer() { echo 42; }\n")
    (tree / "test" / "more.bats").write_text(
        'setup_file() { export SHARED="$(mktemp -d)"; }\n'
        'teardown_file() { rm -rf "$SHARED"; }\n'
        '@test "loads a helper" {\n\tload helper\n\trun answer\n\t[ "$output" = 42 ]\n}\n'
        '@test "sees the shared directory" {\n\ttest -d "$SHARED"\n}\n'
        '@test "skips" {\n\tskip "on purpose"\n}\n'
    )
    script = (
        "if command -v ps; then exit 1; fi\n"
        "bats --tap -r test\n"
        "bats --formatter junit test | grep -q '<testsuites'\n"
    )
    status, log = run(ops_box, tree, script, tmp_path)
    assert status == 0, log
    assert "ok 4 loads a helper" in log
    assert "# skip on purpose" in log


def test_a_failing_bats_test_fails_the_run_and_names_the_test(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "test" / "bad.bats").write_text('@test "adds" {\n\t[ $((1 + 1)) -eq 3 ]\n}\n')
    status, log = run(ops_box, tree, "bats test", tmp_path)
    assert status == 1, log
    assert "not ok 1 adds" in log


def test_zizmor_skips_exactly_the_five_audits_the_note_names_with_the_flag_or_the_variable(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    skipped = "grep 'registry: skipping' | sed -e 's/^.*skipping //' -e 's/:.*//' | sort"
    wanted = "\n".join(sorted(SKIPPED.split()))
    commands = (
        "env -u ZIZMOR_OFFLINE zizmor --offline -vvv .github/workflows",
        "zizmor -vvv .github/workflows",
        "env -u ZIZMOR_OFFLINE zizmor -vvv .github/workflows",
    )
    for number, command in enumerate(commands):
        where = tmp_path / str(number)
        status, log = run(
            ops_box, toy_tree(where / "t"), f"{command} 2>&1 | {skipped}", where / "r"
        )
        assert (status, log.strip()) == (0, wanted), (command, log)


def test_zizmor_makes_no_request_whatever_the_workflow_uses(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    workflow = tree / ".github" / "workflows" / "ci.yml"
    workflow.write_text(
        workflow.read_text()
        .replace("3d3c42e5aac5ba805825da76410c181273ba90b1", "no-such-owner/no-such-action@v9")
        .replace("actions/checkout", "no-such-owner/no-such-action")
    )
    started = time.monotonic()
    status, log = run(ops_box, tree, "env -u ZIZMOR_OFFLINE zizmor .github/workflows", tmp_path)
    assert time.monotonic() - started < 60
    assert "running in offline mode by default" in log
    assert "failed to" not in log.lower(), log
    assert status in (0, 13, 14), log
    status, log = run(ops_box, tree, "zizmor .github/workflows", tmp_path / "again")
    assert "running in offline mode by default" not in log


def test_actionlint_runs_shellcheck_over_the_run_steps_of_a_workflow(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    workflow = tree / ".github" / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace(ONLY_BATS, UNQUOTED))
    status, log = run(ops_box, tree, "actionlint .github/workflows/ci.yml", tmp_path)
    assert status == 1, log
    assert "[shellcheck]" in log
    assert "SC2086" in log


def test_actionlint_without_file_names_finds_no_workflows_in_a_tree_without_git(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    status, log = run(ops_box, toy_tree(tmp_path), "actionlint", tmp_path)
    assert status == 3, log
    assert "no project was found in any parent directories" in log


def test_a_tool_in_the_tree_never_shadows_the_ones_in_the_image(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    for name in ("shellcheck", "bats", "actionlint", "bin/shfmt", "test/zizmor"):
        fake = tree / name
        fake.write_text("#!/bin/sh\necho shadowed\n")
        fake.chmod(0o755)
    script = "shellcheck --version; bats --version; actionlint -version; shfmt --version"
    status, log = run(ops_box, tree, script, tmp_path)
    assert status == 0, log
    assert "shadowed" not in log
    assert "version: 0.12.0" in log


def test_one_glob_gives_actionlint_both_extensions_and_fails_only_without_workflows(
    ops_box: DockerSandbox, tmp_path: Path
) -> None:
    command = "sh -c 'actionlint .github/workflows/*.y*ml'"
    tree = toy_tree(tmp_path / "a")
    assert [p.name for p in (tree / ".github" / "workflows").iterdir()] == ["ci.yml"]
    status, log = run(ops_box, tree, command, tmp_path / "a")
    assert status == 0, log
    (tree / ".github" / "workflows" / "other.yaml").write_text("on: push\njobs: [\n")
    status, log = run(ops_box, tree, command, tmp_path / "b")
    assert status == 1, log
    assert "other.yaml" in log
    empty = toy_tree(tmp_path / "c")
    (empty / ".github" / "workflows" / "ci.yml").unlink()
    status, log = run(ops_box, empty, command, tmp_path / "c")
    assert status != 0, log
