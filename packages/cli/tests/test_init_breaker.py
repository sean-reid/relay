"""A spec's breaker block reaches run.yaml as a budget and a schema version, and is refused when
it cannot be paid for or names a task the step runs under."""

from decimal import Decimal
from pathlib import Path

import pytest
from test_init import manifest_of, origin, run_init, task

from relay_cli.gates import approval_problems, gross_ceiling
from relay_cli.prepare import prepare
from relay_domain.approval import RUN_APPROVAL_USD, over_line
from repo_fixture import Repo

__all__ = ["origin"]


def test_a_stated_budget_is_written_and_prepare_keeps_it(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, breaker={"budget_usd": "1.25"})
    assert result.problems == []
    manifest = manifest_of(out)
    assert manifest.budget.breaker_model_usd == Decimal("1.25")
    assert manifest.schema_version == "1.4"
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.manifest is not None
    assert prepared.manifest.budget.breaker_model_usd == Decimal("1.25")


def test_without_a_stated_budget_each_task_gets_forty_cents(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("api"), task("cli", writable_paths=["cli/**"])]
    out, result = run_init(tmp_path, origin, breaker={}, tasks=tasks)
    assert result.problems == []
    assert manifest_of(out).budget.breaker_model_usd == Decimal("0.80")


def test_the_budget_counts_in_the_gross_ceiling_beside_the_total(
    origin: Repo, tmp_path: Path
) -> None:
    plain = manifest_of(run_init(tmp_path / "plain", origin)[0]).budget
    out, _ = run_init(tmp_path / "broken", origin, breaker={"budget_usd": "1.25"})
    broken = manifest_of(out).budget
    assert broken.total_usd == plain.total_usd
    assert broken.gross_ceiling_usd == plain.gross_ceiling_usd + Decimal("1.25")


def test_a_breaker_and_a_wait_share_the_newest_version(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin, breaker={"budget_usd": "1.25"}, answer_default_hours=4)
    assert result.problems == []
    manifest = manifest_of(out)
    assert (manifest.schema_version, manifest.execution.answer_default_hours) == ("1.4", 4)


def test_without_a_breaker_the_manifest_is_as_it_was(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert "breaker" not in (out / "run.yaml").read_text()


@pytest.mark.parametrize(
    ("breaker", "message"),
    [
        ({"budget_usd": "0"}, "breaker.budget_usd is not positive"),
        ({"budget_usd": "0.01"}, "budget.breaker_model_usd is 0.01, under the"),
        ({"budget_usd": 1}, "budget_usd"),
        ({"spend": "1.00"}, "spend"),
    ],
)
def test_a_budget_that_cannot_be_used_is_refused(
    origin: Repo, tmp_path: Path, breaker: dict[str, object], message: str
) -> None:
    out, result = run_init(tmp_path, origin, breaker=breaker)
    found = result.problems or prepare(out, origin.root).problems
    assert any(message in item for item in found), found


def test_a_task_named_breaker_is_refused_when_the_step_is_on(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(
        tmp_path, origin, breaker={}, tasks=[task("breaker", checks=["has-reach"])]
    )
    assert any("a run with a breaker has no task named breaker" in item for item in result.problems)


def test_init_prints_a_ceiling_that_holds_the_breaker_and_the_pool(
    origin: Repo, tmp_path: Path
) -> None:
    only = run_init(tmp_path / "a", origin, breaker={"budget_usd": "1.25"})[1]
    total = manifest_of(tmp_path / "a" / "handoff").budget.total_usd
    assert only.ceiling == f"ceiling ${total + Decimal('1.25')}: ${total} total plus $1.25 breaker"
    both = run_init(
        tmp_path / "b",
        origin,
        breaker={"budget_usd": "1.25"},
        escalate_to="top",
        escalation_pool_usd="12.00",
    )[1]
    budget = manifest_of(tmp_path / "b" / "handoff").budget
    assert both.ceiling == (
        f"ceiling ${budget.gross_ceiling_usd}: ${budget.total_usd} total "
        "plus $12.00 escalation pool plus $1.25 breaker"
    )
    assert budget.gross_ceiling_usd == budget.total_usd + Decimal("13.25")


def test_a_breaker_budget_alone_can_take_a_run_over_the_approval_line(
    origin: Repo, tmp_path: Path
) -> None:
    plain_dir, _ = run_init(tmp_path / "plain", origin, tasks=[task(budget_usd="15.00")])
    plain = manifest_of(plain_dir)
    assert not over_line(gross_ceiling(plain))
    extra = RUN_APPROVAL_USD - plain.budget.gross_ceiling_usd + 1
    out, _ = run_init(
        tmp_path / "broken",
        origin,
        tasks=[task(budget_usd="15.00")],
        breaker={"budget_usd": str(extra)},
    )
    manifest = manifest_of(out)
    assert over_line(gross_ceiling(manifest))
    (problem,) = approval_problems(gross_ceiling(manifest), None)
    assert "over the $25 approval line" in problem
