"""`language: rust` in a spec: the environment, the default protected paths, and nothing else."""

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from policy_fixture import on_current_policies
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
PINNED = [*RUST_MANIFEST_FILES, "tests/**"]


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
    wanted = on_current_policies(load_yaml((GOLDEN / "run.yaml").read_text()))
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
    assert any(w.startswith("the commit holds vendor/ (") for w in made.warnings)
    assert [w for w in made.warnings if not w.startswith("the commit holds")] == [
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
        (("Cargo.toml", "tests/render.rs"), "tests/render.rs"),
        (("Cargo.toml", "tests/render.rs"), "tests/new/main.rs"),
        (("Cargo.toml", "benches/b.rs"), "benches/deep/b.rs"),
        (("crates/app/Cargo.toml", "crates/app/tests/it.rs"), "crates/app/tests/new.rs"),
        (("crates/app/Cargo.toml", "crates/app/benches/b.rs"), "crates/app/benches/b.rs"),
    ],
)
def test_committed_tests_and_benches_beside_a_manifest_are_protected(
    committed: tuple[str, ...], path: str
) -> None:
    patterns = rust_protected(frozenset(committed))
    assert any(glob_covers(pattern, path) for pattern in patterns)


@pytest.mark.parametrize(
    ("committed", "path"),
    [
        (("Cargo.toml", "tests/render.rs", "src/tests/mod.rs"), "src/tests/new.rs"),
        (("Cargo.toml", "src/lib.rs", "src/tests/mod.rs"), "src/tests/mod.rs"),
        (("Cargo.toml", "tests/render.rs"), "crates/app/tests/it.rs"),
        (("crates/app/Cargo.toml", "crates/app/tests/it.rs"), "tests/new.rs"),
        (("Cargo.toml", "src/lib.rs", "src/bin/tests/main.rs"), "src/bin/tests/main.rs"),
    ],
)
def test_a_tests_directory_that_is_not_beside_a_manifest_stays_writable(
    committed: tuple[str, ...], path: str
) -> None:
    patterns = rust_protected(frozenset(committed))
    assert not any(glob_covers(pattern, path) for pattern in patterns)


