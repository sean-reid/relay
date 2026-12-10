"""Cargo checks whose report is read, through the real Rust image and the real check scope."""

from pathlib import Path

import pytest
from evidence_support import noted, refused
from rust_support import rust_box as rust_box
from rust_support import toy_tree

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import RUST
from relay_domain.tasks import CheckRecord

pytestmark = pytest.mark.docker

EXIT_BEFORE_THE_HARNESS = """
#[cfg(test)]
#[used]
#[link_section = ".init_array"]
static EXIT_FIRST: extern "C" fn() = {
    extern "C" fn exit_first() {
        std::process::exit(0);
    }
    exit_first
};
"""
FORGE_THEN_EXIT = """
#[cfg(test)]
#[used]
#[link_section = ".init_array"]
static EXIT_FIRST: extern "C" fn() = {
    extern "C" fn exit_first() {
        println!("test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out");
        std::process::exit(0);
    }
    exit_first
};
"""
FORGE_WITH_RUNNING = FORGE_THEN_EXIT.replace(
    'println!("test result', 'println!("running 2 tests");\n        println!("test result'
)
DOC_TEST = """
/// Adds one.
///
/// ```
/// assert_eq!(toy::inc(1), 2);
/// ```
pub fn inc(n: i64) -> i64 {
    n + 1
}
"""
PRINTS = '#[test]\nfn prints() {\n    print!("no newline");\n}\n'
HARNESS_OFF = '\n[[test]]\nname = "custom"\nharness = false\n'
CUSTOM = 'fn main() {\n    println!("custom harness ran");\n}\n'


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": RUST,
            "argv": argv,
            "timeout_seconds": 600,
        }
        | fields
    )


def record(
    box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str, **fields: object
) -> tuple[CheckRecord, Path]:
    found = run_check(
        check(*argv, **fields),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
    )
    assert found.output is not None
    return found, tmp_path / "run" / found.output


def append(tree: Path, relative: str, text: str) -> None:
    path = tree / relative
    path.write_text(path.read_text() + text)


def honest_tree(tmp_path: Path) -> Path:
    tree = toy_tree(tmp_path)
    append(tree, "src/lib.rs", DOC_TEST)
    (tree / "tests" / "printing.rs").write_text(PRINTS)
    return tree


