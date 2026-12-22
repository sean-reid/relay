from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_init import CHECK, manifest_of, run_init, task
from test_init import origin as origin
from test_init_held_out import acceptance_of

from relay_cli.init_spec import CheckSpec
from relay_cli.prepare import prepare
from relay_domain.loading import load_json
from repo_fixture import Repo

DIFF = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
SNAPSHOT: dict[str, Any] = {
    "id": "table",
    "kind": "snapshot",
    "argv": ["python3", "report.py"],
    "timeout_seconds": 30,
    "expected_diff": "table.diff",
}


def committed(repo: Repo, diff: str = DIFF) -> Repo:
    repo.write("report.py", "print('alpha 1')\nprint('beta 2')\n")
    repo.write("table.diff", diff)
    repo.commit("add the snapshot files")
    return repo


def spec(**fields: Any) -> dict[str, Any]:
    return {"checks": [SNAPSHOT | fields], "tasks": [task(checks=["table"])]}


def test_a_snapshot_spec_gives_a_1_2_acceptance_that_prepare_accepts(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, committed(origin), **spec(snapshot_files=["out/report.txt"]))
    assert result.problems == []
    document = load_json((out / "acceptance.json").read_text())
    assert document["schema_version"] == "1.2"
    found = acceptance_of(out)["table"]
    assert (found["adapter"], found["expected_diff"], found["snapshot_files"]) == (
        "snapshot",
        "table.diff",
        ["out/report.txt"],
    )
    assert prepare(out, origin.root).problems == []


def test_the_expected_diff_and_the_snapshot_files_are_protected_by_default(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, committed(origin), **spec(snapshot_files=["out/report.txt"]))
    assert result.problems == []
    protected = acceptance_of(out)["table"]["protected_paths"]
    assert {"table.diff", "out/report.txt"} <= set(protected)


def test_protected_paths_the_spec_gives_stand_in_place_of_the_defaults(
    origin: Repo, tmp_path: Path
) -> None:
    out, _ = run_init(tmp_path, committed(origin), **spec(protected_paths=["report.py"]))
    assert acceptance_of(out)["table"]["protected_paths"] == ["report.py"]


def test_an_expected_diff_the_commit_lacks_is_a_problem(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(tmp_path, origin, **spec())
    assert result.problems == ["check table: expected_diff table.diff is not tracked at HEAD"]


@pytest.mark.parametrize(
    ("diff", "message"),
    [
        ("--- stdout\n+++ stdout\n", "has no hunk"),
        ("--- other.txt\n+++ other.txt\n@@ -1 +1 @@\n-a\n+b\n", "neither stdout"),
        ("not a diff\n", "not a file header"),
    ],
)
def test_an_expected_diff_that_is_not_a_unified_diff_over_the_outputs_is_a_problem(
    origin: Repo, tmp_path: Path, diff: str, message: str
) -> None:
    _, result = run_init(tmp_path, committed(origin, diff), **spec())
    assert len(result.problems) == 1
    assert message in result.problems[0]


def test_a_held_out_snapshot_check_reads_its_diff_from_the_held_out_files(
    origin: Repo, tmp_path: Path
) -> None:
    origin.write("report.py", "print('alpha 1')\nprint('beta 2')\n")
    origin.commit("add the command")
    held = tmp_path / "spec" / "hidden"
    held.mkdir(parents=True)
    (held / "table.diff").write_text(DIFF)
    out, result = run_init(tmp_path, origin, **spec(held_out="hidden"))
    assert result.problems == []
    found = acceptance_of(out)["table"]
    assert found["held_out"] == "heldout/table"
    assert "table.diff" not in found.get("protected_paths", [])
    assert (out / "heldout" / "table" / "table.diff").read_text() == DIFF
    assert prepare(out, origin.root).problems == []


def test_a_held_out_snapshot_check_without_its_diff_among_the_files_is_a_problem(
    origin: Repo, tmp_path: Path
) -> None:
    held = tmp_path / "spec" / "hidden"
    held.mkdir(parents=True)
    (held / "other.txt").write_text("x\n")
    _, result = run_init(tmp_path, origin, **spec(held_out="hidden"))
    assert result.problems == [
        "check table: expected_diff table.diff is not among the held-out files"
    ]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"expected_diff": None}, "needs expected_diff"),
        ({"regression_guard": True}, "no regression guard"),
        ({"expected_failure": "boom"}, "no regression guard"),
        ({"normalize": ["x"]}, "compares exactly"),
        ({"kind": "command"}, "are for kind: snapshot"),
    ],
)
def test_a_malformed_snapshot_spec_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CheckSpec.model_validate(SNAPSHOT | fields)


def test_a_snapshot_check_on_a_task_that_depends_on_another_is_a_problem(
    origin: Repo, tmp_path: Path
) -> None:
    fields = {
        "checks": [CHECK, SNAPSHOT],
        "tasks": [task("a"), task("b", checks=["table"], depends_on=["a"])],
    }
    _, result = run_init(tmp_path, committed(origin), **fields)
    assert any(
        "task b depends on other tasks and has the snapshot check table" in problem
        for problem in result.problems
    )


def test_a_change_task_reaches_the_manifest_at_schema_1_5_beside_its_snapshot_check(
    origin: Repo, tmp_path: Path
) -> None:
    fields = spec()
    fields["tasks"] = [task(checks=["table"], change=True)]
    out, result = run_init(tmp_path, committed(origin), **fields)
    assert result.problems == []
    manifest = manifest_of(out)
    assert manifest.schema_version == "1.5"
    assert manifest.tasks[0].change is True
    assert prepare(out, origin.root).problems == []


def test_a_change_task_without_a_snapshot_check_is_refused(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(change=True)])
    assert any("is a change but has no snapshot check" in problem for problem in result.problems)
    assert not out.exists()


@pytest.mark.parametrize("fields", [{"kind": "documentation"}, {"refactor": True}])
def test_a_change_is_a_code_task_that_is_not_a_refactor(
    origin: Repo, tmp_path: Path, fields: dict[str, Any]
) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(change=True, **fields)])
    assert result.problems
    assert not out.exists()
