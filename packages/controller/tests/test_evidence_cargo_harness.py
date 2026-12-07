"""Which cargo targets a manifest turns the harness off for, against a log the real image wrote."""

from pathlib import Path

import pytest
from check_support import definition

from relay_controller.evidence import incomplete
from relay_controller.evidence_cargo import MAX_MANIFEST_BYTES, harness_off
from relay_controller.evidence_cargo import incomplete as report_incomplete
from relay_domain.environments import RUST

LOGS = Path(__file__).parent / "evidence_logs"
OFF = '[package]\nname = "toy"\n\n[[test]]\nname = "custom"\nharness = false\n'
PINNED = ("**/Cargo.toml",)
MEMBER_A = (
    '[package]\nname = "a-b"\n[[test]]\nname = "my-custom"\nharness = false\n'
    '[[test]]\n"name" = "quoted"\n"harness" = false\npath = "../shared/./quoted.rs"\n'
)


def judged(tmp_path: Path, manifest: str, protected: tuple[str, ...], log: str) -> str | None:
    (tmp_path / "Cargo.toml").write_text(manifest)
    stored = tmp_path / "log"
    stored.write_bytes((LOGS / f"{log}.log").read_bytes())
    check = definition("cargo", "test", environment=RUST, protected_paths=protected)
    return incomplete(check, tmp_path, stored, lambda _: None)


