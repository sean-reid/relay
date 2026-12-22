from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.hashing import canonical_json, manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest, TaskKind, publishes_automatically

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "handoffs"
Edit = Callable[[dict[str, Any]], None]


def _task(data: dict[str, Any], task_id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(task for task in data["tasks"] if task["id"] == task_id)
    return found


def test_reference_handoff_validates(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    assert [task.kind for task in manifest.tasks] == [
        TaskKind.CODE,
        TaskKind.LEAN_PROOF,
        TaskKind.DOCUMENTATION,
    ]
    assert manifest.budget.total_usd == Decimal("20.00")
    assert manifest.task("documentation").depends_on == ("rust-implementation", "lean-proof")


def test_serialization_round_trips(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    again = RunManifest.model_validate(manifest.model_dump(mode="json"))
    assert again == manifest
    assert manifest.model_dump(mode="json")["budget"]["total_usd"] == "20.00"


def _unknown_key(data: dict[str, Any]) -> None:
    data["policy"]["surprise"] = True


def _float_money(data: dict[str, Any]) -> None:
    data["budget"]["total_usd"] = 20.0


def _traversal(data: dict[str, Any]) -> None:
    _task(data, "rust-implementation")["writable_paths"] = ["../outside/**"]


def _absolute_brief(data: dict[str, Any]) -> None:
    data["brief"] = "/etc/passwd"


def _duplicate_id(data: dict[str, Any]) -> None:
    duplicate = _task(data, "documentation")
    duplicate["id"] = "lean-proof"
    duplicate["depends_on"] = ["rust-implementation"]
    duplicate["kind"] = "lean_proof"
    duplicate["trusted_target"] = "challenges/reachability.json"


def _unknown_dependency(data: dict[str, Any]) -> None:
    _task(data, "documentation")["depends_on"] = ["missing"]


def _cycle(data: dict[str, Any]) -> None:
    _task(data, "rust-implementation")["depends_on"] = ["documentation"]


def _self_dependency(data: dict[str, Any]) -> None:
    _task(data, "lean-proof")["depends_on"] = ["lean-proof"]


def _tasks_overspend(data: dict[str, Any]) -> None:
    _task(data, "lean-proof")["model_budget_usd"] = "8.01"


def _parts_overspend(data: dict[str, Any]) -> None:
    data["budget"]["compute_usd"] = "3.01"


def _reserve_over_model(data: dict[str, Any]) -> None:
    data["budget"]["verification_model_reserve_usd"] = "16.01"


def _proof_without_target(data: dict[str, Any]) -> None:
    del _task(data, "lean-proof")["trusted_target"]


def _writable_target(data: dict[str, Any]) -> None:
    _task(data, "documentation")["writable_paths"] = ["challenges/**"]


def _no_checks(data: dict[str, Any]) -> None:
    _task(data, "documentation")["acceptance_checks"] = []


def _too_parallel(data: dict[str, Any]) -> None:
    data["execution"]["max_parallel_tasks"] = 7


def _short_commit(data: dict[str, Any]) -> None:
    data["source"]["commit"] = "1111111"


def _wrong_version(data: dict[str, Any]) -> None:
    data["schema_version"] = "2.0"


def _silent_scope_change(data: dict[str, Any]) -> None:
    data["policy"]["scope_changes"] = "decide"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_unknown_key, "Extra inputs"),
        (_float_money, "never a float"),
        (_traversal, "segment"),
        (_absolute_brief, "not relative"),
        (_duplicate_id, "duplicate task ids: lean-proof"),
        (_unknown_dependency, "unknown tasks: missing"),
        (_cycle, "cycle: rust-implementation -> documentation -> rust-implementation"),
        (_self_dependency, "depends on itself"),
        (_tasks_overspend, "exceed the run model budget"),
        (_parts_overspend, "exceed the run total"),
        (_reserve_over_model, "reserve exceeds the model budget"),
        (_proof_without_target, "no trusted target"),
        (_writable_target, "covers the trusted target"),
        (_no_checks, "at least 1 item"),
        (_too_parallel, "less than or equal to 6"),
        (_short_commit, "match pattern"),
        (_wrong_version, "newer format"),
        (_silent_scope_change, "ask_owner"),
    ],
)
def test_rejects_invalid_manifests(run_data: dict[str, Any], edit: Edit, message: str) -> None:
    edit(run_data)
    with pytest.raises(ValidationError, match=message):
        RunManifest.model_validate(run_data)


