from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, Requirement
from relay_domain.bundle import BundleFile
from relay_domain.fingerprint import (
    CHECK_FIELDS,
    NOT_DECIDING,
    TASK_FIELDS,
    TASK_NOT_DECIDING,
    check_fingerprint,
    task_fingerprints,
)
from relay_domain.manifest import RunManifest, Task

CHECK = CheckDefinition.model_validate(
    {
        "id": "api-held-out",
        "adapter": "command",
        "version": 1,
        "environment": "shell@project",
        "argv": ["sh", "checks/hidden.sh"],
        "timeout_seconds": 30,
        "protected_paths": ["tests/**", "docs/**"],
        "held_out": "heldout/iso-tests",
    }
)
FILES = [BundleFile(path="heldout/iso-tests/checks/hidden.sh", sha256="a" * 64, size=3)]


def test_every_field_of_a_check_and_a_task_is_decided_once() -> None:
    assert set(CheckDefinition.model_fields) == set(CHECK_FIELDS) | set(NOT_DECIDING)
    assert not set(CHECK_FIELDS) & set(NOT_DECIDING)
    assert set(Task.model_fields) == set(TASK_FIELDS) | set(TASK_NOT_DECIDING)
    assert not set(TASK_FIELDS) & set(TASK_NOT_DECIDING)


def test_the_fingerprint_of_a_fixed_check_is_pinned() -> None:
    assert check_fingerprint(CHECK, FILES) == (
        "e558b72612391bb946cb26c760fd700733a55cae057961fc18de6aa04820f1e9"
    )


def _manifest() -> RunManifest:
    return RunManifest.model_validate(
        {
            "schema_version": "1.0",
            "project_id": "demo",
            "source": {
                "repository": "OWNER/REPO",
                "commit": "1" * 40,
                "target_branch": "main",
            },
            "brief": "brief.md",
            "context": "context.json",
            "policy": {
                "project_profile": "personal-standard@1",
                "autonomy": "routine_choices",
                "publication": "pull_request_only",
                "scope_changes": "ask_owner",
                "theorem_meaning_changes": "ask_owner",
            },
            "budget": {
                "total_usd": "6.00",
                "model_usd": "5.00",
                "compute_usd": "0.50",
                "other_usd": "0.50",
                "verification_model_reserve_usd": "1.00",
            },
            "execution": {
                "max_parallel_tasks": 1,
                "deadline_hours": 24,
                "max_attempt_hours": 1,
                "max_infrastructure_retries": 1,
                "max_semantic_attempts_per_task": 2,
            },
            "tasks": [
                {
                    "id": "api",
                    "kind": "code",
                    "environment": "shell@project",
                    "goal": "Describe the reach function.",
                    "writable_paths": ["src/**"],
                    "model_budget_usd": "1.00",
                    "route_policy": "standard-code@1",
                    "acceptance_checks": ["api-held-out"],
                }
            ],
            "acceptance": {
                "checks_manifest": "acceptance.json",
                "require_all_tasks": True,
                "require_integrated_candidate_checks": True,
                "require_complete_audit": True,
            },
        }
    )


def test_the_fingerprint_of_a_fixed_task_is_pinned() -> None:
    acceptance = AcceptanceManifest(schema_version="1.0", checks=(CHECK,))
    assert task_fingerprints(_manifest(), acceptance, FILES) == {
        "api": "3d6cb1f6c873d1d8fe1fd066bf77ed3ee0aab9fb947a4010058623d6ad57065f"
    }


def test_covering_a_requirement_changes_no_fingerprint() -> None:
    covering = CHECK.model_copy(update={"covers": ("reach",)})
    acceptance = AcceptanceManifest(
        schema_version="1.0",
        checks=(covering,),
        requirements=(Requirement(id="reach", text="The reach function exists."),),
    )
    assert check_fingerprint(covering, FILES) == check_fingerprint(CHECK, FILES)
    assert task_fingerprints(_manifest(), acceptance, FILES) == {
        "api": "3d6cb1f6c873d1d8fe1fd066bf77ed3ee0aab9fb947a4010058623d6ad57065f"
    }
