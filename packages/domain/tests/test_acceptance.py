from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import (
    AcceptanceManifest,
    CheckOutcome,
    bundle_problems,
    bundle_warnings,
)
from relay_domain.held_out import held_out_warnings
from relay_domain.manifest import RunManifest
from relay_domain.results import TaskResult


def test_reference_acceptance_covers_every_task(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == []


def test_reports_checks_a_task_needs_but_nobody_defined(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"] = [
        check for check in acceptance_data["checks"] if check["id"] != "docs-build"
    ]
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == [
        "task documentation requires undefined checks: docs-build"
    ]


def test_a_proof_task_is_checked_against_its_own_trusted_target(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"][2]["target"] = "challenges/easier.json"
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == [
        "proof task lean-proof has no challenge check against its trusted target "
        "challenges/Reachability.lean"
    ]


def test_a_check_target_stays_outside_every_writable_path(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"][5]["target"] = "docs/claims.json"
    acceptance_data["checks"][5]["target_sha256"] = "4" * 64
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == [
        "task documentation may write docs/**, which covers the target docs/claims.json "
        "of check docs-build"
    ]


def test_command_check_needs_argv(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["checks"][0]["argv"] = []
    with pytest.raises(ValidationError, match="has no argv"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_challenge_target_is_pinned_by_hash(acceptance_data: dict[str, Any]) -> None:
    del acceptance_data["checks"][2]["target_sha256"]
    with pytest.raises(ValidationError, match="needs a target and its sha256"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_duplicate_check_ids_are_rejected(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["checks"].append(acceptance_data["checks"][0])
    with pytest.raises(ValidationError, match="duplicate check ids: rust-tests"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_only_passed_counts_as_a_pass() -> None:
    assert {outcome.value for outcome in CheckOutcome} == {
        "passed",
        "failed",
        "inconclusive",
        "not_run",
        "environment_error",
    }


def _result(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "candidate",
        "summary": "Implemented the API.",
        "candidate_commit": "3" * 40,
        "artifacts": [],
        "checks_claimed": [{"check_id": "rust-tests", "outcome": "passed"}],
        "uncertainties": [],
        "proposed_decisions": [],
        "next_context": "",
    }
    return base | overrides


def test_task_result_requires_every_field() -> None:
    assert TaskResult.model_validate(_result()).needs_owner is False
    incomplete = _result()
    del incomplete["uncertainties"]
    with pytest.raises(ValidationError, match="uncertainties"):
        TaskResult.model_validate(incomplete)


def test_candidate_result_names_its_commit() -> None:
    with pytest.raises(ValidationError, match="names its commit"):
        TaskResult.model_validate(_result(candidate_commit=None))
    TaskResult.model_validate(_result(status="blocked", candidate_commit=None))
    with pytest.raises(ValidationError, match="only a candidate does"):
        TaskResult.model_validate(_result(status="failed"))


def test_a_check_cannot_be_claimed_twice() -> None:
    claims = [
        {"check_id": "rust-tests", "outcome": "passed"},
        {"check_id": "rust-tests", "outcome": "failed"},
    ]
    with pytest.raises(ValidationError, match="claimed twice"):
        TaskResult.model_validate(_result(checks_claimed=claims))


def test_a_decision_that_changes_meaning_needs_the_owner() -> None:
    decision = {
        "summary": "Weaken the lemma to finite graphs.",
        "rationale": "The general statement is false.",
        "changes_scope": False,
        "changes_theorem_meaning": True,
        "changes_budget": False,
    }
    assert TaskResult.model_validate(_result(proposed_decisions=[decision])).needs_owner is True


def test_protected_paths_default_to_none_and_are_relative_globs(
    acceptance_data: dict[str, Any],
) -> None:
    checks = AcceptanceManifest.model_validate(acceptance_data).checks
    assert checks[0].protected_paths == ("tests/**",)
    assert checks[1].protected_paths == ()
    for bad in ("/etc/**", "../tests/**", "tests/[a]*"):
        acceptance_data["checks"][0]["protected_paths"] = [bad]
        with pytest.raises(ValidationError):
            AcceptanceManifest.model_validate(acceptance_data)


def test_a_task_whose_writable_paths_are_all_protected_could_write_nothing(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["tasks"][0]["writable_paths"] = ["tests/**"]
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == [
        "every writable path of task rust-implementation is protected by its own checks, "
        "so it could write nothing"
    ]


@pytest.mark.parametrize(
    ("writable", "refused"),
    [
        (".github/**", True),
        (".github/workflows/*.yml", True),
        ("CHANGELOG.md", True),
        ("docs/CLAUDE.md", True),
        ("docs/agents.md", True),
        ("docs/**", False),
        ("*.md", False),
        ("**/*.md", False),
    ],
)
def test_a_task_that_can_only_write_reserved_paths_could_write_nothing(
    run_data: dict[str, Any], acceptance_data: dict[str, Any], writable: str, refused: bool
) -> None:
    run_data["tasks"][0]["writable_paths"] = [writable]
    manifest = RunManifest.model_validate(run_data)
    problems = bundle_problems(manifest, AcceptanceManifest.model_validate(acceptance_data))
    expected = [
        "every writable path of task rust-implementation is reserved, so it could write nothing"
    ]
    assert problems == (expected if refused else [])


def test_an_unpinned_command_check_is_a_warning(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    manifest = RunManifest.model_validate(run_data)
    assert bundle_warnings(manifest, AcceptanceManifest.model_validate(acceptance_data)) == []
    acceptance_data["checks"][0]["protected_paths"] = []
    assert bundle_warnings(manifest, AcceptanceManifest.model_validate(acceptance_data)) == [
        "check rust-tests runs a command and protects no paths, so nothing pins the files it runs"
    ]


def test_another_tasks_protected_path_that_a_task_may_write_is_a_warning(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["tasks"][2]["writable_paths"] = ["docs/**", "tests/**"]
    manifest = RunManifest.model_validate(run_data)
    assert bundle_warnings(manifest, AcceptanceManifest.model_validate(acceptance_data)) == [
        "task documentation may write tests/**, which check rust-tests protects, "
        "so the task's candidate will be refused if it does"
    ]


@pytest.mark.parametrize(
    ("pin", "writable", "refused"),
    [
        ("tests/*", "tests/**", False),
        ("src/*.rs", "src/**", False),
        ("tests/**", "tests/unit/**", True),
        ("tests", "tests/**", True),
        ("tests/**", "tests/*", True),
        ("tests/**", "tests*/**", False),
        ("TESTS/**", "tests/unit/**", True),
        ("te*/**", "tests/**", False),
        ("**", "tests/**", True),
        ("tests/a", "tests/**", False),
    ],
)
def test_only_a_certain_cover_makes_a_task_unwritable(
    run_data: dict[str, Any],
    acceptance_data: dict[str, Any],
    pin: str,
    writable: str,
    refused: bool,
) -> None:
    run_data["tasks"][0]["writable_paths"] = [writable]
    acceptance_data["checks"][0]["protected_paths"] = [pin]
    manifest = RunManifest.model_validate(run_data)
    problems = bundle_problems(manifest, AcceptanceManifest.model_validate(acceptance_data))
    assert bool(problems) is refused


def test_the_cross_task_warning_needs_a_certain_cover(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["tasks"][2]["writable_paths"] = ["docs/**", "tests/**"]
    acceptance_data["checks"][0]["protected_paths"] = ["tests/**"]
    manifest = RunManifest.model_validate(run_data)
    assert len(bundle_warnings(manifest, AcceptanceManifest.model_validate(acceptance_data))) == 1
    acceptance_data["checks"][0]["protected_paths"] = ["tests/*"]
    assert bundle_warnings(manifest, AcceptanceManifest.model_validate(acceptance_data)) == []


def test_a_regression_guard_defaults_to_false_and_is_absent_from_older_files(
    acceptance_data: dict[str, Any],
) -> None:
    assert all("regression_guard" not in check for check in acceptance_data["checks"])
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert not any(check.regression_guard for check in acceptance.checks)


def test_only_a_command_check_may_be_a_regression_guard(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["checks"][1]["regression_guard"] = True
    with pytest.raises(ValidationError, match="is not a command check"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_a_task_whose_checks_are_all_regression_guards_is_refused_by_name(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"][0]["regression_guard"] = True
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(manifest, acceptance) == [
        "task rust-implementation has only regression guards, which pass now; "
        "give it a check that fails now"
    ]


def test_a_guard_beside_another_check_is_accepted(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["tasks"][0]["acceptance_checks"] = ["rust-tests", "docs-build"]
    acceptance_data["checks"][0]["regression_guard"] = True
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert not [p for p in bundle_problems(manifest, acceptance) if "regression" in p]


def test_only_a_command_check_may_expect_a_failure(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["checks"][1]["expected_failure"] = "KeyError"
    with pytest.raises(ValidationError, match="expects a failure but is not a command check"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_a_regression_guard_cannot_expect_a_failure(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["checks"][0] |= {"regression_guard": True, "expected_failure": "KeyError"}
    with pytest.raises(ValidationError, match="cannot expect a failure"):
        AcceptanceManifest.model_validate(acceptance_data)


@pytest.mark.parametrize("pattern", [".*", "a*", r"\d+"])
def test_a_loose_expected_failure_gets_a_warning(
    acceptance_data: dict[str, Any], pattern: str
) -> None:
    acceptance_data["checks"][0]["expected_failure"] = pattern
    found = held_out_warnings(AcceptanceManifest.model_validate(acceptance_data))
    assert any("expected failure that matches the empty string" in w for w in found)
    acceptance_data["checks"][0]["expected_failure"] = "KeyError: sink"
    assert held_out_warnings(AcceptanceManifest.model_validate(acceptance_data)) == []


def test_a_refactor_of_guards_alone_is_accepted_and_the_same_task_is_not(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"][0]["regression_guard"] = True
    run_data["schema_version"] = "1.1"
    run_data["tasks"][0]["refactor"] = True
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert bundle_problems(RunManifest.model_validate(run_data), acceptance) == []
    assert not any(
        "refactor" in w for w in bundle_warnings(RunManifest.model_validate(run_data), acceptance)
    )
    del run_data["tasks"][0]["refactor"]
    run_data["schema_version"] = "1.0"
    assert any(
        "only regression guards" in p
        for p in bundle_problems(RunManifest.model_validate(run_data), acceptance)
    )


def test_a_refactor_with_no_guard_gets_a_warning(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["schema_version"] = "1.1"
    run_data["tasks"][0]["refactor"] = True
    found = bundle_warnings(
        RunManifest.model_validate(run_data), AcceptanceManifest.model_validate(acceptance_data)
    )
    assert (
        "task rust-implementation is a refactor but none of its checks is a regression guard"
        in found
    )


def test_a_refactor_needs_manifest_schema_1_1_and_a_code_task(run_data: dict[str, Any]) -> None:
    run_data["tasks"][0]["refactor"] = True
    with pytest.raises(ValidationError, match=r"needs schema_version 1\.1"):
        RunManifest.model_validate(run_data)
    run_data["schema_version"] = "1.1"
    assert RunManifest.model_validate(run_data).tasks[0].refactor is True
    run_data["tasks"][0]["refactor"] = False
    assert (
        "refactor" not in RunManifest.model_validate(run_data).model_dump(mode="json")["tasks"][0]
    )
    run_data["tasks"][1]["refactor"] = True
    with pytest.raises(ValidationError, match="is a refactor but is not a code task"):
        RunManifest.model_validate(run_data)


def test_normalize_and_known_diffs_need_schema_1_1_and_patterns_that_compile(
    acceptance_data: dict[str, Any],
) -> None:
    acceptance_data["checks"][0]["normalize"] = [r"\d+:\d+"]
    with pytest.raises(ValidationError, match=r"need schema_version 1\.1"):
        AcceptanceManifest.model_validate(acceptance_data)
    acceptance_data["schema_version"] = "1.1"
    assert AcceptanceManifest.model_validate(acceptance_data).checks[0].normalize == (r"\d+:\d+",)
    for field, value, message in (
        ("known_diffs", ["(unclosed"], "known_diffs pattern that does not compile"),
        ("normalize", [""], "normalize pattern that is empty"),
        ("normalize", ["a" * 201], "normalize pattern that is empty or over 200"),
    ):
        acceptance_data["checks"][0][field] = value
        with pytest.raises(ValidationError, match=message):
            AcceptanceManifest.model_validate(acceptance_data)
        del acceptance_data["checks"][0][field]


def test_only_a_command_check_may_normalize(acceptance_data: dict[str, Any]) -> None:
    acceptance_data["schema_version"] = "1.1"
    acceptance_data["checks"][1]["known_diffs"] = ["x"]
    with pytest.raises(ValidationError, match="is not a command check"):
        AcceptanceManifest.model_validate(acceptance_data)


def test_a_change_task_needs_a_snapshot_check(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    run_data["schema_version"] = "1.5"
    run_data["tasks"][0]["change"] = True
    manifest = RunManifest.model_validate(run_data)
    found = bundle_problems(manifest, AcceptanceManifest.model_validate(acceptance_data))
    assert "task rust-implementation is a change but has no snapshot check" in found
    acceptance_data["schema_version"] = "1.2"
    acceptance_data["checks"].append(
        {
            "id": "table",
            "adapter": "snapshot",
            "version": 1,
            "environment": "shell@project",
            "argv": ["python3", "report.py"],
            "timeout_seconds": 30,
            "expected_diff": "table.diff",
        }
    )
    run_data["tasks"][0]["acceptance_checks"].append("table")
    found = bundle_problems(
        RunManifest.model_validate(run_data), AcceptanceManifest.model_validate(acceptance_data)
    )
    assert not any("is a change" in problem for problem in found)