def test_execution_defaults_to_a_seven_day_deadline(run_data: dict[str, Any]) -> None:
    run_data["execution"] = {"max_parallel_tasks": 1}
    execution = RunManifest.model_validate(run_data).execution
    assert execution.deadline_hours == 168
    assert execution.max_attempt_hours == 2
    assert execution.max_semantic_attempts_per_task == 3


def test_manifest_is_immutable(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    with pytest.raises(ValidationError):
        manifest.project_id = "other"  # type: ignore[misc]


def _diamond(data: dict[str, Any]) -> None:
    extra = dict(_task(data, "rust-implementation"))
    extra["id"] = "rust-bench"
    extra["depends_on"] = ["rust-implementation"]
    extra["model_budget_usd"] = "0.00"
    data["tasks"].append(extra)
    _task(data, "documentation")["depends_on"] = ["rust-implementation", "rust-bench", "lean-proof"]


def test_a_diamond_is_not_a_cycle(run_data: dict[str, Any]) -> None:
    _diamond(run_data)
    RunManifest.model_validate(run_data)


def test_a_three_task_cycle_is_found(run_data: dict[str, Any]) -> None:
    _diamond(run_data)
    _task(run_data, "rust-implementation")["depends_on"] = ["documentation"]
    with pytest.raises(ValidationError, match="form a cycle"):
        RunManifest.model_validate(run_data)


@pytest.mark.parametrize("pattern", ["challenges", "Challenges/*", "**/*.lean", "*"])
def test_no_spelling_of_write_access_reaches_the_trusted_target(
    run_data: dict[str, Any], pattern: str
) -> None:
    _task(run_data, "documentation")["writable_paths"] = [pattern]
    with pytest.raises(ValidationError, match="covers the trusted target"):
        RunManifest.model_validate(run_data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("deadline_hours", 721),
        ("max_attempt_hours", 25),
        ("max_infrastructure_retries", 11),
        ("max_semantic_attempts_per_task", 11),
    ],
)
def test_execution_limits_are_bounded(run_data: dict[str, Any], field: str, value: int) -> None:
    run_data["execution"][field] = value
    with pytest.raises(ValidationError, match="less than or equal"):
        RunManifest.model_validate(run_data)


def test_a_task_defaults_to_a_feature_and_carries_any_listed_change_type(
    run_data: dict[str, Any],
) -> None:
    assert RunManifest.model_validate(run_data).tasks[0].change_type.value == "feat"
    _task(run_data, "documentation")["change_type"] = "docs"
    manifest = RunManifest.model_validate(run_data)
    assert manifest.task("documentation").change_type.value == "docs"
    assert manifest.model_dump(mode="json")["tasks"][2]["change_type"] == "docs"


@pytest.mark.parametrize("value", ["feature", "FIX", "", "ci", 3])
def test_an_unlisted_change_type_is_refused(run_data: dict[str, Any], value: object) -> None:
    _task(run_data, "documentation")["change_type"] = value
    with pytest.raises(ValidationError, match="change_type"):
        RunManifest.model_validate(run_data)


@pytest.mark.parametrize(
    ("value", "automatic"),
    [("auto_merge_after_checks", True), ("pull_request_only", True), ("on_request", False)],
)
def test_publication_values_say_whether_runs_publish_automatically(
    run_data: dict[str, Any], value: str, automatic: bool
) -> None:
    run_data["policy"]["publication"] = value
    manifest = RunManifest.model_validate(run_data)
    assert publishes_automatically(manifest.policy.publication) is automatic


def test_every_fixture_handoff_still_loads() -> None:
    found = sorted(FIXTURES.glob("*/run.yaml"))
    assert len(found) >= 3
    for path in found:
        assert RunManifest.model_validate(load_yaml(path.read_text("utf-8")))


