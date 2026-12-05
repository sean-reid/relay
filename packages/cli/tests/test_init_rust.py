"""`language: rust` in a spec: the environment, the default protected paths, and nothing else."""

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from rust_handoff import SPEC, rust_repo, write_spec
from rust_support import HELD_OUT
from test_init import manifest_of
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import RUST_MANIFEST_FILES, rust_protected
from relay_cli.init_spec import read_spec
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import glob_covers
from relay_domain.loading import load_json, load_yaml
from repo_fixture import Repo

GOLDEN = Path(__file__).parents[3] / "fixtures" / "handoffs" / "rust-crate"
STUB = "pub fn total(_: &[i64]) -> i64 {\n    0\n}\n"
PINNED = [*RUST_MANIFEST_FILES, "**/tests/**"]


def acceptance_checks(out: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = load_json((out / "acceptance.json").read_text())["checks"]
    return checks


@pytest.fixture
def rust(repo: Repo) -> Repo:
    return rust_repo(repo, STUB)


def spec_in(tmp_path: Path, change: Any = None) -> Path:
    path = write_spec(tmp_path / "spec")
    if change is not None:
        data = copy.deepcopy(SPEC)
        change(data)
        path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_a_rust_spec_gives_the_golden_manifests_and_prepare_accepts_it(
    rust: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, rust.root)
    assert made.problems == []
    assert prepare(out, rust.root).ready
    wanted = load_yaml((GOLDEN / "run.yaml").read_text())
    got = load_yaml((out / "run.yaml").read_text())
    assert got["source"] == wanted["source"] | {"commit": rust.git("rev-parse", "HEAD")}
    assert {k: v for k, v in got.items() if k != "source"} == {
        k: v for k, v in wanted.items() if k != "source"
    }
    assert (out / "acceptance.json").read_text() == (GOLDEN / "acceptance.json").read_text()
    held = out / "heldout" / "held" / "tests" / "holdout.rs"
    assert held.read_bytes() == (HELD_OUT / "tests" / "holdout.rs").read_bytes()


def test_the_defaults_cover_the_manifests_the_vendor_tree_and_committed_tests(
    rust: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path), out, rust.root)
    assert {c["id"]: c["protected_paths"] for c in acceptance_checks(out)} == {
        "unit": PINNED,
        "held": PINNED,
    }
    assert made.warnings == [
        f"check {name} gave no protected_paths, so init used {', '.join(PINNED)}"
        for name in ("unit", "held")
    ]


def test_a_commit_without_tests_or_benches_still_gets_the_manifests(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write("Cargo.toml", '[package]\nname = "bare"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("src/lib.rs", "")
    repo.commit("a crate with no tests")

    def only_unit(data: dict[str, Any]) -> None:
        data["checks"].pop()
        data["tasks"][0]["checks"] = ["unit"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, only_unit), out, repo.root).problems == []
    (check,) = acceptance_checks(out)
    assert check["protected_paths"] == list(RUST_MANIFEST_FILES)


def test_stated_protected_paths_replace_the_defaults(rust: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][0]["protected_paths"] = ["Cargo.toml"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, state), out, rust.root)
    assert made.problems == []
    checks = {c["id"]: c for c in acceptance_checks(out)}
    assert checks["unit"]["protected_paths"] == ["Cargo.toml"]
    assert checks["held"]["protected_paths"] == PINNED


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    rust: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    assert initialize(spec_in(tmp_path, drop), out, rust.root).problems == []
    assert manifest_of(out).tasks[0].environment == "shell@project"
    checks = acceptance_checks(out)
    assert {c["environment"] for c in checks} == {"shell@project"}
    assert [c.get("protected_paths") for c in checks] == [None, ["tests/**"]]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda t: t.update(language="cobol"), "Input should be 'go' or 'rust'"),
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


@pytest.mark.parametrize("other", [{}, {"language": "go"}], ids=["no language", "go"])
def test_a_check_named_by_a_rust_task_and_a_task_in_another_language_is_refused(
    tmp_path: Path, other: dict[str, str]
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
        | other
    )
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    spec, problems = read_spec(path)
    assert spec is None
    assert "check unit is named by tasks of different languages" in " ".join(problems)


def test_the_golden_checks_are_the_ones_the_acceptance_file_loads() -> None:
    checks = load_json((GOLDEN / "acceptance.json").read_text())["checks"]
    assert [c["environment"] for c in checks] == ["rust@1.100", "rust@1.100"]


@pytest.mark.parametrize(
    "path",
    [
        f"{where}{name}"
        for where in ("", "crates/app/", "a/b/c/")
        for name in (
            "Cargo.toml",
            "Cargo.lock",
            ".cargo/config.toml",
            "vendor/itoa/src/lib.rs",
            "build.rs",
            "rust-toolchain",
            "rust-toolchain.toml",
        )
    ]
    + ["vendor/.cargo-checksum.json", "crates/app/src/vendor/x/x.rs"],
)
def test_the_manifests_are_protected_at_any_depth_even_when_the_commit_lacks_them(
    path: str,
) -> None:
    assert any(glob_covers(pattern, path) for pattern in rust_protected(frozenset({"src/lib.rs"})))


@pytest.mark.parametrize(
    ("committed", "path"),
    [
        ("tests/render.rs", "tests/render.rs"),
        ("tests/render.rs", "crates/app/tests/it.rs"),
        ("benches/b.rs", "benches/b.rs"),
        ("crates/app/benches/b.rs", "benches/deep/b.rs"),
        ("crates/app/tests/it.rs", "tests/new.rs"),
    ],
)
def test_committed_tests_and_benches_are_protected_at_any_depth(committed: str, path: str) -> None:
    patterns = rust_protected(frozenset({committed}))
    assert any(glob_covers(pattern, path) for pattern in patterns)


def test_tests_and_benches_are_left_open_when_the_commit_has_none_of_its_own() -> None:
    held = frozenset(
        {"src/lib.rs", "src/contests/mod.rs", "vendor/x/tests/t.rs", "vendor/x/benches/b.rs"}
    )
    patterns = rust_protected(held)
    assert patterns == RUST_MANIFEST_FILES
    assert not any(glob_covers(p, "tests/new.rs") for p in patterns)
    assert not any(glob_covers(p, "benches/new.rs") for p in patterns)


def test_a_rust_held_out_check_without_protected_paths_names_the_cargo_files(
    rust: Repo, tmp_path: Path
) -> None:
    def open_up(data: dict[str, Any]) -> None:
        data["checks"][1]["protected_paths"] = []

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, open_up), out, rust.root)
    warnings = made.warnings + prepare(out, rust.root).warnings
    wanted = (
        "held-out check held protects no paths, so a file a task may write, such as "
        "Cargo.toml or .cargo/config.toml, can change how the hidden files run"
    )
    assert wanted in warnings
    assert not any("conftest.py" in warning for warning in warnings)


def test_the_help_states_the_rust_defaults_and_the_limit_both_languages_share() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "language: rust runs in rust@1.100" in plain
    assert (
        "Cargo.toml, Cargo.lock, .cargo/**, vendor/**, build.rs, rust-toolchain and "
        "rust-toolchain.toml at any depth" in plain
    )
    assert "**/tests/** and **/benches/** when the commit has such files" in plain
    assert plain.count("inside the test process") == 1
    assert "In either language a check runs" in plain
    assert "A check outside a Go or Rust task without protected_paths" in plain
