"""The Rust paths a manifest names as code a check runs, protected by what the manifest says."""

import copy
from pathlib import Path
from typing import Any

import pytest
from rust_handoff import rust_repo
from test_init_rust import acceptance_checks, spec_in

from relay_cli.init import initialize
from relay_cli.init_files import RUST_MANIFEST_FILES, head_paths
from relay_cli.init_rust import manifest_protected
from relay_cli.prepare import prepare
from relay_domain.identifiers import glob_covers
from repo_fixture import Repo

CRATE = '[package]\nname = "{}"\nversion = "0.1.0"\nedition = "2021"\n{}'
SOURCE = '[source.crates-io]\nreplace-with = "vendored"\n\n[source.vendored]\ndirectory = "{}"\n'
MACRO = "\n[lib]\nproc-macro = true\n"


def found(repo: Repo) -> tuple[tuple[str, ...], list[str], list[str]]:
    left_out: list[str] = []
    notes: list[str] = []
    paths = head_paths(repo.root)
    patterns = manifest_protected(repo.root, paths, left_out, notes, RUST_MANIFEST_FILES)
    return patterns, left_out, notes


def covers(patterns: tuple[str, ...], path: str) -> bool:
    return any(glob_covers(pattern, path) for pattern in patterns)


def test_a_vendor_directory_under_another_name_is_protected_from_the_cargo_config(
    repo: Repo,
) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write(".cargo/config.toml", SOURCE.format("third_party/crates"))
    repo.write("third_party/crates/itoa/src/lib.rs", "")
    repo.commit("vendor under another name")
    patterns, left_out, notes = found(repo)
    assert patterns == ("third_party/crates/**",)
    assert covers(patterns, "third_party/crates/itoa/src/lib.rs")
    assert (left_out, notes) == ([], [])


def test_a_cargo_config_in_a_member_is_read_against_the_member(repo: Repo) -> None:
    repo.write("crates/app/Cargo.toml", CRATE.format("app", ""))
    repo.write("crates/app/.cargo/config.toml", SOURCE.format("deps"))
    repo.commit("a member with its own config")
    assert found(repo)[0] == ("crates/app/deps/**",)