def test_a_manifest_without_pull_request_text_serializes_and_hashes_as_before(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    dumped = manifest.model_dump(mode="json")
    assert "pull_title" not in dumped
    assert "pull_description" not in dumped
    assert canonical_json(manifest) == canonical_json(RunManifest.model_validate(dumped))
    assert manifest_hash(manifest) == manifest_hash(RunManifest.model_validate(run_data))


def test_pull_request_text_is_kept_and_changes_the_hash(run_data: dict[str, Any]) -> None:
    plain = manifest_hash(RunManifest.model_validate(run_data))
    run_data["pull_title"] = "feat: prove Brooks' theorem"
    run_data["pull_description"] = "Proves it in Lean.\nNo statement was changed."
    manifest = RunManifest.model_validate(run_data)
    dumped = manifest.model_dump(mode="json")
    assert dumped["pull_title"] == "feat: prove Brooks' theorem"
    assert dumped["pull_description"].startswith("Proves it")
    assert manifest_hash(manifest) != plain


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("pull_title", "prove it", "pull_title is not a Conventional Commit subject"),
        ("pull_title", "feat: one\ntwo", "pull_title is more than one line"),
        ("pull_title", "feat: " + "a" * 80, "pull_title is 86 characters"),
        ("pull_description", " ", "pull_description has no words"),
        ("pull_description", "a" * 501, "pull_description is 501 characters"),
    ],
)
def test_pull_request_text_that_cannot_be_used_names_its_field(
    run_data: dict[str, Any], field: str, value: object, message: str
) -> None:
    run_data[field] = value
    with pytest.raises(ValidationError, match=message):
        RunManifest.model_validate(run_data)


def test_a_carry_map_names_tasks_of_the_run_once_and_changes_no_earlier_hash(
    run_data: dict[str, Any],
) -> None:
    plain = manifest_hash(RunManifest.model_validate(run_data))
    run_data["carry"] = {"documentation": "docs"}
    carried = RunManifest.model_validate(run_data)
    assert carried.carry == {"documentation": "docs"}
    assert manifest_hash(carried) != plain
    run_data["carry"] = {}
    assert manifest_hash(RunManifest.model_validate(run_data)) == plain
    with pytest.raises(ValidationError, match="unknown tasks"):
        RunManifest.model_validate({**run_data, "carry": {"missing": "docs"}})
    with pytest.raises(ValidationError, match="into two"):
        RunManifest.model_validate({**run_data, "carry": {"documentation": "x", "lean-proof": "x"}})


PLAIN_HASH = "92bec1d26c088b97a623b81d90e2caf4bb3dc33178f808ed3b32bb91f4c54e7d"
LOCAL_SLICE_HASH = "8e717ad5f85eea00ce9b4cbd2300a23a302ce10171c7ecbd6a901b661c98ed53"


def test_the_local_slice_manifest_keeps_the_hash_it_had_before_source_and_closes_existed() -> None:
    manifest = RunManifest.model_validate(
        load_yaml((FIXTURES / "local-slice" / "run.yaml").read_text())
    )
    assert manifest_hash(manifest) == LOCAL_SLICE_HASH


def test_a_source_or_closed_issues_need_schema_version_1_2_and_1_2_needs_one(
    run_data: dict[str, Any],
) -> None:
    sourced = {"work_source": "octo-org/example#7", "closes": [7]}
    for field, value in sourced.items():
        with pytest.raises(ValidationError, match=r"need schema_version 1\.2"):
            RunManifest.model_validate({**run_data, field: value})
        manifest = RunManifest.model_validate({**run_data, "schema_version": "1.2", field: value})
        assert manifest.model_dump(mode="json")[field] == value
    with pytest.raises(ValidationError, match="is for a manifest with a source or closed issues"):
        RunManifest.model_validate({**run_data, "schema_version": "1.2"})


def test_a_version_after_the_last_one_is_said_to_be_newer(run_data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="newer format than this version of relay reads"):
        RunManifest.model_validate({**run_data, "schema_version": "1.6"})


