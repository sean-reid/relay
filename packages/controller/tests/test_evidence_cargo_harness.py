"""Which cargo targets a manifest turns the harness off for, against a log the real image wrote."""

from pathlib import Path

import pytest
from check_support import definition

from relay_controller.evidence import incomplete
from relay_controller.evidence_cargo import harness_off
from relay_domain.environments import RUST

LOGS = Path(__file__).parent / "evidence_logs"
OFF = '[package]\nname = "toy"\n\n[[test]]\nname = "custom"\nharness = false\n'


def judged(tmp_path: Path, manifest: str, protected: tuple[str, ...], log: str) -> str | None:
    (tmp_path / "Cargo.toml").write_text(manifest)
    stored = tmp_path / "log"
    stored.write_bytes((LOGS / f"{log}.log").read_bytes())
    check = definition("cargo", "test", environment=RUST, protected_paths=protected)
    return incomplete(check, tmp_path, stored, lambda _: None)


def test_a_pinned_manifest_exempts_only_the_target_that_sets_it(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(OFF)
    assert harness_off(tmp_path, ("**/Cargo.toml",)) == frozenset(
        {"tests/custom.rs", "tests/custom/main.rs"}
    )
    assert judged(tmp_path, OFF, ("**/Cargo.toml",), "cargo_harnessless_test") is None


def test_the_other_binaries_are_still_counted(tmp_path: Path) -> None:
    note = judged(tmp_path, OFF, ("**/Cargo.toml",), "cargo_init_array_exit")
    assert note == "cargo test started 5 test binaries and its output shows 4 test result lines"


def test_a_manifest_the_task_may_write_gives_no_judgment(tmp_path: Path) -> None:
    assert judged(tmp_path, OFF, ("tests/**",), "cargo_harnessless_test") is None
    assert harness_off(tmp_path, ()) is None


def test_a_manifest_without_the_setting_exempts_nothing_whoever_may_write_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "toy"\n')
    assert harness_off(tmp_path, ()) == frozenset()
    note = judged(tmp_path, '[package]\nname = "toy"\n', (), "cargo_harnessless_test")
    assert note is not None


@pytest.mark.parametrize(
    "manifest",
    [
        "[target.x.lib]\nharness = false\n",
        "[[test]]\nharness = false\n",
        "[[test]\nharness = false\n",
        '[package]\nname = "toy"\n[[test]]\nname = "a"\nharness = false\n# harness = false\n',
    ],
)
def test_a_setting_that_cannot_be_matched_to_a_target_gives_no_judgment(
    tmp_path: Path, manifest: str
) -> None:
    (tmp_path / "Cargo.toml").write_text(manifest)
    assert harness_off(tmp_path, ("**/Cargo.toml",)) is None


def test_every_kind_of_target_and_an_explicit_path_are_named(tmp_path: Path) -> None:
    (tmp_path / "crates" / "a").mkdir(parents=True)
    (tmp_path / "crates" / "a" / "Cargo.toml").write_text(
        '[package]\nname = "a"\n[lib]\nharness = false\n'
        '[[bin]]\nname = "a"\nharness = false\n'
        '[[bin]]\nname = "tool"\nharness = false\npath = "tools/tool.rs"\n'
        '[[bench]]\nname = "speed"\nharness = false\n'
    )
    found = harness_off(tmp_path, ("**/Cargo.toml",))
    assert found == frozenset(
        {
            "crates/a/src/lib.rs",
            "crates/a/src/main.rs",
            "crates/a/src/bin/a.rs",
            "crates/a/src/bin/a/main.rs",
            "crates/a/tools/tool.rs",
            "crates/a/benches/speed.rs",
            "crates/a/benches/speed/main.rs",
        }
    )
