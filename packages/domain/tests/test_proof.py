import copy
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.proof import ProofDocument, ScopingRecord

SHA = "a" * 64


def check(name: str = "one", **fields: Any) -> dict[str, Any]:
    return {
        "id": name,
        "kind": "command",
        "classification": "fails",
        "strength": "weak",
        "guard": False,
        "ok": True,
        "exit_status": 1,
        "reason": "exit status 1",
        "seconds": 0.1,
        "caution": None,
        "advice": None,
    } | fields


def document(**fields: Any) -> dict[str, Any]:
    task = {"id": "api", "strength": "weak", "strength_reason": "one: why", "checks": [check()]}
    return {
        "schema_version": "3.0",
        "commit": "1" * 40,
        "acceptance_sha256": SHA,
        "manifest_sha256": SHA,
        "held_out_sha256": {},
        "proven": True,
        "tasks": [task],
    } | fields


def test_a_consistent_document_loads() -> None:
    assert ProofDocument.model_validate(document()).proven


def test_a_stored_document_without_a_runner_loads() -> None:
    assert "runner" not in document()
    assert ProofDocument.model_validate(document()).runner is None


@pytest.mark.parametrize("runner", ["container", "local", None])
def test_a_document_records_the_runner(runner: str | None) -> None:
    assert ProofDocument.model_validate(document(runner=runner)).runner == runner


def test_a_runner_that_is_neither_is_refused() -> None:
    with pytest.raises(ValidationError):
        ProofDocument.model_validate(document(runner="remote"))


def test_the_scoping_record_has_no_runner_field() -> None:
    assert "runner" not in ScopingRecord.model_fields


@pytest.mark.parametrize(
    "fields",
    [
        {"classification": "passes", "strength": "strong"},
        {"classification": "passes", "strength": "guard", "guard": False},
        {"classification": "wrong_reason", "strength": "weak"},
        {"strength": "guard"},
        {"strength": "unproven"},
        {"guard": True},
        {"strength": "strong", "caution": "exit status 2 is not 1"},
        {"classification": "passes", "strength": "unproven", "caution": "x"},
        {"classification": "not_executed", "strength": "unproven", "guard": True, "ok": True},
        {"ok": False},
        {"kind": "anything"},
        {"caution": "x" * 301},
        {"reason": "two\nlines"},
        {"exit_status": 4000},
    ],
)
def test_a_check_that_contradicts_itself_is_refused(fields: dict[str, Any]) -> None:
    data = document()
    data["tasks"][0]["checks"][0].update(fields)
    with pytest.raises(ValidationError):
        ProofDocument.model_validate(data)


def test_a_guard_and_a_refused_guard_are_consistent() -> None:
    guard = check("g", classification="passes", strength="guard", guard=True, exit_status=0)
    broken = check("b", classification="wrong_reason", strength="unproven", guard=True, ok=False)
    data = document()
    data["tasks"][0]["checks"] += [guard]
    ProofDocument.model_validate(data)
    data["tasks"][0]["checks"] += [broken]
    with pytest.raises(ValidationError, match="proven does not agree"):
        ProofDocument.model_validate(data)
    data["proven"] = False
    assert not ProofDocument.model_validate(data).proven


def test_the_lists_are_bounded() -> None:
    data = document()
    data["tasks"][0]["checks"] = [check(f"c{n}") for n in range(51)]
    with pytest.raises(ValidationError, match="at most 50"):
        ProofDocument.model_validate(data)
    many = document()
    many["tasks"] = [copy.deepcopy(many["tasks"][0]) | {"id": f"t{n}"} for n in range(201)]
    with pytest.raises(ValidationError, match="at most 200"):
        ProofDocument.model_validate(many)


def test_a_task_names_its_weakest_proving_check() -> None:
    data = document()
    data["tasks"][0]["checks"].append(check("two", strength="adequate"))
    ProofDocument.model_validate(data)
    data["tasks"][0]["strength"] = "adequate"
    with pytest.raises(ValidationError, match="weakest proving"):
        ProofDocument.model_validate(data)