def with_default_wait(run_data: dict[str, Any], version: str, **extra: Any) -> dict[str, Any]:
    execution = {**run_data["execution"], "answer_default_hours": 8}
    return {**run_data, "schema_version": version, "execution": execution, **extra}


def test_an_answer_default_needs_schema_version_1_3_and_1_3_needs_one(
    run_data: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match=r"answer default is schema_version 1\.3"):
        RunManifest.model_validate(with_default_wait(run_data, "1.0"))
    with pytest.raises(ValidationError, match=r"answer default is schema_version 1\.3"):
        RunManifest.model_validate({**run_data, "schema_version": "1.3"})
    manifest = RunManifest.model_validate(with_default_wait(run_data, "1.3"))
    assert manifest.model_dump(mode="json")["execution"]["answer_default_hours"] == 8


def test_an_answer_default_may_sit_beside_a_source(run_data: dict[str, Any]) -> None:
    data = with_default_wait(run_data, "1.3", work_source="octo-org/example#7", closes=[7])
    assert RunManifest.model_validate(data).closes == (7,)


def test_a_manifest_without_an_answer_default_serializes_as_before(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    assert manifest.model_dump(mode="json")["execution"] == run_data["execution"]
    assert manifest_hash(manifest) == PLAIN_HASH


@pytest.mark.parametrize("hours", [0, 721])
def test_an_answer_default_wait_is_bounded(run_data: dict[str, Any], hours: int) -> None:
    data = with_default_wait(run_data, "1.3")
    data["execution"]["answer_default_hours"] = hours
    with pytest.raises(ValidationError, match="answer_default_hours"):
        RunManifest.model_validate(data)


@pytest.mark.parametrize(
    ("closes", "message"),
    [([7, 7], "closes lists an issue twice"), (list(range(1, 22)), "at most 20"), ([0], "closes")],
)
def test_closed_issues_that_cannot_be_used_are_refused(
    run_data: dict[str, Any], closes: list[int], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        RunManifest.model_validate({**run_data, "schema_version": "1.2", "closes": closes})


def with_breaker(run_data: dict[str, Any], version: str, usd: str = "0.40") -> dict[str, Any]:
    return {
        **run_data,
        "schema_version": version,
        "budget": {**run_data["budget"], "breaker_model_usd": usd},
    }


def test_a_breaker_budget_needs_schema_version_1_4_and_1_4_needs_one(
    run_data: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match=r"breaker budget is schema_version 1\.4"):
        RunManifest.model_validate(with_breaker(run_data, "1.3"))
    with pytest.raises(ValidationError, match=r"breaker budget is schema_version 1\.4"):
        RunManifest.model_validate({**run_data, "schema_version": "1.4"})
    manifest = RunManifest.model_validate(with_breaker(run_data, "1.4"))
    assert manifest.model_dump(mode="json")["budget"]["breaker_model_usd"] == "0.40"


def test_a_breaker_budget_is_counted_in_the_gross_ceiling_beside_the_total(
    run_data: dict[str, Any],
) -> None:
    plain = RunManifest.model_validate(run_data).budget
    broken = RunManifest.model_validate(with_breaker(run_data, "1.4", "1.25")).budget
    assert broken.gross_ceiling_usd == plain.gross_ceiling_usd + Decimal("1.25")
    assert broken.total_usd == plain.total_usd


def test_a_breaker_may_sit_beside_an_answer_default_and_a_source(run_data: dict[str, Any]) -> None:
    data = with_breaker(with_default_wait(run_data, "1.4"), "1.4")
    data["work_source"], data["closes"] = "octo-org/example#7", [7]
    manifest = RunManifest.model_validate(data)
    assert manifest.execution.answer_default_hours == 8
    assert manifest.closes == (7,)


def test_a_task_may_not_take_the_name_the_breaker_runs_under(run_data: dict[str, Any]) -> None:
    data = with_breaker(run_data, "1.4")
    data["tasks"] = [{**data["tasks"][0], "id": "breaker"}]
    with pytest.raises(ValidationError, match="no task named breaker"):
        RunManifest.model_validate(data)


def test_manifests_of_the_earlier_versions_keep_the_hash_the_release_before_the_breaker_gave_them(
    run_data: dict[str, Any],
) -> None:
    waiting = with_default_wait(run_data, "1.3")
    sourced = {**run_data, "schema_version": "1.2", "work_source": "octo-org/example#7"}
    sourced["closes"] = [7]
    splitting = {**run_data, "schema_version": "1.1"}
    splitting["tasks"] = [{**run_data["tasks"][0], "may_split": True}, *run_data["tasks"][1:]]
    assert [
        manifest_hash(RunManifest.model_validate(data)) for data in (waiting, sourced, splitting)
    ] == [
        "e4fee4c819e313748dc6d390f1bd70d2cb32385e24b87abe029fc167ce972c5a",
        "13f739dc8ca0e56d60a95ac2ee2515268f15b72525bffbec271f689616ddb46f",
        "8f5231b4fe578a0178452e82e3ef646ae74d39174e9c6b58e4f7f34e6dbc0bd7",
    ]


def with_change(run_data: dict[str, Any], version: str = "1.5") -> dict[str, Any]:
    tasks = [{**run_data["tasks"][0], "change": True}, *run_data["tasks"][1:]]
    return {**run_data, "schema_version": version, "tasks": tasks}


def test_a_change_task_needs_schema_version_1_5_and_1_5_needs_one(run_data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=r"change task is schema_version 1\.5"):
        RunManifest.model_validate(with_change(run_data, "1.1"))
    with pytest.raises(ValidationError, match=r"change task is schema_version 1\.5"):
        RunManifest.model_validate({**run_data, "schema_version": "1.5"})
    manifest = RunManifest.model_validate(with_change(run_data))
    assert manifest.tasks[0].change is True
    assert manifest.model_dump(mode="json")["tasks"][0]["change"] is True


def test_a_change_task_is_a_code_task_that_is_not_a_refactor_and_does_not_split(
    run_data: dict[str, Any],
) -> None:
    data = with_change(run_data)
    data["tasks"][1]["change"] = True
    with pytest.raises(ValidationError, match="is a change but is not a code task"):
        RunManifest.model_validate(data)
    for flag, message in (("refactor", "both a refactor and a change"), ("may_split", "may split")):
        data = with_change(run_data)
        data["tasks"][0][flag] = True
        with pytest.raises(ValidationError, match=message):
            RunManifest.model_validate(data)


def test_a_change_may_sit_beside_a_breaker_budget_and_an_answer_default(
    run_data: dict[str, Any],
) -> None:
    data = with_breaker(with_default_wait(with_change(run_data), "1.5"), "1.5")
    manifest = RunManifest.model_validate(data)
    assert manifest.budget.breaker_model_usd == Decimal("0.40")
    with pytest.raises(ValidationError, match=r"breaker budget is schema_version 1\.4 or 1\.5"):
        RunManifest.model_validate(with_breaker(with_change(run_data, "1.3"), "1.3"))
    with pytest.raises(ValidationError, match=r"1\.5 is for it only"):
        RunManifest.model_validate(with_breaker(run_data, "1.5"))


def test_a_task_that_is_not_a_change_serializes_without_the_flag_and_keeps_its_hash(
    run_data: dict[str, Any],
) -> None:
    manifest = RunManifest.model_validate(run_data)
    assert all("change" not in task for task in manifest.model_dump(mode="json")["tasks"])
    assert manifest_hash(manifest) == PLAIN_HASH
    unset = {
        **run_data,
        "tasks": [{**run_data["tasks"][0], "change": False}, *run_data["tasks"][1:]],
    }
    assert manifest_hash(RunManifest.model_validate(unset)) == PLAIN_HASH


def test_a_reader_that_knows_only_1_4_refuses_a_change_manifest_by_saying_it_is_newer(
    run_data: dict[str, Any],
) -> None:
    older = ("1.0", "1.1", "1.2", "1.3", "1.4")
    from relay_domain.base import known_version

    with pytest.raises(ValueError, match="newer format than this version of relay reads"):
        known_version(with_change(run_data)["schema_version"], older)