def test_a_vendor_directory_called_vendor_is_not_repeated(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write(".cargo/config.toml", SOURCE.format("vendor"))
    repo.write("vendor/itoa/src/lib.rs", "")
    repo.commit("the usual vendor directory")
    assert found(repo)[0] == ()


@pytest.mark.parametrize("where", ["../elsewhere", "/opt/crates"])
def test_a_source_directory_outside_the_tree_is_said_and_not_protected(
    repo: Repo, where: str
) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write(".cargo/config.toml", SOURCE.format(where))
    repo.commit("a source outside the tree")
    patterns, _, notes = found(repo)
    assert patterns == ()
    assert [note for note in notes if "outside the tree" in note]


def test_a_build_script_under_another_name_is_protected_from_the_manifest(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", 'build = "tools/generate.rs"\n'))
    repo.write("tools/generate.rs", "fn main() {}\n")
    repo.write("crates/inner/Cargo.toml", CRATE.format("inner", 'build = "x.rs"\n'))
    repo.write("crates/inner/x.rs", "fn main() {}\n")
    repo.commit("build scripts")
    patterns, _, _ = found(repo)
    assert patterns == ("tools/generate.rs", "crates/inner/x.rs")


def test_a_proc_macro_crate_in_the_tree_is_protected_with_its_directory(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO))
    repo.write("crates/derive/src/lib.rs", "")
    repo.commit("a proc-macro crate")
    patterns, _, notes = found(repo)
    assert patterns == ("crates/derive/**",)
    assert covers(patterns, "crates/derive/src/new.rs")
    assert notes == []


def test_a_proc_macro_crate_that_is_the_whole_tree_is_said_and_not_protected(
    repo: Repo,
) -> None:
    repo.write("Cargo.toml", CRATE.format("derive", MACRO))
    repo.write("src/lib.rs", "")
    repo.commit("the tree is the macro crate")
    patterns, _, notes = found(repo)
    assert patterns == ()
    assert [note for note in notes if "proc-macro crate at the root" in note]


def test_manifests_that_cannot_be_read_or_say_nothing_add_nothing(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", "build = false\n"))
    repo.write("crates/broken/Cargo.toml", "[package\n")
    repo.write("crates/plain/Cargo.toml", CRATE.format("plain", ""))
    repo.commit("nothing to protect")
    assert found(repo) == ((), [], [])


def test_a_crate_inside_a_vendor_directory_is_not_read(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write("vendor/macros/Cargo.toml", CRATE.format("macros", MACRO + 'build = "b.rs"\n'))
    repo.commit("a vendored macro crate")
    assert found(repo)[0] == ()


def test_init_adds_what_the_manifests_name_to_the_default_protected_paths(
    repo: Repo, tmp_path: Path
) -> None:
    rust = rust_repo(repo)
    rust.write(".cargo/config.toml", SOURCE.format("third_party/crates"))
    rust.write("third_party/crates/itoa/src/lib.rs", "")
    rust.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO))
    rust.write("crates/derive/src/lib.rs", "")
    manifest = rust.root.joinpath("Cargo.toml").read_text()
    rust.write(
        "Cargo.toml", manifest.replace("[dependencies]", 'build = "gen.rs"\n\n[dependencies]')
    )
    rust.commit("the three layouts")

    def fix(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["src/**"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, fix), out, rust.root)
    assert made.problems == []
    for check in acceptance_checks(out):
        pinned = tuple(check["protected_paths"])
        for path in (
            "third_party/crates/itoa/src/lib.rs",
            "crates/derive/src/new.rs",
            "gen.rs",
        ):
            assert covers(pinned, path), (check["id"], path)
        assert not covers(pinned, "src/lib.rs")
    assert prepare(out, rust.root).ready


def test_a_config_is_matched_only_as_whole_path_segments(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write("not.cargo/config.toml", SOURCE.format("elsewhere"))
    repo.write("x/.cargo/config.toml", SOURCE.format("deps"))
    repo.commit("a look-alike")
    assert found(repo)[0] == ("x/deps/**",)


def test_a_config_paths_override_is_protected(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write(".cargo/config.toml", 'paths = ["local/dep", "../outside"]\n')
    repo.commit("a paths override")
    patterns, _, notes = found(repo)
    assert patterns == ("local/dep/**",)
    assert [note for note in notes if "outside the tree" in note]


def test_a_manifest_or_config_that_is_a_link_is_said(repo: Repo) -> None:
    repo.write("real.toml", CRATE.format("app", 'build = "x.rs"\n'))
    repo.write("Cargo.toml", CRATE.format("app", ""))
    (repo.root / "crates").mkdir()
    (repo.root / "crates" / "Cargo.toml").symlink_to("../real.toml")
    (repo.root / ".cargo").mkdir()
    (repo.root / ".cargo" / "config.toml").symlink_to("../real.toml")
    repo.commit("links")
    patterns, _, notes = found(repo)
    assert patterns == ()
    assert [note.split(" is a link")[0] for note in notes if "is a link" in note] == [
        ".cargo/config.toml",
        "crates/Cargo.toml",
    ]


def test_a_proc_macro_library_path_outside_its_crate_is_protected(repo: Repo) -> None:
    lib = MACRO + 'path = "../shared/macros.rs"\n'
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write("crates/derive/Cargo.toml", CRATE.format("derive", lib))
    repo.write("crates/shared/macros.rs", "")
    repo.commit("a macro source elsewhere")
    patterns, _, _ = found(repo)
    assert patterns == ("crates/shared/macros.rs", "crates/derive/**")


def test_a_proc_macro_library_path_inside_its_crate_adds_nothing_more(repo: Repo) -> None:
    repo.write("Cargo.toml", CRATE.format("app", ""))
    repo.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO + 'path = "src/m.rs"\n'))
    repo.commit("a macro source inside")
    assert found(repo)[0] == ("crates/derive/**",)


def test_a_task_that_writes_inside_a_proc_macro_crate_leaves_it_unprotected_and_says_so(
    repo: Repo, tmp_path: Path
) -> None:
    rust = rust_repo(repo)
    rust.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO))
    rust.write("crates/derive/src/lib.rs", "")
    rust.commit("a proc-macro crate")

    def inside(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["crates/derive/src/**"]

    out = tmp_path / "handoff"
    made = initialize(spec_in(tmp_path, inside), out, rust.root)
    assert made.problems == []
    said = [w for w in made.warnings if "may write only crates/derive/src/**" in w]
    assert said, (made.problems, made.warnings)
    assert "replaces all the defaults" in said[0]
    assert "unprotected for this check" in said[0]
    assert "for this task" not in said[0]
    for check in acceptance_checks(out):
        assert not covers(tuple(check["protected_paths"]), "crates/derive/src/lib.rs")
    assert prepare(out, rust.root).ready


def test_a_task_that_writes_only_inside_the_name_defaults_is_still_refused(
    repo: Repo, tmp_path: Path
) -> None:
    rust = rust_repo(repo)
    rust.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO))
    rust.commit("a proc-macro crate")

    def inside(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["Cargo.toml"]

    made = initialize(spec_in(tmp_path, inside), tmp_path / "handoff", rust.root)
    assert [p for p in made.problems if "Cargo.toml" in p]


def test_the_warning_names_the_other_tasks_that_share_the_check(repo: Repo, tmp_path: Path) -> None:
    rust = rust_repo(repo)
    rust.write("crates/derive/Cargo.toml", CRATE.format("derive", MACRO))
    rust.write("crates/derive/src/lib.rs", "")
    rust.commit("a proc-macro crate")

    def two(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["crates/derive/src/**"]
        data["tasks"].append(
            {**copy.deepcopy(data["tasks"][0]), "id": "other", "writable_paths": ["src/**"]}
        )

    made = initialize(spec_in(tmp_path, two), tmp_path / "handoff", rust.root)
    said = [w for w in made.warnings if "may write only crates/derive/src/**" in w]
    assert said, (made.problems, made.warnings)
    assert "and so for the tasks that share it (other)" in said[0]