def workspace(root: Path, member: str = MEMBER_A) -> Path:
    """The tree the real workspace logs were written from."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/a-b", "crates/c d"]\n',
        "crates/a-b/Cargo.toml": member,
        "crates/a-b/src/lib.rs": "",
        "crates/a-b/tests/my-custom.rs": "",
        "crates/shared/quoted.rs": "",
        "crates/c d/Cargo.toml": '[package]\nname = "c-d"\n',
        "crates/c d/src/lib.rs": "",
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def judged_workspace(tmp_path: Path, log: str, member: str = MEMBER_A) -> str | None:
    tree = workspace(tmp_path / "tree", member)
    stored = tmp_path / "log"
    stored.write_bytes((LOGS / f"{log}.log").read_bytes())
    check = definition("cargo", "test", environment=RUST, protected_paths=PINNED)
    return incomplete(check, tree, stored, lambda _: None)


def test_a_pinned_manifest_exempts_only_the_target_that_sets_it(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(OFF)
    assert harness_off(tmp_path, PINNED) == frozenset({"tests/custom.rs", "tests/custom/main.rs"})
    assert judged(tmp_path, OFF, PINNED, "cargo_harnessless_test") is None


def test_the_exempt_binaries_are_not_counted_and_the_others_still_are(tmp_path: Path) -> None:
    """The real log has two harness-less binaries and a lib that exited before its harness."""
    exempt = judged_workspace(tmp_path / "a", "cargo_workspace_exit")
    assert exempt == "cargo test started 4 test binaries and its output shows 3 test result lines"
    nothing = judged_workspace(tmp_path / "b", "cargo_workspace_exit", '[package]\nname = "a-b"\n')
    assert nothing == "cargo test started 6 test binaries and its output shows 3 test result lines"


def test_a_target_directory_with_a_space_is_read(tmp_path: Path) -> None:
    assert "/tmp/target dir/debug" in (LOGS / "cargo_workspace_spaced_target.log").read_text()
    assert judged_workspace(tmp_path, "cargo_workspace_spaced_target") is None


def test_a_running_line_that_does_not_read_as_a_path_and_a_binary_gives_no_judgment() -> None:
    text = "     Running tests/a.rs\n     Running unittests src/lib.rs (/t/x)\n"
    assert report_incomplete(text, frozenset({"tests/other.rs"})) is None
    assert report_incomplete(text) is not None


def test_a_manifest_the_task_may_write_gives_no_judgment_only_for_a_real_setting(
    tmp_path: Path,
) -> None:
    assert judged(tmp_path, OFF, ("tests/**",), "cargo_harnessless_test") is None
    assert harness_off(tmp_path, ()) is None


@pytest.mark.parametrize(
    "manifest",
    [
        '[package]\nname = "toy"\n',
        '[package]\nname = "toy"\n[dependencies]\ntest-harness = "1"\n',
        '[package]\nname = "toy"\n# harness = false\n[[test]]\nname = "a"\nharness = true\n',
        '[package]\nname = "toy"\n[package.metadata.x]\nharness = false\n',
    ],
)
def test_a_word_or_a_setting_that_changes_nothing_does_not_turn_judging_off(
    tmp_path: Path, manifest: str
) -> None:
    (tmp_path / "Cargo.toml").write_text(manifest)
    assert harness_off(tmp_path, ()) == frozenset()
    assert judged(tmp_path, manifest, (), "cargo_harnessless_test") is not None


@pytest.mark.parametrize(
    "manifest",
    [
        "[[test]]\nharness = false\n",
        "[[test]\nharness = false\n",
        "x" * (MAX_MANIFEST_BYTES + 1) + "\nharness",
    ],
    ids=["unnamed target", "not toml", "past the size cap"],
)
def test_a_setting_that_cannot_be_read_gives_no_judgment(tmp_path: Path, manifest: str) -> None:
    (tmp_path / "Cargo.toml").write_text(manifest)
    assert harness_off(tmp_path, PINNED) is None


def test_every_kind_of_target_and_an_explicit_path_are_named(tmp_path: Path) -> None:
    (tmp_path / "crates" / "a").mkdir(parents=True)
    (tmp_path / "crates" / "a" / "Cargo.toml").write_text(
        '[package]\nname = "a"\n[lib]\nharness = false\n'
        '[[bin]]\nname = "a"\nharness = false\n'
        '[[bin]]\nname = "tool"\nharness = false\npath = "tools/tool.rs"\n'
        '[[bench]]\nname = "speed"\nharness = false\n'
        '[[test]]\nname = "up"\nharness = false\npath = "../shared/./up.rs"\n'
    )
    assert harness_off(tmp_path, PINNED) == frozenset(
        {
            "src/lib.rs",
            "src/main.rs",
            "src/bin/a.rs",
            "src/bin/a/main.rs",
            "tools/tool.rs",
            "benches/speed.rs",
            "benches/speed/main.rs",
            "../shared/up.rs",
        }
    )


def test_a_quoted_key_is_read_from_the_parsed_tables(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text('[[test]]\n"name" = "q"\n"harness" = false\n')
    assert harness_off(tmp_path, PINNED) == frozenset({"tests/q.rs", "tests/q/main.rs"})


def test_a_workspace_with_a_virtual_manifest_is_judged_from_its_real_log(tmp_path: Path) -> None:
    """Cargo prints each path relative to its own package, and no package name."""
    assert judged_workspace(tmp_path / "a", "cargo_workspace_harnessless") is None
    bare = '[package]\nname = "a-b"\n'
    assert judged_workspace(tmp_path / "b", "cargo_workspace_harnessless", bare) is not None


def test_a_lib_with_its_harness_off_in_one_package_gives_no_judgment_while_another_has_a_lib(
    tmp_path: Path,
) -> None:
    tree = workspace(tmp_path, '[package]\nname = "a-b"\n[lib]\nharness = false\n')
    assert (tree / "crates" / "c d" / "src" / "lib.rs").is_file()
    assert harness_off(tree, PINNED) is None


def test_a_path_outside_a_package_is_shared_only_when_another_manifest_names_it(
    tmp_path: Path,
) -> None:
    tree = workspace(tmp_path)
    assert harness_off(tree, PINNED) is not None
    other = '[package]\nname = "c-d"\n[[test]]\nname = "x"\npath = "../shared/quoted.rs"\n'
    (tree / "crates" / "c d" / "Cargo.toml").write_text(other)
    assert harness_off(tree, PINNED) is None