def test_a_record_lists_each_task_once() -> None:
    task = {
        "id": "api",
        "kind": "code",
        "tier": "small",
        "route_policy": "small-code@1",
        "model_budget_usd": "1.00",
        "chosen_by": "default",
        "strength": "weak",
        "strength_reason": "one: why",
        "checks": [
            {
                key: value
                for key, value in check().items()
                if key
                in ("id", "kind", "classification", "strength", "guard", "exit_status", "caution")
            }
        ],
    }
    record = {
        "schema_version": "1.0",
        "commit": "1" * 40,
        "acceptance_sha256": SHA,
        "manifest_sha256": SHA,
        "proven": True,
        "tasks": [task],
    }
    ScopingRecord.model_validate(record)
    record["tasks"] = [task, task]
    with pytest.raises(ValidationError, match="twice"):
        ScopingRecord.model_validate(record)


def test_a_caution_on_a_check_that_does_not_fail_needs_the_newer_schema() -> None:
    loose = check(
        "g", classification="passes", strength="guard", guard=True, exit_status=0, caution="x"
    )
    data = document()
    data["tasks"][0]["checks"] = [loose, check()]
    with pytest.raises(ValidationError, match=r"needs schema 3\.1"):
        ProofDocument.model_validate(data)
    data["schema_version"] = "3.1"
    assert ProofDocument.model_validate(data).schema_version == "3.1"


@pytest.mark.parametrize("version", ["3.4", "4.0", "10.0"])
def test_a_newer_schema_version_is_said_to_be_newer_and_not_corrupt(version: str) -> None:
    with pytest.raises(ValidationError, match="newer format"):
        ProofDocument.model_validate(document(schema_version=version))


@pytest.mark.parametrize("version", ["2.0", "x", 3])
def test_an_unknown_older_or_malformed_schema_version_is_refused_plainly(version: object) -> None:
    with pytest.raises(ValidationError) as error:
        ProofDocument.model_validate(document(schema_version=version))
    assert "newer format" not in str(error.value)


def test_rejects_need_the_newest_schema_and_must_add_up() -> None:
    tried = {"rejected": 7, "total": 9, "accepted": ["every function returns True", "identity"]}
    data = document()
    data["tasks"][0]["checks"] = [check(rejects=tried)]
    with pytest.raises(ValidationError, match=r"need schema 3\.2"):
        ProofDocument.model_validate(data)
    data["schema_version"] = "3.2"
    assert ProofDocument.model_validate(data).tasks[0].checks[0].rejects is not None
    data["tasks"][0]["checks"] = [check(rejects=tried | {"rejected": 8})]
    with pytest.raises(ValidationError, match="add up"):
        ProofDocument.model_validate(data)


def test_a_check_that_accepts_a_fake_may_be_unproven_and_one_that_rejects_all_may_not() -> None:
    accepted = {"rejected": 8, "total": 9, "accepted": ["every function returns True"]}
    clean = {"rejected": 9, "total": 9, "accepted": []}
    sole = check(rejects=accepted, strength="unproven", ok=False)
    data = document(schema_version="3.2", proven=False)
    data["tasks"][0] |= {"strength": "unproven", "checks": [sole]}
    assert not ProofDocument.model_validate(data).proven
    data["tasks"][0]["checks"] = [sole | {"strength": "strong", "ok": True}]
    data["tasks"][0]["strength"] = "strong"
    with pytest.raises(ValidationError, match="strong"):
        ProofDocument.model_validate(data)
    data["tasks"][0]["checks"] = [sole | {"rejects": clean}]
    data["tasks"][0]["strength"] = "unproven"
    with pytest.raises(ValidationError, match="unproven"):
        ProofDocument.model_validate(data | {"proven": False})


