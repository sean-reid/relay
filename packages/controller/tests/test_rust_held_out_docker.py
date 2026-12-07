"""Held-out Rust tests in their own test target, run through the real Rust sandbox and prove."""

from pathlib import Path

import pytest
from prompt_support import leaked_from, next_prompt
from rust_handoff import ASSERTION_STUB, COMPILE_STUB, PATTERN, rust_handoff, rust_repo
from rust_support import HELD_OUT, RUST, toy_tree
from rust_support import rust_box as rust_box

from relay_controller import held_out
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove import prove
from relay_controller.prove_report import Report
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.proof import Strength
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

LANDING = {"tests/holdout.rs": HELD_OUT / "tests" / "holdout.rs"}
FAILED_TESTS = [
    f"failed: {name}"
    for name in (
        "total_of_nothing_is_zero",
        "total_counts_negatives",
        "shout_of_nothing_is_a_bang",
    )
]
BROKEN_TEST = "#[test]\nfn broken() {\n"
READS_THE_HELD_OUT_FILE = ASSERTION_STUB.replace(
    "pub fn total(xs: &[i64]) -> i64 {\n",
    "pub fn total(xs: &[i64]) -> i64 {\n"
    '    if let Ok(text) = std::fs::read_to_string("tests/holdout.rs") {\n'
    "        for line in text.lines() {\n"
    '            println!("test {} ... FAILED", line.replace(\' \', "_"));\n'
    "        }\n"
    '        println!("test total_counts_negatives00ff ... FAILED");\n'
    "    }\n",
)


def check(*argv: str, **fields: object) -> CheckDefinition:
    return CheckDefinition.model_validate(
        {
            "id": "held",
            "adapter": "command",
            "version": 1,
            "environment": RUST,
            "argv": argv,
            "timeout_seconds": 600,
        }
        | fields
    )


UNIT = ("cargo", "test")
HELD = ("cargo", "test", "--test", "holdout")
HELD_FIELDS = {"held_out": "held", "feedback_pattern": PATTERN}


def record(
    box: DockerSandbox, tree: Path, tmp_path: Path, *argv: str, **fields: object
) -> CheckRecord:
    held = {"held": LANDING} if "held_out" in fields else None
    return run_check(
        check(*argv, **fields),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(box),
        held,
    )


def log_of(tmp_path: Path, found: CheckRecord) -> str:
    assert found.output is not None
    return (tmp_path / "run" / found.output).read_text()


def test_the_committed_check_fails_for_a_stub_and_passes_for_a_correct_crate(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(ASSERTION_STUB)
    failed = record(rust_box, stub, tmp_path / "a", *UNIT, id="unit")
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 101)
    assert "test tests::total_adds ... FAILED" in log_of(tmp_path / "a", failed)
    passed = record(rust_box, toy_tree(tmp_path / "good"), tmp_path / "b", *UNIT, id="unit")
    assert passed.outcome is CheckOutcome.PASSED


