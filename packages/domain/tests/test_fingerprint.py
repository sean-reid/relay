from datetime import UTC, datetime

import pytest

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, Requirement
from relay_domain.bundle import BundleFile
from relay_domain.events import Actor, ActorKind
from relay_domain.fingerprint import (
    CHECK_FIELDS,
    NOT_DECIDING,
    TASK_FIELDS,
    TASK_NOT_DECIDING,
    check_fingerprint,
    task_fingerprints,
)
from relay_domain.handoff_notes import AttachedNotes, protect
from relay_domain.manifest import RunManifest, Task
from relay_domain.notes import Note, NoteKind, NoteOrigin, NoteStatus, OriginKind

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


def _with_task(**fields: object) -> RunManifest:
    base: dict[str, object] = {
        "id": "api",
        "kind": "code",
        "environment": "shell@project",
        "goal": "Describe the reach function.",
        "writable_paths": ["src/**"],
        "model_budget_usd": "1.00",
        "route_policy": "standard-code@1",
        "acceptance_checks": ["api-held-out"],
    }
    first = {**base, "id": "first"}
    return RunManifest.model_validate(
        {
            "schema_version": "1.5" if fields.get("change") else "1.1",
            "project_id": "demo",
            "source": {"repository": "OWNER/REPO", "commit": "1" * 40, "target_branch": "main"},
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
            "tasks": [first, base | fields],
            "acceptance": {
                "checks_manifest": "acceptance.json",
                "require_all_tasks": True,
                "require_integrated_candidate_checks": True,
                "require_complete_audit": True,
            },
        }
    )


def _other_check() -> CheckDefinition:
    return CHECK.model_copy(update={"id": "other", "held_out": None, "argv": ("true",)})


LEAN: dict[str, object] = {"kind": "lean_proof", "environment": "lean@project"}
FIELD_VARIANTS: dict[str, tuple[dict[str, object], dict[str, object]]] = {
    "kind": ({}, {"kind": "documentation"}),
    "depends_on": ({}, {"depends_on": ["first"]}),
    "goal": ({}, {"goal": "Describe something else."}),
    "writable_paths": ({}, {"writable_paths": ["src/**", "docs/**"]}),
    "trusted_target": (
        LEAN | {"trusted_target": "challenges/a.lean"},
        LEAN | {"trusted_target": "challenges/b.lean"},
    ),
    "acceptance_checks": ({}, {"acceptance_checks": ["api-held-out", "other"]}),
    "change": ({}, {"change": True}),
}


@pytest.mark.parametrize("field", TASK_FIELDS)
def test_the_task_digest_covers_every_field_it_claims_to(field: str) -> None:
    assert set(FIELD_VARIANTS) == set(TASK_FIELDS)
    acceptance = AcceptanceManifest(schema_version="1.0", checks=(CHECK, _other_check()))
    before, after = FIELD_VARIANTS[field]
    assert (
        task_fingerprints(_with_task(**before), acceptance, FILES)["api"]
        != task_fingerprints(_with_task(**after), acceptance, FILES)["api"]
    )


def test_a_refactor_flag_does_not_change_the_digest() -> None:
    acceptance = AcceptanceManifest(schema_version="1.0", checks=(CHECK, _other_check()))
    plain = task_fingerprints(_with_task(), acceptance, FILES)
    flagged = task_fingerprints(_with_task(refactor=True), acceptance, FILES)
    assert plain == flagged


def _attached(*notes: tuple[str, NoteKind]) -> AttachedNotes:
    now = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    return AttachedNotes(
        repository="owner/repo",
        notes=tuple(
            Note(
                id=f"n-{index:08x}",
                text=text,
                kind=kind,
                status=NoteStatus.ACTIVE,
                origin=NoteOrigin(kind=OriginKind.OWNER),
                created_at=now,
                updated_at=now,
                accepted_by=Actor(kind=ActorKind.OWNER, id="owner"),
            )
            for index, (text, kind) in enumerate(notes)
        ),
    )


def test_a_narrow_note_changes_the_fingerprint_and_an_inform_note_does_not() -> None:
    acceptance = AcceptanceManifest(schema_version="1.0", checks=(CHECK,))
    plain = task_fingerprints(_manifest(), acceptance, FILES)
    informed = protect(acceptance, _attached(("tests need docker", NoteKind.INFORM)))
    narrowed = protect(acceptance, _attached(("src/billing/**", NoteKind.NARROW)))
    again = protect(acceptance, _attached(("src/billing/**", NoteKind.NARROW)))
    assert task_fingerprints(_manifest(), informed, FILES) == plain
    assert task_fingerprints(_manifest(), narrowed, FILES) != plain
    assert task_fingerprints(_manifest(), narrowed, FILES) == task_fingerprints(
        _manifest(), again, FILES
    )
    assert narrowed.checks[0].protected_paths == ("tests/**", "docs/**", "src/billing/**")
    assert protect(narrowed, _attached(("tests/**", NoteKind.NARROW))).checks[
        0
    ].protected_paths == ("tests/**", "docs/**", "src/billing/**")


def test_a_change_flag_changes_the_digest() -> None:
    acceptance = AcceptanceManifest(schema_version="1.0", checks=(CHECK, _other_check()))
    plain = task_fingerprints(_with_task(), acceptance, FILES)
    flagged = task_fingerprints(_with_task(change=True), acceptance, FILES)
    assert plain != flagged
