from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, CheckOutcome, missing_checks
from relay_domain.manifest import RunManifest
from relay_domain.results import TaskResult


def test_reference_acceptance_covers_every_task(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert missing_checks(manifest, acceptance) == {}


def test_reports_checks_a_task_needs_but_nobody_defined(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    acceptance_data["checks"] = [
        check for check in acceptance_data["checks"] if check["id"] != "lean-challenge"
    ]
    manifest = RunManifest.model_validate(run_data)
    acceptance = AcceptanceManifest.model_validate(acceptance_data)
    assert missing_checks(manifest, acceptance) == {"lean-proof": ["lean-challenge"]}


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


def test_a_decision_that_changes_meaning_needs_the_owner() -> None:
    decision = {
        "summary": "Weaken the lemma to finite graphs.",
        "rationale": "The general statement is false.",
        "changes_scope": False,
        "changes_theorem_meaning": True,
        "changes_budget": False,
    }
    assert TaskResult.model_validate(_result(proposed_decisions=[decision])).needs_owner is True
