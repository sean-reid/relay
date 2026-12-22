"""A snapshot check through the real sandbox: a small Python project whose command prints a table,
a handoff expecting one row to change, and candidates that do and do not change only that row."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from prove_support import prepared, replace

from relay_controller.container import DockerSandbox, available
from relay_controller.container_checks import ContainerRunner
from relay_controller.main import main
from relay_controller.prove_handoff import Handoff, load_handoff
from relay_controller.verify import Verdict, verify
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from repo_fixture import Repo

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))

TABLE = (
    "import pathlib\n"
    "rows = [line.split() for line in pathlib.Path('src/stock.txt').read_text().splitlines()]\n"
    "print(f\"{'item':<8}{'count':>6}\")\n"
    "for name, count in rows:\n"
    "    print(f'{name:<8}{count:>6}')\n"
)
STOCK = "apple 4\npear 7\nplum 9\n"


def row(name: str, count: str) -> str:
    return f"{name:<8}{count:>6}"


EXPECTED = (
    "--- stdout\n+++ stdout\n@@ -1,4 +1,4 @@\n"
    f" {row('item', 'count')}\n {row('apple', '4')}\n"
    f"-{row('pear', '7')}\n+{row('pear', '70')}\n {row('plum', '9')}\n"
)


@pytest.fixture(autouse=True)
def daemon() -> None:
    if not available():
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker is not available")
        pytest.skip("Docker is not available")


@pytest.fixture
def handoff(repo: Repo) -> Handoff:
    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            adapter="snapshot",
            argv=["python3", "report.py"],
            expected_diff="table.diff",
            protected_paths=["report.py", "table.diff"],
        )

    files = {
        "report.py": TABLE,
        "src/stock.txt": STOCK,
        "table.diff": EXPECTED,
    }
    return load_handoff(prepared(repo, acceptance=edit, files=files))


@pytest.fixture
def workspace(handoff: Handoff, tmp_path: Path) -> Workspace:
    made = Workspace(tmp_path / "work", datetime.now(UTC))
    made.import_bundle(handoff.bundle, handoff.commit)
    return made


def candidate(workspace: Workspace, handoff: Handoff, stock: str) -> str:
    tree = workspace.checkout(handoff.commit, "candidate")
    (tree / "src" / "stock.txt").write_text(stock)
    commit = workspace.commit_all(tree, "change the stock")
    workspace.remove(tree)
    return commit


def judged(
    handoff: Handoff, workspace: Workspace, docker_image: str, commit: str, tmp_path: Path
) -> Verdict:
    task = handoff.manifest.tasks[0]
    definitions = [handoff.acceptance.check(name) for name in task.acceptance_checks]
    return verify(
        workspace,
        task,
        handoff.commit,
        commit,
        definitions,
        "snapshot",
        tmp_path / "run",
        "evidence",
        definitions,
        ContainerRunner(DockerSandbox(docker_image)),
        None,
        handoff.held_out,
    )


def test_a_candidate_that_changes_only_the_expected_row_passes(
    handoff: Handoff, workspace: Workspace, docker_image: str, tmp_path: Path
) -> None:
    commit = candidate(workspace, handoff, "apple 4\npear 70\nplum 9\n")
    verdict = judged(handoff, workspace, docker_image, commit, tmp_path)
    assert [item.outcome for item in verdict.checks] == [CheckOutcome.PASSED]
    assert verdict.passed


def test_a_candidate_that_changes_another_row_too_fails_and_is_shown_the_row(
    handoff: Handoff, workspace: Workspace, docker_image: str, tmp_path: Path
) -> None:
    commit = candidate(workspace, handoff, "apple 4\npear 70\nplum 90\n")
    verdict = judged(handoff, workspace, docker_image, commit, tmp_path)
    (record,) = verdict.checks
    assert record.outcome is CheckOutcome.FAILED
    assert "the output differs from the expected change in stdout" in record.detail
    assert f"+{row('plum', '90')}" in record.detail.splitlines()
    assert not verdict.passed


def test_a_candidate_that_leaves_the_output_as_it_was_fails(
    handoff: Handoff, workspace: Workspace, docker_image: str, tmp_path: Path
) -> None:
    commit = candidate(workspace, handoff, "apple  4\npear 7\nplum 9\n")
    verdict = judged(handoff, workspace, docker_image, commit, tmp_path)
    (record,) = verdict.checks
    assert record.outcome is CheckOutcome.FAILED
    assert f"-{row('pear', '70')}" in record.detail.splitlines()


def test_prove_runs_the_command_in_the_container_and_calls_the_check_adequate(
    handoff: Handoff, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["prove", str(handoff.directory), "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for task in document["tasks"] for c in task["checks"]}["api-has-reach"]
    assert (found["kind"], found["classification"], found["strength"]) == (
        "snapshot",
        "fails",
        "adequate",
    )


SUMMARY = (
    "import pathlib\n"
    "rows = [line.split() for line in pathlib.Path('src/stock.txt').read_text().splitlines()]\n"
    "for name, count in rows:\n"
    "    print(f'{name:<8}{count:>6}')\n"
    "out = pathlib.Path('out')\n"
    "out.mkdir(exist_ok=True)\n"
    "(out / 'total.txt').write_text(str(sum(int(count) for _, count in rows)) + '\\n')\n"
)
FILED = (
    "--- stdout\n+++ stdout\n@@ -1,3 +1,3 @@\n"
    f" {row('apple', '4')}\n-{row('pear', '7')}\n+{row('pear', '70')}\n {row('plum', '9')}\n"
    "--- out/total.txt\n+++ out/total.txt\n@@ -1 +1 @@\n-20\n+83\n"
)


@pytest.fixture
def filed(repo: Repo) -> Handoff:
    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            adapter="snapshot",
            argv=["python3", "report.py"],
            expected_diff="table.diff",
            snapshot_files=["out/total.txt"],
            protected_paths=["report.py", "table.diff", "out/total.txt"],
        )

    files = {"report.py": SUMMARY, "src/stock.txt": STOCK, "table.diff": FILED}
    return load_handoff(prepared(repo, acceptance=edit, files=files))


def test_a_file_the_command_writes_is_compared_with_stdout(
    filed: Handoff, docker_image: str, tmp_path: Path
) -> None:
    workspace = Workspace(tmp_path / "work", datetime.now(UTC))
    workspace.import_bundle(filed.bundle, filed.commit)
    good = judged(
        filed,
        workspace,
        docker_image,
        candidate(workspace, filed, "apple 4\npear 70\nplum 9\n"),
        tmp_path,
    )
    assert good.passed
    other = tmp_path / "other"
    other.mkdir()
    bad = judged(
        filed,
        workspace,
        docker_image,
        candidate(workspace, filed, "apple 4\npear 70\nplum 90\n"),
        other,
    )
    (record,) = bad.checks
    assert record.outcome is CheckOutcome.FAILED
    assert "in stdout, out/total.txt" in record.detail.splitlines()[0]
    assert "+164" in record.detail.splitlines()


@pytest.fixture
def hidden(repo: Repo) -> Handoff:
    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            adapter="snapshot",
            argv=["python3", "report.py"],
            expected_diff="table.diff",
            held_out="heldout/api-has-reach",
            protected_paths=["report.py"],
        )

    def hold(directory: Path) -> None:
        target = directory / "heldout" / "api-has-reach"
        target.mkdir(parents=True)
        (target / "table.diff").write_text(EXPECTED)

    files = {"report.py": TABLE, "src/stock.txt": STOCK}
    return load_handoff(prepared(repo, acceptance=edit, files=files, touch=hold))


def test_a_held_out_snapshot_check_judges_candidates_and_tells_the_worker_only_that_it_failed(
    hidden: Handoff, docker_image: str, tmp_path: Path
) -> None:
    workspace = Workspace(tmp_path / "work", datetime.now(UTC))
    workspace.import_bundle(hidden.bundle, hidden.commit)
    good = judged(
        hidden,
        workspace,
        docker_image,
        candidate(workspace, hidden, "apple 4\npear 70\nplum 9\n"),
        tmp_path,
    )
    assert good.passed
    other = tmp_path / "other"
    other.mkdir()
    bad = judged(
        hidden,
        workspace,
        docker_image,
        candidate(workspace, hidden, "apple 4\npear 70\nplum 90\n"),
        other,
    )
    (record,) = bad.checks
    assert (record.outcome, record.detail) == (
        CheckOutcome.FAILED,
        "held-out check api-has-reach failed",
    )
