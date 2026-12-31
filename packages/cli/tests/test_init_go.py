"""`language: go` in a spec: the environment, the default protected paths, and nothing else."""

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from go_handoff import SPEC, go_repo, write_spec
from go_support import HELD_OUT
from policy_fixture import on_current_policies
from pydantic import TypeAdapter
from test_init import manifest_of
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import GO_MODULE_FILES, go_protected
from relay_cli.init_spec import read_spec
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import RelativeGlob, glob_covers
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
    wanted = on_current_policies(load_yaml((GOLDEN / "run.yaml").read_text()))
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
    pinned = [*GO_MODULE_FILES, "**/*_test.go"]
    assert {c["id"]: c["protected_paths"] for c in acceptance_checks(out)} == {
        "unit": pinned,
        "held": pinned,
    }
    assert any(w.startswith("the commit holds vendor/ (") for w in made.warnings)
    assert [w for w in made.warnings if not w.startswith("the commit holds")] == [
        f"check {name} gave no protected_paths, so init used {', '.join(pinned)}"
        for name in ("unit", "held")
    ]


def test_a_commit_without_vendor_or_tests_still_gets_the_module_files(
    repo: Repo, tmp_path: Path
) -> None:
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
    assert check["protected_paths"] == list(GO_MODULE_FILES)


def test_stated_protected_paths_replace_the_defaults(go: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][0]["protected_paths"] = ["go.mod"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, state), out, go.root)
    assert made.problems == []
    checks = {c["id"]: c for c in acceptance_checks(out)}
    assert checks["unit"]["protected_paths"] == ["go.mod"]
    assert checks["held"]["protected_paths"] == [*GO_MODULE_FILES, "**/*_test.go"]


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
        (
            lambda t: t.update(language="cobol"),
            "Input should be 'go', 'rust', 'typescript', 'shell', 'tofu' or 'lean'",
        ),
        (lambda t: t.update(kind="lean_proof"), "belongs to a code task"),
        (lambda t: t.update(kind="documentation"), "belongs to a code task"),
    ],
)
def test_a_language_other_than_go_or_rust_or_on_another_kind_of_task_is_refused(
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
    assert "check unit is named by tasks of different languages" in " ".join(problems)


def test_the_golden_checks_are_the_ones_the_acceptance_file_loads() -> None:
    checks = load_json((GOLDEN / "acceptance.json").read_text())["checks"]
    assert [c["environment"] for c in checks] == ["go@1.27", "go@1.27"]


@pytest.mark.parametrize(
    "path",
    [
        f"{where}{name}"
        for where in ("", "cmd/shout/", "a/b/c/")
        for name in ("go.mod", "go.sum", "go.work", "go.work.sum", "vendor/m/x.go")
    ]
    + ["vendor/modules.txt", "cmd/vendor/example.test/x/x.go"],
)
def test_the_module_files_are_protected_at_any_depth_even_when_the_commit_lacks_them(
    path: str,
) -> None:
    assert any(glob_covers(pattern, path) for pattern in go_protected(frozenset({"toy.go"})))


@pytest.mark.parametrize(
    ("committed", "path"),
    [
        ("toy_test.go", "toy_test.go"),
        ("toy_test.go", "cmd/shout/main_test.go"),
        ("a/testdata/in.txt", "testdata/in.txt"),
        ("a/testdata/in.txt", "a/b/testdata/deep/in.txt"),
    ],
)
def test_committed_tests_and_testdata_are_protected_at_any_depth(committed: str, path: str) -> None:
    patterns = go_protected(frozenset({committed}))
    assert any(glob_covers(pattern, path) for pattern in patterns)


def test_tests_and_testdata_are_left_open_when_the_commit_has_none() -> None:
    patterns = go_protected(frozenset({"toy.go"}))
    assert patterns == GO_MODULE_FILES
    assert not any(glob_covers(p, "new_test.go") for p in patterns)
    assert not any(glob_covers(p, "testdata/x") for p in patterns)


def test_a_go_held_out_check_without_protected_paths_names_the_go_files(
    go: Repo, tmp_path: Path
) -> None:
    def open_up(data: dict[str, Any]) -> None:
        data["checks"][1]["protected_paths"] = []

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, open_up), out, go.root)
    warnings = made.warnings + prepare(out, go.root).warnings
    wanted = (
        "held-out check held protects no paths, so a file a task may write, such as "
        "go.mod or go.work, can change how the hidden files run"
    )
    assert wanted in warnings
    assert not any("conftest.py" in warning for warning in warnings)


def test_the_help_states_the_go_defaults_and_what_they_cannot_close() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "go.mod, go.sum, go.work, go.work.sum and vendor/** at any depth" in plain
    assert "**/*_test.go and **/testdata/**" in plain
    assert "inside the test process" in plain
    assert (
        "A check outside a Go, Rust, TypeScript, shell, tofu or Lean task without protected_paths"
        in plain
    )


def test_no_go_default_is_built_from_a_committed_name() -> None:
    patterns = go_protected(frozenset({"a[1]/x_test.go", "we?rd/testdata/y", "{b}/z_test.go"}))
    for pattern in patterns:
        TypeAdapter(RelativeGlob).validate_python(pattern)