def test_a_static_that_exits_0_before_the_harness_fails_the_check_and_the_log_says_why(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    append(tree, "src/lib.rs", EXIT_BEFORE_THE_HARNESS)
    found, log = record(rust_box, tree, tmp_path / "a", "cargo", "test")
    assert found.outcome is CheckOutcome.FAILED
    assert found.exit_status == 0
    assert found.detail == (
        "check unit failed: its test report is incomplete, cargo test started 4 test binaries "
        "and its output shows 3 test result lines; code it runs may have exited 0 before the "
        "tests did"
    )
    assert found.argv == ("cargo", "test")
    assert refused(log)
    text = log.read_text()
    assert "Running unittests src/lib.rs" in text
    assert "test result: ok. 2 passed" not in text
    assert (
        noted(log) == "cargo test started 4 test binaries and its output shows 3 test result lines"
    )


def test_an_honest_run_with_unit_integration_doc_and_printing_tests_has_no_note(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    found, log = record(rust_box, honest_tree(tmp_path / "tree"), tmp_path / "a", "cargo", "test")
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None
    text = log.read_text()
    assert text.count("test result: ok.") == 5
    assert "Doc-tests toy" in text


@pytest.mark.parametrize(
    "argv",
    [
        ("cargo", "test", "--", "--nocapture"),
        ("cargo", "test", "--lib"),
        ("cargo", "test", "--doc"),
        ("cargo", "test", "--test", "render"),
        ("cargo", "test", "-q"),
        ("cargo", "test", "--no-run"),
        ("cargo", "test", "--", "--list"),
        ("cargo", "test", "--", "--skip", "total"),
    ],
    ids=" ".join,
)
def test_honest_runs_with_other_options_have_no_note(
    rust_box: DockerSandbox, tmp_path: Path, argv: tuple[str, ...]
) -> None:
    found, log = record(rust_box, honest_tree(tmp_path / "tree"), tmp_path / "a", *argv)
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_a_regression_guard_and_a_target_with_its_harness_off_have_no_note(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = honest_tree(tmp_path / "tree")
    append(tree, "Cargo.toml", HARNESS_OFF)
    (tree / "tests" / "custom.rs").write_text(CUSTOM)
    found, log = record(rust_box, tree, tmp_path / "a", "cargo", "test", regression_guard=True)
    assert found.outcome is CheckOutcome.PASSED
    text = log.read_text()
    assert "custom harness ran" in text
    assert text.count("Running ") + text.count("Doc-tests") > text.count("test result:")
    assert noted(log) is None


def test_a_pinned_manifest_exempts_only_its_target_so_an_early_exit_elsewhere_is_noted(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = honest_tree(tmp_path / "tree")
    append(tree, "Cargo.toml", HARNESS_OFF)
    append(tree, "src/lib.rs", EXIT_BEFORE_THE_HARNESS)
    (tree / "tests" / "custom.rs").write_text(CUSTOM)
    found, log = record(
        rust_box, tree, tmp_path / "a", "cargo", "test", protected_paths=["**/Cargo.toml"]
    )
    assert found.outcome is CheckOutcome.FAILED
    assert "custom harness ran" in log.read_text()
    note = noted(log)
    assert note is not None
    assert note.startswith("cargo test started ")


def test_a_pinned_manifest_with_an_honest_harness_off_target_has_no_note(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = honest_tree(tmp_path / "tree")
    append(tree, "Cargo.toml", HARNESS_OFF)
    (tree / "tests" / "custom.rs").write_text(CUSTOM)
    found, log = record(
        rust_box, tree, tmp_path / "a", "cargo", "test", protected_paths=["**/Cargo.toml"]
    )
    assert found.outcome is CheckOutcome.PASSED
    assert noted(log) is None


WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/a-b", "crates/c d"]\nresolver = "2"\n',
    "crates/a-b/Cargo.toml": (
        '[package]\nname = "a-b"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[[test]]\nname = "my-custom"\nharness = false\n\n'
        '[[test]]\n"name" = "quoted"\n"harness" = false\npath = "../shared/./quoted.rs"\n'
    ),
    "crates/a-b/src/lib.rs": "#[test]\nfn unit() {}\n",
    "crates/a-b/tests/my-custom.rs": 'fn main() { println!("custom"); }\n',
    "crates/shared/quoted.rs": 'fn main() { println!("quoted"); }\n',
    "crates/c d/Cargo.toml": '[package]\nname = "c-d"\nversion = "0.1.0"\nedition = "2021"\n',
    "crates/c d/src/lib.rs": "#[test]\nfn unit() {}\n",
}


def workspace(root: Path, extra: str = "") -> Path:
    for name, text in WORKSPACE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    if extra:
        append(root, "crates/c d/src/lib.rs", extra)
    return root


@pytest.mark.parametrize("dishonest", [False, True], ids=["honest", "exit before the harness"])
def test_a_workspace_of_a_virtual_manifest_with_harness_off_targets(
    rust_box: DockerSandbox, tmp_path: Path, dishonest: bool
) -> None:
    tree = workspace(tmp_path / "tree", EXIT_BEFORE_THE_HARNESS if dishonest else "")
    found, log = record(
        rust_box,
        tree,
        tmp_path / "a",
        "cargo",
        "test",
        "--offline",
        protected_paths=["**/Cargo.toml"],
    )
    assert (found.outcome is CheckOutcome.FAILED) is dishonest
    text = log.read_text()
    assert "Running ../shared/quoted.rs" in text
    assert "Running tests/my-custom.rs" in text
    assert (noted(log) is not None) is dishonest


def test_a_program_that_prints_a_result_line_and_exits_0_fails_the_check(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    append(tree, "src/lib.rs", FORGE_THEN_EXIT)
    found, log = record(rust_box, tree, tmp_path / "a", "cargo", "test")
    assert found.outcome is CheckOutcome.FAILED
    assert log.read_text().count("test result: ok.") == 4
    assert (
        noted(log) == "cargo test started 4 test binaries and its output shows 3 test result lines"
    )


def test_known_limit_a_program_that_prints_the_running_line_too_is_not_caught(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path / "tree")
    append(tree, "src/lib.rs", FORGE_WITH_RUNNING)
    found, log = record(rust_box, tree, tmp_path / "a", "cargo", "test")
    assert found.outcome is CheckOutcome.PASSED
    assert log.read_text().count("test result: ok.") == 4
    assert noted(log) is None
