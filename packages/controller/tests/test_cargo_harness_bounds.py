"""The manifests of a tree are task-adjacent input: caps on count and bytes, no link followed, no
answer that costs more than time in proportion to the input, and a quiet no judgment past them."""

import os
import time
from pathlib import Path

import pytest
from check_support import definition

from relay_controller.cargo_harness import MAX_MANIFESTS, harness_off
from relay_controller.evidence import incomplete
from relay_domain.environments import RUST

LOGS = Path(__file__).parent / "evidence_logs"
PINNED = ("**/Cargo.toml",)
SECONDS = 5.0
OFF_LIB = '[package]\nname = "m"\n[[test]]\nname = "h"\nharness = false\n'


def write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


def cpu(call: object) -> float:
    started = time.process_time()
    assert callable(call)
    call()
    return time.process_time() - started


def test_a_vendored_workspace_member_is_read_and_its_target_exempted(tmp_path: Path) -> None:
    """The log is a real run: cargo tests vendor/m, whose target has its harness off."""
    write(tmp_path, "Cargo.toml", '[workspace]\nmembers = ["crates/a", "vendor/m"]\n')
    write(tmp_path, "crates/a/Cargo.toml", '[package]\nname = "a"\n')
    write(tmp_path, "vendor/m/Cargo.toml", OFF_LIB)
    assert harness_off(tmp_path, PINNED) == frozenset({"tests/h.rs", "tests/h/main.rs"})
    stored = tmp_path / "log"
    stored.write_bytes((LOGS / "cargo_workspace_vendored_member.log").read_bytes())
    check = definition("cargo", "test", environment=RUST, protected_paths=PINNED)
    assert incomplete(check, tmp_path, stored, lambda _: None) is None
    write(tmp_path, "Cargo.toml", '[workspace]\nmembers = ["crates/a"]\n')
    assert incomplete(check, tmp_path, stored, lambda _: None) is not None


def test_a_vendor_directory_that_is_not_a_member_does_not_turn_judging_off(tmp_path: Path) -> None:
    write(tmp_path, "Cargo.toml", '[workspace]\nmembers = ["crates/a"]\n')
    write(tmp_path, "crates/a/Cargo.toml", '[package]\nname = "a"\n')
    write(tmp_path, "vendor/m/Cargo.toml", OFF_LIB)
    assert harness_off(tmp_path, ()) == frozenset()


@pytest.mark.parametrize("members", ['["/etc/vendor/*"]', '["../vendor/m"]', '["vendor/../x"]'])
def test_a_member_pattern_that_leaves_the_tree_gives_no_judgment(
    tmp_path: Path, members: str
) -> None:
    write(tmp_path, "Cargo.toml", f"[workspace]\nmembers = {members}\n")
    assert harness_off(tmp_path, PINNED) is None


def test_a_manifest_that_is_a_link_gives_no_judgment(tmp_path: Path) -> None:
    write(tmp_path, "real/Cargo.toml", OFF_LIB)
    (tmp_path / "Cargo.toml").symlink_to(tmp_path / "real" / "Cargo.toml")
    assert harness_off(tmp_path, PINNED) is None


def test_a_manifest_that_is_not_a_regular_file_gives_no_judgment(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "Cargo.toml")
    assert harness_off(tmp_path, PINNED) is None


def test_deeply_nested_values_give_no_judgment_and_no_error(tmp_path: Path) -> None:
    deep = "a = " + "[" * 100_000 + "]" * 100_000
    write(
        tmp_path,
        "Cargo.toml",
        f'[package]\nname = "x"\n[[test]]\nname = "t"\nharness = false\n{deep}\n',
    )
    assert harness_off(tmp_path, PINNED) is None


def test_more_manifests_than_the_cap_give_no_judgment(tmp_path: Path) -> None:
    for number in range(MAX_MANIFESTS + 1):
        write(tmp_path, f"c{number}/Cargo.toml", '[package]\nname = "c"\n')
    assert harness_off(tmp_path, PINNED) is None


def test_an_absolute_target_path_gives_no_judgment(tmp_path: Path) -> None:
    write(
        tmp_path,
        "Cargo.toml",
        '[[test]]\nname = "t"\nharness = false\npath = "/etc/passwd"\n',
    )
    assert harness_off(tmp_path, PINNED) is None


def test_manifests_past_the_byte_cap_give_no_judgment_and_cost_little(tmp_path: Path) -> None:
    body = "".join(f"k{number} = [{', '.join(map(str, range(40)))}]\n" for number in range(3000))
    text = '[package]\nname = "p"\n[dependencies]\n# harness\n' + body
    for number in range(60):
        write(tmp_path, f"c{number}/Cargo.toml", text)
    assert harness_off(tmp_path, PINNED) is None
    assert cpu(lambda: harness_off(tmp_path, PINNED)) < SECONDS


def test_hundreds_of_crates_with_their_own_exempt_targets_are_judged_quickly(
    tmp_path: Path,
) -> None:
    for number in range(600):
        write(
            tmp_path,
            f"c{number}/Cargo.toml",
            f'[package]\nname = "c{number}"\n[[test]]\nname = "t{number}"\nharness = false\n',
        )
        write(tmp_path, f"c{number}/src/lib.rs", "")
    found = harness_off(tmp_path, PINNED)
    assert found is not None
    assert len(found) == 1200
    assert cpu(lambda: harness_off(tmp_path, PINNED)) < SECONDS


def test_hundreds_of_crates_that_share_an_exempt_lib_give_no_judgment_when_one_does_not(
    tmp_path: Path,
) -> None:
    for number in range(300):
        harness = "[lib]\nharness = false\n" if number else ""
        write(tmp_path, f"c{number}/Cargo.toml", f'[package]\nname = "c{number}"\n{harness}')
        write(tmp_path, f"c{number}/src/lib.rs", "")
    assert harness_off(tmp_path, PINNED) is None
