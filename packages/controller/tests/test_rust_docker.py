"""The Rust image built through the real build path, and the toy crate in its real sandbox."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from rust_support import RUST, run, toy_tree
from rust_support import rust_box as rust_box

from relay_controller.checks import run_check
from relay_controller.container import PATH, DockerSandbox, RefusedError
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome

pytestmark = pytest.mark.docker

TOOLCHAIN = """
set -e
cargo --version | grep -q '^cargo 1.100.1 '
rustc --version | grep -q '^rustc 1.100.1 '
cargo clippy --version | grep -q '^clippy '
cargo fmt --version | grep -q '^rustfmt '
test "$(command -v cargo)" = /usr/local/bin/cargo
test "$(command -v rustdoc)" = /usr/local/bin/rustdoc
test -x "$(command -v cc)"
cargo build
cargo clippy --all-targets -- -D warnings
cargo fmt --check
cargo test
test "$(cargo run -q -- hi there)" = "$(printf 'HI!\\nTHERE!')"
test -d /tmp/target/debug
test ! -e target
if touch /opt/rust/unwritable 2>/dev/null; then exit 1; fi
echo "$PATH"
"""
CONFIG = "[source.crates-io]\nreplace-with = 'vendored-sources'\n"
VENDORED = "[source.vendored-sources]\ndirectory = 'vendor'\n"


def add_dependency(tree: Path, line: str) -> None:
    manifest = tree / "Cargo.toml"
    manifest.write_text(manifest.read_text() + line)


NOT_VENDORED = [
    (
        "a crate no vendored source provides",
        lambda tree: add_dependency(tree, 'serde = "1"\n'),
        "cargo build",
        "no matching package named `serde` found\nlocation searched: directory source",
    ),
    (
        "a newer version than the vendored one",
        lambda tree: (tree / "Cargo.toml").write_text(
            (tree / "Cargo.toml").read_text().replace('itoa = "1"', 'itoa = "2"')
        ),
        "cargo build",
        "candidate versions found which didn't match: 1.0.19",
    ),
    (
        "a missing vendor tree",
        lambda tree: shutil.rmtree(tree / "vendor"),
        "cargo build",
        "failed to read root of directory source",
    ),
    (
        "no source replacement at all",
        lambda tree: (tree / ".cargo" / "config.toml").unlink(),
        "cargo build",
        "no matching package named `itoa` found\nlocation searched: crates.io index",
    ),
    (
        "a crate added from the command line",
        lambda tree: None,
        "cargo add serde",
        "the crate `serde` could not be found in registry index",
    ),
]


def test_the_toy_crate_builds_lints_and_tests_offline_under_the_fixed_path(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    status, log = run(rust_box, toy_tree(tmp_path), TOOLCHAIN, tmp_path, seconds=300)
    assert (status, log.splitlines()[-1]) == (0, PATH), log


@pytest.mark.parametrize(
    ("what", "edit", "command", "message"), NOT_VENDORED, ids=[case[0] for case in NOT_VENDORED]
)
def test_a_crate_that_is_not_vendored_fails_at_once_with_the_error_the_note_describes(
    rust_box: DockerSandbox,
    tmp_path: Path,
    what: str,
    edit: Callable[[Path], object],
    command: str,
    message: str,
) -> None:
    tree = toy_tree(tmp_path)
    edit(tree)
    status, log = run(rust_box, tree, command, tmp_path, seconds=60)
    assert status == 101, log
    assert message in log, log
    assert "Updating" not in log
    assert "Downloading" not in log


def test_the_cargo_and_rustc_in_the_tree_never_shadow_the_ones_in_the_image(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    for name in (
        "cargo",
        "rustc",
        "rustdoc",
        "cc",
        "bin/cargo",
        "vendor/rustc",
        "target/debug/cargo",
    ):
        fake = tree / name
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text("#!/bin/sh\necho shadowed\n")
        fake.chmod(0o755)
    script = (
        'test "$(command -v cargo)" = /usr/local/bin/cargo; '
        'test "$(command -v rustc)" = /usr/local/bin/rustc; '
        "cargo --version; rustc --version; cargo build"
    )
    status, log = run(rust_box, tree, script, tmp_path)
    assert status == 0, log
    assert "cargo 1.100.1" in log
    assert "rustc 1.100.1" in log
    assert "shadowed" not in log
    definition = CheckDefinition.model_validate(
        {
            "id": "version",
            "adapter": "command",
            "version": 1,
            "environment": RUST,
            "argv": ["cargo", "--version"],
            "timeout_seconds": 60,
        }
    )
    record = run_check(
        definition, tree, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(rust_box)
    )
    assert record.outcome is CheckOutcome.PASSED
    assert "shadowed" not in (tmp_path / "run" / "evidence" / "version.log").read_text()


def test_a_target_directory_built_in_the_tree_loses_the_attempt_for_its_hard_links(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    before = sorted(path.relative_to(tree).as_posix() for path in tree.rglob("*"))
    with pytest.raises(RefusedError, match=r"^target/debug/\S+ is a hard link$"):
        run(rust_box, tree, "cargo build --target-dir target", tmp_path)
    assert sorted(path.relative_to(tree).as_posix() for path in tree.rglob("*")) == before


def test_a_target_directory_with_nothing_linked_in_it_is_kept_so_only_building_into_it_loses_the_attempt(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    status, _ = run(rust_box, tree, "mkdir -p target && echo kept > target/note.txt", tmp_path)
    assert status == 0
    assert (tree / "target" / "note.txt").read_text() == "kept\n"
