"""`language: go` in a spec: the environment, the default protected paths, and nothing else."""

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from go_handoff import SPEC, go_repo, write_spec
from go_support import HELD_OUT
from test_init import manifest_of

from relay_cli.init import initialize
from relay_cli.init_spec import read_spec
from relay_cli.prepare import prepare
from relay_domain.loading import load_json, load_yaml
from repo_fixture import Repo

GOLDEN = Path(__file__).parents[3] / "fixtures" / "handoffs" / "go-module"
STUB = "package toy\n\nfunc Total(xs []int) int { return 0 }\n"


def acceptance_checks(out: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = load_json((out / "acceptance.json").read_text())["checks"]
    return checks


@pytest.fixture
def go(repo: Repo) -> Repo:
    return go_repo(repo, STUB)


def spec_in(tmp_path: Path, change: Any = None) -> Path:
    path = write_spec(tmp_path / "spec")
    if change is not None:
        data = copy.deepcopy(SPEC)
        change(data)
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_a_go_spec_gives_the_golden_manifests_and_prepare_accepts_it(
    go: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, go.root)
    assert made.problems == []
    assert prepare(out, go.root).ready
    wanted = load_yaml((GOLDEN / "run.yaml").read_text())
    got = load_yaml((out / "run.yaml").read_text())
    assert got["source"] == wanted["source"] | {"commit": go.git("rev-parse", "HEAD")}
    assert {k: v for k, v in got.items() if k != "source"} == {
        k: v for k, v in wanted.items() if k != "source"
    }
    assert (out / "acceptance.json").read_text() == (GOLDEN / "acceptance.json").read_text()
    held = out / "heldout" / "held" / "holdout" / "api_test.go"
    assert held.read_bytes() == (HELD_OUT / "holdout" / "api_test.go").read_bytes()


def test_the_defaults_cover_the_module_files_the_vendor_tree_and_committed_tests(
    go: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, go.root)
    pinned = ["go.mod", "vendor/**", "**/*_test.go"]
    assert {c["id"]: c["protected_paths"] for c in acceptance_checks(out)} == {
        "unit": pinned,
        "held": pinned,
    }
    assert made.warnings == [
        f"check {name} gave no protected_paths, so init used go.mod, vendor/**, **/*_test.go"
        for name in ("unit", "held")
    ]


def test_a_commit_without_vendor_or_tests_gets_only_what_it_has(repo: Repo, tmp_path: Path) -> None:
    repo.write("go.mod", "module example.test/bare\n\ngo 1.27\n")
    repo.write("go.sum", "")
    repo.write("bare.go", "package bare\n")
    repo.commit("a module with no dependencies")

    def only_unit(data: dict[str, Any]) -> None:
        data["checks"].pop()
        data["tasks"][0]["checks"] = ["unit"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, only_unit), out, repo.root).problems == []
    (check,) = acceptance_checks(out)
    assert check["protected_paths"] == ["go.mod", "go.sum"]


def test_stated_protected_paths_replace_the_defaults(go: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][0]["protected_paths"] = ["go.mod"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, state), out, go.root)
    assert made.problems == []
    checks = {c["id"]: c for c in acceptance_checks(out)}
    assert checks["unit"]["protected_paths"] == ["go.mod"]
    assert checks["held"]["protected_paths"] == ["go.mod", "vendor/**", "**/*_test.go"]


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    go: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, drop), out, go.root).problems == []
    assert manifest_of(out).tasks[0].environment == "shell@project"
    checks = acceptance_checks(out)
    assert {c["environment"] for c in checks} == {"shell@project"}
    assert [c.get("protected_paths") for c in checks] == [None, None]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda t: t.update(language="rust"), "Input should be 'go'"),
        (lambda t: t.update(kind="lean_proof"), "belongs to a code task"),
        (lambda t: t.update(kind="documentation"), "belongs to a code task"),
    ],
)
def test_a_language_other_than_go_or_on_another_kind_of_task_is_refused(
    tmp_path: Path, change: Any, message: str
) -> None:
    data = copy.deepcopy(SPEC)
    change(data["tasks"][0])
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    spec, problems = read_spec(path)
    assert spec is None
    assert message in " ".join(problems)


def test_a_check_named_by_a_go_task_and_a_task_in_another_language_is_refused(
    tmp_path: Path,
) -> None:
    data: dict[str, Any] = copy.deepcopy(SPEC)
    data["tasks"].append(
        {
            "id": "other",
            "kind": "code",
            "goal": "Do the other work.",
            "writable_paths": ["other/**"],
            "checks": ["unit"],
        }
    )
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    spec, problems = read_spec(path)
    assert spec is None
    assert "check unit is named by Go tasks and by tasks in other languages" in " ".join(problems)


def test_the_golden_checks_are_the_ones_the_acceptance_file_loads() -> None:
    checks = load_json((GOLDEN / "acceptance.json").read_text())["checks"]
    assert [c["environment"] for c in checks] == ["go@1.27", "go@1.27"]