def test_rejects_are_refused_on_a_guard_and_on_a_check_that_does_not_fail() -> None:
    tried = {"rejected": 9, "total": 9, "accepted": []}
    data = document(schema_version="3.2")
    data["tasks"][0]["checks"] = [
        check(
            "g", classification="passes", strength="guard", guard=True, exit_status=0, rejects=tried
        )
    ]
    data["tasks"][0]["strength"] = "unproven"
    with pytest.raises(ValidationError, match="tried against fakes"):
        ProofDocument.model_validate(data)


def test_unproven_by_a_fake_needs_a_fake_that_was_accepted() -> None:
    tried = {"rejected": 9, "total": 9, "accepted": []}
    data = document(schema_version="3.2", proven=False)
    data["tasks"][0] |= {
        "strength": "unproven",
        "checks": [check(rejects=tried, strength="unproven", ok=False)],
    }
    with pytest.raises(ValidationError, match="accepted no fake"):
        ProofDocument.model_validate(data)


def test_errored_runs_are_counted_apart() -> None:
    data = document(schema_version="3.2")
    data["tasks"][0]["checks"] = [
        check(rejects={"rejected": 5, "errored": 4, "total": 9, "accepted": []})
    ]
    found = ProofDocument.model_validate(data).tasks[0].checks[0].rejects
    assert found is not None
    assert found.summary == "rejects 5/9, 4 errored"
    data["tasks"][0]["checks"] = [check(rejects={"rejected": 5, "errored": 3, "total": 9})]
    with pytest.raises(ValidationError, match="add up"):
        ProofDocument.model_validate(data)


def test_fakes_that_did_not_run_are_counted_in_the_plan_and_shown_apart() -> None:
    data = document(schema_version="3.2")
    data["tasks"][0]["checks"] = [
        check(rejects={"rejected": 1, "not_run": 8, "total": 9, "accepted": []})
    ]
    found = ProofDocument.model_validate(data).tasks[0].checks[0].rejects
    assert found is not None
    assert found.summary == "rejects 1/1, 8 not run"
    data["tasks"][0]["checks"] = [check(rejects={"rejected": 1, "not_run": 7, "total": 9})]
    with pytest.raises(ValidationError, match="add up"):
        ProofDocument.model_validate(data)


def test_a_fakes_note_on_a_task_needs_the_newest_schema() -> None:
    data = document()
    data["tasks"][0]["fakes"] = "fakes skipped: no file to rewrite"
    with pytest.raises(ValidationError, match=r"need schema 3\.2"):
        ProofDocument.model_validate(data)
    data["schema_version"] = "3.2"
    assert ProofDocument.model_validate(data).tasks[0].fakes is not None


def test_a_refactor_task_needs_the_newest_schema_and_may_be_a_guard_task() -> None:
    held = check(classification="passes", strength="guard", guard=True, exit_status=0)
    data = document()
    data["tasks"][0] |= {"strength": "guard", "refactor": True, "checks": [held]}
    with pytest.raises(ValidationError, match=r"a refactor task needs schema 3\.3"):
        ProofDocument.model_validate(data)
    data["schema_version"] = "3.3"
    assert ProofDocument.model_validate(data).tasks[0].strength.value == "guard"


def test_a_task_that_is_not_a_refactor_cannot_be_a_guard_task() -> None:
    held = check(classification="passes", strength="guard", guard=True, exit_status=0)
    data = document(schema_version="3.3")
    data["tasks"][0] |= {"strength": "guard", "checks": [held]}
    with pytest.raises(ValidationError, match="not its weakest proving check"):
        ProofDocument.model_validate(data)


def test_a_refactor_with_an_unproven_check_is_not_a_guard_task() -> None:
    held = check(classification="passes", strength="guard", guard=True, exit_status=0)
    plain = check(id="plain", classification="passes", strength="unproven", ok=False, exit_status=0)
    data = document(schema_version="3.3", proven=False)
    data["tasks"][0] |= {"strength": "guard", "refactor": True, "checks": [held, plain]}
    with pytest.raises(ValidationError, match="not its weakest proving check"):
        ProofDocument.model_validate(data)