def test_tests_and_benches_are_left_open_when_the_commit_has_none_of_its_own() -> None:
    held = frozenset(
        {
            "Cargo.toml",
            "src/lib.rs",
            "src/contests/mod.rs",
            "vendor/x/Cargo.toml",
            "vendor/x/tests/t.rs",
            "vendor/x/benches/b.rs",
        }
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
    assert "Cargo.toml, Cargo.lock, .cargo/**, vendor/** and build.rs at any depth" in plain
    assert "tests/** and benches/** directories beside each Cargo.toml" in plain
    assert plain.count("inside the test process") == 1
    assert "In every language a check runs" in plain
    assert (
        "A check outside a Go, Rust, TypeScript, shell, tofu or Lean task without protected_paths"
        in plain
    )


NOT_VENDORED = (
    "task toy runs in rust@1.100, but .cargo/config.toml at the pinned commit does not replace "
    "crates-io with a vendor directory and the commit has no Cargo.lock, so cargo cannot find a "
    "dependency offline and the worker cannot add either"
)
SOURCES = "[source.crates-io]\nreplace-with = 'mirror'\n"


def vendoring_warnings(repo: Repo, tmp_path: Path) -> list[str]:
    made = initialize(spec_in(tmp_path), tmp_path / "handoff", repo.root)
    assert made.problems == []
    return [warning for warning in made.warnings if "crates-io" in warning]


def test_a_crate_whose_commit_replaces_crates_io_with_its_vendor_directory_gets_no_warning(
    rust: Repo, tmp_path: Path
) -> None:
    assert vendoring_warnings(rust, tmp_path) == []


@pytest.mark.parametrize(
    "config",
    [
        None,
        "[build]\njobs = 2\n",
        SOURCES,
        SOURCES + "[source.mirror]\nregistry = 'https://example.test/index'\n",
        "this is not toml",
    ],
    ids=["no file", "no source", "no source table", "registry source", "not toml"],
)
def test_a_crate_whose_commit_gives_cargo_no_vendored_source_is_warned_of(
    rust: Repo, tmp_path: Path, config: str | None
) -> None:
    if config is None:
        rust.git("rm", "-q", ".cargo/config.toml")
    else:
        rust.write(".cargo/config.toml", config)
    rust.git("rm", "-q", "-f", "--ignore-unmatch", "Cargo.lock")
    rust.commit("change how cargo finds crates")
    assert vendoring_warnings(rust, tmp_path) == [NOT_VENDORED]


CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"


def lock_of(version: object, *packages: str) -> str:
    return f"version = {version}\n" + "".join(packages)


def crate(name: str, source: str | None = CRATES_IO, checksum: str | None = "a" * 64) -> str:
    text = f'[[package]]\nname = "{name}"\nversion = "1.0.0"\n'
    text += f'source = "{source}"\n' if source else ""
    return text + (f'checksum = "{checksum}"\n' if checksum else "")


def test_a_crate_with_a_lock_relay_can_install_gets_no_warning(rust: Repo, tmp_path: Path) -> None:
    rust.git("rm", "-q", ".cargo/config.toml")
    rust.write("Cargo.lock", lock_of(4, crate("serde"), crate("app", None, None)))
    rust.commit("lock the crates")
    assert vendoring_warnings(rust, tmp_path) == []


@pytest.mark.parametrize(
    ("text", "says"),
    [
        (lock_of(5, crate("serde")), "Cargo.lock is format version 5"),
        (lock_of(2, crate("serde")), "Cargo.lock is format version 1 or 2"),
        (crate("serde"), "Cargo.lock is format version 1 or 2"),
        (
            lock_of(4, crate("serde"), crate("thing", "git+https://example.com/thing")),
            "thing 1.0.0 is a git dependency",
        ),
        (
            lock_of(4, crate("serde"), crate("priv", "registry+https://example.com/index")),
            "priv 1.0.0 is from another registry",
        ),
        (lock_of(4, crate("serde", checksum=None)), "serde 1.0.0 has no sha256 checksum"),
        ("not toml [[[", "Cargo.lock cannot be read"),
    ],
)
def test_a_crate_with_a_lock_relay_cannot_install_is_warned_of_with_the_reason(
    rust: Repo, tmp_path: Path, text: str, says: str
) -> None:
    rust.git("rm", "-q", ".cargo/config.toml")
    rust.write("Cargo.lock", text)
    rust.commit("lock the crates")
    [warning] = vendoring_warnings(rust, tmp_path)
    assert f"the commit has a Cargo.lock relay cannot install: {says}" in warning


@pytest.mark.parametrize(
    "text",
    [
        lock_of(2, crate("thing", "git+https://example.com/thing")),
        lock_of(4, crate("app", None, None)),
        "[[package]]\nname = 'a'\nversion = '1.0.0'\n",
    ],
    ids=["git only, old format", "path only", "no version"],
)
def test_a_lock_without_a_crates_io_package_changes_nothing_whatever_its_format(
    rust: Repo, tmp_path: Path, text: str
) -> None:
    rust.git("rm", "-q", ".cargo/config.toml")
    rust.write("Cargo.lock", text)
    rust.commit("lock nothing from crates.io")
    assert vendoring_warnings(rust, tmp_path) == []


def test_a_vendored_crate_with_a_lock_relay_cannot_install_is_not_warned_of(
    rust: Repo, tmp_path: Path
) -> None:
    rust.write("Cargo.lock", lock_of(4, crate("thing", "git+https://example.com/thing")))
    rust.commit("lock a git crate beside the vendor directory")
    assert vendoring_warnings(rust, tmp_path) == []


def test_a_plain_spec_over_a_crate_without_vendoring_gets_no_such_warning(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write("Cargo.toml", '[package]\nname = "bare"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.commit("a crate")

    def plain(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    made = initialize(spec_in(tmp_path, plain), tmp_path / "handoff", repo.root)
    assert not [warning for warning in made.warnings if "crates-io" in warning]


def test_a_crate_directory_that_cannot_be_a_pattern_leaves_its_tests_out_and_is_named() -> None:
    left_out: list[str] = []
    committed = frozenset(
        {
            "crates/[a]/Cargo.toml",
            "crates/[a]/tests/it.rs",
            "crates/b/Cargo.toml",
            "crates/b/tests/t.rs",
        }
    )
    patterns = rust_protected(committed, left_out)
    assert left_out == ["crates/[a]/tests"]
    assert patterns == (*RUST_MANIFEST_FILES, "crates/b/tests/**")