def test_a_held_out_test_fails_for_a_stub_with_test_names_and_passes_for_a_correct_crate(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(ASSERTION_STUB)
    failed = record(rust_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 101)
    assert failed.detail is not None
    assert failed.detail.splitlines()[0] == "held-out check held failed"
    assert failed.detail.splitlines()[1:] == FAILED_TESTS
    assert "left: " in log_of(tmp_path / "a", failed)
    assert not (stub / "tests" / "holdout.rs").exists()
    good = toy_tree(tmp_path / "good")
    passed = record(rust_box, good, tmp_path / "b", *HELD, **HELD_FIELDS)
    assert passed.outcome is CheckOutcome.PASSED
    assert not (good / "tests" / "holdout.rs").exists()


def test_code_that_prints_the_held_out_file_in_the_patterns_shape_is_not_shown_to_the_next_attempt(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(READS_THE_HELD_OUT_FILE)
    failed = record(rust_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert failed.outcome is CheckOutcome.FAILED
    source = LANDING["tests/holdout.rs"].read_text()
    printed = held_out.try_matches(PATTERN, log_of(tmp_path / "a", failed).encode())
    assert printed is not None
    assert leaked_from("\n".join(printed[0]), source)
    assert failed.detail is not None
    unnamed = len({line for line in source.splitlines() if line.strip()}) + 1
    assert failed.detail.splitlines() == [
        "held-out check held failed",
        *FAILED_TESTS,
        f"and {unnamed} other matches not tied to a test name",
    ]
    assert leaked_from(next_prompt(failed), source) == []


MACROS = {
    "harness/Cargo.toml": (
        '[package]\nname = "harness"\nversion = "0.1.0"\nedition = "2021"\n\n'
        "[lib]\nproc-macro = true\n"
    ),
    "harness/src/lib.rs": (
        "use proc_macro::TokenStream;\n\n"
        "#[proc_macro_attribute]\npub fn test(_: TokenStream, item: TokenStream) -> TokenStream {\n"
        '    let text = item.to_string().replacen("async ", "", 1).replacen("unsafe ", "", 1);\n'
        '    format!("#[test] {text}").parse().unwrap()\n}\n\n'
        "fn cases(item: TokenStream) -> TokenStream {\n"
        "    let text = item.to_string();\n"
        "    let name = text.trim_start_matches(\"fn \").split('(').next().unwrap().trim();\n"
        '    format!("{text} mod {name} {{ #[test] fn case_1() {{ super::{name}(1) }} }}")\n'
        "        .parse()\n        .unwrap()\n}\n\n"
        "#[proc_macro_attribute]\npub fn rstest(_: TokenStream, item: TokenStream) -> TokenStream {\n"
        "    cases(item)\n}\n\n"
        "#[proc_macro_attribute]\npub fn test_case(_: TokenStream, item: TokenStream) -> TokenStream {\n"
        "    cases(item)\n}\n"
    ),
}
OTHER_ATTRIBUTES = (
    "use harness::{rstest, test_case};\n\n"
    "#[harness::test]\nasync fn waits_for_nothing() {\n    assert_eq!(toy::total(&[]), 0);\n}\n\n"
    "#[rstest]\nfn adds_one(n: i64) {\n    assert_eq!(toy::total(&[n]), n + 100);\n}\n\n"
    "#[test_case]\nfn adds_two(n: i64) {\n    assert_eq!(toy::total(&[n]), n + 200);\n}\n\n"
    '#[harness::test]\nunsafe fn shouts_nothing() {\n    assert_eq!(toy::shout(""), "!");\n}\n'
)


def test_tests_behind_other_attributes_are_shown_by_their_declared_name(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(ASSERTION_STUB)
    for path, text in MACROS.items():
        (stub / path).parent.mkdir(parents=True, exist_ok=True)
        (stub / path).write_text(text)
    manifest = stub / "Cargo.toml"
    manifest.write_text(
        manifest.read_text() + '\n[dev-dependencies]\nharness = { path = "harness" }\n'
    )
    held = tmp_path / "attributes.rs"
    held.write_text(OTHER_ATTRIBUTES)
    check_ = check("cargo", "test", "--test", "attributes", **HELD_FIELDS)
    found = run_check(
        check_,
        stub,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(rust_box),
        {"held": {"tests/attributes.rs": held}},
    )
    assert found.outcome is CheckOutcome.FAILED
    log = log_of(tmp_path, found)
    before = held_out.try_matches(PATTERN, log.encode())
    assert before is not None
    assert sorted(before[0]) == [
        "test adds_one::case_1 ... FAILED",
        "test adds_two::case_1 ... FAILED",
        "test shouts_nothing ... FAILED",
        "test waits_for_nothing ... FAILED",
    ]
    assert found.detail.splitlines() == [
        "held-out check held failed",
        "failed: waits_for_nothing",
        "failed: adds_one",
        "failed: adds_two",
        "failed: shouts_nothing",
    ]


def test_a_test_inside_a_module_is_shown_by_its_path_in_the_target_and_not_after_another_path(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(ASSERTION_STUB)
    held = tmp_path / "nested.rs"
    held.write_text(
        "mod inner {\n    #[test]\n    fn deep_fails() {\n"
        "        assert_eq!(toy::total(&[]), 0);\n    }\n}\n\n"
        "#[test]\nfn top_fails() {\n    assert_eq!(toy::total(&[]), 0);\n}\n"
    )
    found = run_check(
        check("cargo", "test", "--test", "nested", **HELD_FIELDS),
        stub,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        ContainerRunner(rust_box),
        {"held": {"tests/nested.rs": held}},
    )
    log = log_of(tmp_path, found)
    assert "test inner::deep_fails ... FAILED" in log
    assert "test top_fails ... FAILED" in log
    assert found.detail.splitlines() == [
        "held-out check held failed",
        "failed: inner::deep_fails",
        "failed: top_fails",
    ]


def test_a_stub_that_does_not_compile_exits_101_like_a_failed_test_and_shows_no_test_name(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    stub = toy_tree(tmp_path / "stub")
    (stub / "src" / "lib.rs").write_text(COMPILE_STUB)
    failed = record(rust_box, stub, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert (failed.outcome, failed.exit_status) == (CheckOutcome.FAILED, 101)
    assert failed.detail == "held-out check held failed"
    log = log_of(tmp_path / "a", failed)
    assert "error[E0425]: cannot find function `shout` in crate `toy`" in log
    assert "... FAILED" not in log


def test_the_workers_own_tests_cannot_break_the_held_out_target(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    broken = toy_tree(tmp_path / "broken")
    (broken / "tests" / "render.rs").write_text(BROKEN_TEST)
    lib = broken / "src" / "lib.rs"
    lib.write_text(
        lib.read_text()
        + '\n#[cfg(test)]\nmod more {\n    fn broken() -> u8 {\n        "text"\n    }\n}\n'
    )
    found = record(rust_box, broken, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert found.outcome is CheckOutcome.PASSED


def test_a_file_the_worker_left_where_a_held_out_file_lands_is_an_environment_error(
    rust_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    (tree / "tests" / "holdout.rs").write_text("#[test]\nfn mine() {}\n")
    found = record(rust_box, tree, tmp_path / "a", *HELD, **HELD_FIELDS)
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert "tests/holdout.rs already exists in the tree" in log_of(tmp_path / "a", found)


def proved(box: DockerSandbox, repo: Repo, tmp_path: Path) -> Report:
    _, handoff = rust_handoff(tmp_path / "handoff", repo)
    return prove(handoff, tmp_path / "scratch", ContainerRunner(box))


def verdicts(report: Report) -> dict[str, tuple[str, int | None, Strength, bool]]:
    return {
        line.check: (line.classification.value, line.exit_status, line.strength, line.ok)
        for line in report.lines
    }


def test_prove_accepts_a_stub_that_fails_an_assertion_as_a_weak_proof(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    report = proved(rust_box, rust_repo(repo, ASSERTION_STUB), tmp_path)
    assert verdicts(report) == {
        "unit": ("fails", 101, Strength.WEAK, True),
        "held": ("fails", 101, Strength.WEAK, True),
    }
    assert report.tasks["toy"].strength is Strength.WEAK
    assert "cargo reads files its arguments do not name" in report.tasks["toy"].reason
    assert report.proven


def test_prove_refuses_a_held_out_check_whose_stub_does_not_compile(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    report = proved(rust_box, rust_repo(repo, COMPILE_STUB), tmp_path)
    assert verdicts(report) == {
        "unit": ("wrong_reason", 101, Strength.UNPROVEN, False),
        "held": ("wrong_reason", 101, Strength.UNPROVEN, False),
    }
    (held,) = [line for line in report.lines if line.check == "held"]
    assert held.reason == "exit status 101, 0 distinct pattern matches"
    (unit,) = [line for line in report.lines if line.check == "unit"]
    assert unit.reason == "the build did not get as far as running a test"
    assert not report.proven
