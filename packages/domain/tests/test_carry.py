from decimal import Decimal
from typing import Any

import pytest

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.carry import (
    CARRY_FILE,
    NO_PROTECTED,
    CarriedTask,
    CarryRecord,
    OpenTask,
    carry_problems,
    open_ceiling_usd,
    unrecorded,
)
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_domain.tasks import CarriedFrom, CheckRecord, KeptBundle

ACCEPTANCE = "a" * 64


def _record(manifest: RunManifest, carried: str, **changes: Any) -> CarryRecord:
    origin = CarriedFrom(
        run_id="run-0000",
        task_id=carried,
        attempt_id=f"{carried}-1",
        commit="2" * 40,
        base_commit=manifest.source.commit,
        fingerprint="c" * 64,
        check_fingerprints={},
    )
    others = [task.id for task in manifest.tasks if task.id != carried]
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "from_run": "run-0000",
        "commit": manifest.source.commit,
        "acceptance_sha256": ACCEPTANCE,
        "manifest_sha256": manifest_hash(manifest),
        "carried": (
            CarriedTask(
                id=carried,
                source=origin,
                bundle=KeptBundle(name=f"bundles/{carried}.bundle", size=1, sha256="b" * 64),
            ),
        ),
        "open": tuple(OpenTask(id=name, reason="it is new") for name in others),
    }
    return CarryRecord(**{**fields, **changes})


def _manifest(run_data: dict[str, Any]) -> RunManifest:
    return RunManifest.model_validate(run_data)


def test_a_record_that_lists_every_task_once_describes_its_handoff(
    run_data: dict[str, Any],
) -> None:
    manifest = _manifest(run_data)
    data = _record(manifest, "lean-proof").model_dump_json().encode()
    assert carry_problems(data, manifest, ACCEPTANCE, NO_PROTECTED) == []


def test_a_record_of_another_handoff_is_named_with_what_differs(run_data: dict[str, Any]) -> None:
    manifest = _manifest(run_data)
    data = _record(manifest, "lean-proof").model_dump_json().encode()
    other = _manifest({**run_data, "brief": "other.md"})
    found = carry_problems(data, other, "b" * 64, NO_PROTECTED)
    assert [item.split(" describes ")[1].split(" ")[0] for item in found[:2]] == [
        "acceptance.json",
        "manifest",
    ]
    assert all(CARRY_FILE in item for item in found)


def test_a_record_missing_a_task_or_listing_one_twice_is_refused(run_data: dict[str, Any]) -> None:
    manifest = _manifest(run_data)
    short = _record(manifest, "lean-proof", open=())
    assert (
        "does not list the tasks"
        in carry_problems(short.model_dump_json().encode(), manifest, ACCEPTANCE, NO_PROTECTED)[0]
    )
    twice = _record(manifest, "lean-proof").model_dump(mode="json")
    twice["open"].append({"id": "lean-proof", "reason": "again"})
    assert (
        "listed twice"
        in carry_problems(
            __import__("json").dumps(twice).encode(), manifest, ACCEPTANCE, NO_PROTECTED
        )[0]
    )
    assert carry_problems(b"{}", manifest, ACCEPTANCE, NO_PROTECTED)[0].startswith(CARRY_FILE)


def test_the_ceiling_of_a_run_that_carries_leaves_out_the_budgets_of_what_it_carries(
    run_data: dict[str, Any],
) -> None:
    manifest = _manifest(run_data)
    whole = manifest.budget.gross_ceiling_usd
    task = manifest.task("lean-proof")
    assert open_ceiling_usd(manifest, set()) == whole
    assert open_ceiling_usd(manifest, {"lean-proof"}) == whole - task.model_budget_usd
    assert open_ceiling_usd(manifest, {"lean-proof"}) < Decimal(whole)


def test_a_record_over_the_limit_is_refused(run_data: dict[str, Any]) -> None:
    assert (
        "is over"
        in carry_problems(b" " * (2 << 20), _manifest(run_data), ACCEPTANCE, NO_PROTECTED)[0]
    )


def test_the_untried_flag_is_set_exactly_when_the_schema_is_1_1(run_data: dict[str, Any]) -> None:
    manifest = _manifest(run_data)
    untried = _record(manifest, "lean-proof", schema_version="1.1", merge_untried=True)
    assert (
        carry_problems(untried.model_dump_json().encode(), manifest, ACCEPTANCE, NO_PROTECTED) == []
    )
    for changes in ({"merge_untried": True}, {"schema_version": "1.1"}):
        with pytest.raises(ValueError, match="merge_untried"):
            _record(manifest, "lean-proof", **changes)


def _with_digest(manifest: RunManifest, version: str, digest: str | None) -> dict[str, Any]:
    record = _record(manifest, "lean-proof")
    (item,) = record.carried
    check = CheckRecord(
        check_id="lean-proof-ok",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.PASSED,
        commit=item.source.commit,
        dependency_digest=digest,
    )
    source = item.source.model_copy(update={"checks": (check,)})
    carried = (item.model_copy(update={"source": source}),)
    return {**dict(record), "carried": carried, "schema_version": version}


@pytest.mark.parametrize(
    ("version", "untried", "digest", "valid"),
    [
        ("1.2", False, "e" * 64, True),
        ("1.2", True, "e" * 64, True),
        ("1.0", False, "e" * 64, False),
        ("1.1", True, "e" * 64, False),
        ("1.2", False, None, False),
        ("1.2", True, None, False),
        ("1.1", True, None, True),
        ("1.0", False, None, True),
    ],
)
def test_a_record_is_schema_1_2_exactly_when_a_carried_check_records_its_dependencies(
    run_data: dict[str, Any], version: str, untried: bool, digest: str | None, valid: bool
) -> None:
    manifest = _manifest(run_data)
    fields = _with_digest(manifest, version, digest)
    fields["merge_untried"] = untried
    if valid:
        assert CarryRecord(**fields).schema_version == version
    else:
        with pytest.raises(ValueError, match="schema_version"):
            CarryRecord(**fields)


def test_a_check_is_unrecorded_when_it_is_missing_or_has_no_digest() -> None:
    def check(name: str, digest: str | None) -> CheckRecord:
        return CheckRecord(
            check_id=name,
            version=1,
            adapter=CheckAdapter.COMMAND,
            outcome=CheckOutcome.PASSED,
            commit="2" * 40,
            dependency_digest=digest,
        )

    both = (check("a", "e" * 64), check("b", "f" * 64))
    assert not unrecorded(both, ["a", "b"])
    assert unrecorded(both, ["a", "c"])
    assert unrecorded((check("a", None),), ["a"])
    assert unrecorded((), ["a"])
