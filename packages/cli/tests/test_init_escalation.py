"""agentctl init with escalate_to: the handoff it writes, prepare and review on it, and the spec faults."""

import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, run_init, task, write_spec
from test_init import origin as origin
from test_init_lean import lean_repo, proof_task
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.review import build
from relay_cli.review_text import render
from repo_fixture import Repo

BUDGET_AND_EXECUTION = """\
budget:
  total_usd: '{total}'
  model_usd: '{model}'
  compute_usd: '0.50'
  other_usd: '0.50'
  verification_model_reserve_usd: '{reserve}'
  escalation_model_usd: '{pool}'
execution:
  max_parallel_tasks: 1
  deadline_hours: 168
  escalation:
    to: top-code@2
    task_budget_usd: '{task}'
    max_attempts: {attempts}
"""


def block(out: Path) -> str:
    text = (out / "run.yaml").read_text()
    return text[text.index("budget:") : text.index("\ntasks:") + 1]


def agentctl(*arguments: str) -> tuple[int, str]:
    done = CliRunner().invoke(app, list(arguments))
    return done.exit_code, done.output


def test_a_code_spec_with_escalation_writes_the_block_and_the_pool(
    origin: Repo, tmp_path: Path
) -> None:
    tasks = [task("a"), task("b", tier="standard"), task("c", tier="top")]
    out, result = run_init(tmp_path, origin, tasks=tasks, escalate_to="top")
    assert result.problems == []
    assert block(out) == BUDGET_AND_EXECUTION.format(
        total="21.20", model="19.20", reserve="3.20", pool="24.00", task="12.00", attempts=2
    )
    assert result.ceiling == "ceiling $45.20: $21.20 total plus $24.00 escalation pool"


def test_stated_figures_replace_the_defaults(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(
        tmp_path,
        origin,
        escalate_to="top",
        escalation_task_budget_usd="8.00",
        escalation_max_attempts=3,
        escalation_pool_usd="20.00",
    )
    assert result.problems == []
    made = manifest_of(out)
    assert made.execution.escalation is not None
    assert made.execution.escalation.task_budget_usd == Decimal("8.00")
    assert made.execution.escalation.max_attempts == 3
    assert made.budget.escalation_model_usd == Decimal("20.00")
    assert made.budget.gross_ceiling_usd == made.budget.total_usd + Decimal("20.00")


def test_a_lean_spec_with_escalation_writes_the_block(origin: Repo, tmp_path: Path) -> None:
    out, result = run_init(
        tmp_path,
        lean_repo(origin),
        checks=[],
        tasks=[proof_task(tier="standard")],
        escalate_to="top",
    )
    assert result.problems == []
    assert block(out) == BUDGET_AND_EXECUTION.format(
        total="5.60", model="3.60", reserve="0.60", pool="12.00", task="12.00", attempts=2
    )
    assert result.ceiling == "ceiling $17.60: $5.60 total plus $12.00 escalation pool"


def test_prepare_accepts_it_and_review_shows_the_pool_and_the_ceiling(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task("a"), task("b")], escalate_to="top")
    assert result.problems == []
    prepared = prepare(out, origin.root)
    assert prepared.problems == []
    assert prepared.ready
    code, output = agentctl("review", str(out), "--repo", str(origin.root))
    flat = re.sub(r"\s+", " ", output)
    gross = manifest_of(out).budget.gross_ceiling_usd
    money = flat.split(" MONEY ")[1].split(" PUBLICATION ")[0]
    assert "starts: tasks a, b on the small tier may move to the top tier." in money, (code, output)
    assert "gets up to $12.00 and 2 attempts there." in money, (code, output)
    added = f"adds at most $24.00 (the escalation pool), included in the ${gross} ceiling"
    assert added in money, (code, output)
    agreed = flat.split(" YOU ARE AGREEING TO ")[1]
    assert "tasks a, b on the small tier may move to the top tier" in agreed, (code, output)
    assert added in agreed, (code, output)
    assert f"gross ceiling ${gross}" in flat, (code, output)


def test_init_prints_the_ceiling_before_the_next_step(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec", escalate_to="top")
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(origin.root))
    assert code == 0, output
    lines = [line for line in output.splitlines() if not line.startswith("warning")]
    assert lines[0].startswith("ceiling $")
    assert "escalation pool" in lines[0]
    assert lines[1].startswith(f"wrote {out}")


def test_a_spec_without_escalation_prints_no_ceiling_line(origin: Repo, tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec")
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(origin.root))
    assert code == 0
    assert "ceiling" not in output
    assert "escalat" not in (out / "run.yaml").read_text()


def test_the_help_states_the_pool_default() -> None:
    plain = re.sub(r"\x1b\[[0-9;]*m", "", agentctl("init", "--help")[1])
    flat = re.sub(r"[\s│]+", " ", plain)
    assert "escalate_to" in flat
    assert "escalation_pool_usd to the task budget times the code tasks on a cheaper tier" in flat


@pytest.mark.parametrize(
    ("fields", "tasks", "named"),
    [
        ({"escalate_to": "huge"}, None, "is not a tier; the tiers are small, standard, top"),
        ({"escalate_to": "top"}, [task(tier="top")], "has nothing to escalate"),
        ({"escalate_to": "standard"}, [task(tier="top")], "has nothing to escalate"),
        ({"escalate_to": "top"}, [task(kind="documentation")], "has nothing to escalate"),
        ({"escalate_to": ["top"]}, None, "escalate_to ['top'] is not a tier"),
        ({"escalate_to": {"tier": "top"}}, None, "escalate_to {'tier': 'top'} is not a tier"),
        ({"escalate_to": 3}, None, "escalate_to 3 is not a tier"),
        (
            {"escalate_to": "top", "escalation_pool_usd": "5.00"},
            None,
            "escalation_pool_usd 5.00 is below one escalated task's budget 12.00",
        ),
        (
            {
                "escalate_to": "top",
                "escalation_task_budget_usd": "4.00",
                "escalation_pool_usd": "3.99",
            },
            None,
            "below one escalated task's budget 4.00",
        ),
        ({"escalation_pool_usd": "20.00"}, None, "need escalate_to"),
        ({"escalation_max_attempts": 2}, None, "need escalate_to"),
        ({"escalation_task_budget_usd": "5.00"}, None, "need escalate_to"),
    ],
)
def test_spec_problems_are_named(
    origin: Repo,
    tmp_path: Path,
    fields: dict[str, Any],
    tasks: list[dict[str, Any]] | None,
    named: str,
) -> None:
    extra = {"tasks": tasks} if tasks else {}
    out, result = run_init(tmp_path, origin, **fields, **extra)
    assert any(named in problem for problem in result.problems), result.problems
    assert not out.exists()


def test_a_documentation_task_beside_code_tasks_is_not_counted_and_is_warned(
    origin: Repo, tmp_path: Path
) -> None:
    tasks = [task("a"), task("b", tier="standard"), task("doc", kind="documentation")]
    out, result = run_init(tmp_path, origin, tasks=tasks, escalate_to="top")
    assert result.problems == []
    assert manifest_of(out).budget.escalation_model_usd == Decimal("24.00")
    assert (
        "task doc runs on grounded-writing@2, which is not a code tier and will not escalate"
        in result.warnings
    )


def test_a_task_dearer_than_the_target_is_not_counted_and_is_warned(
    origin: Repo, tmp_path: Path
) -> None:
    tasks = [task("a"), task("b", tier="top")]
    out, result = run_init(tmp_path, origin, tasks=tasks, escalate_to="standard")
    assert result.problems == []
    assert manifest_of(out).budget.escalation_model_usd == Decimal("3.00")
    assert any(
        "task b runs on top-code@2, dearer than standard-code@2" in w for w in result.warnings
    )


def test_the_default_task_budget_is_the_one_a_task_on_the_target_tier_gets(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, escalate_to="standard", tasks=[task(tier="small")])
    assert result.problems == []
    made = manifest_of(out)
    assert made.execution.escalation is not None
    assert made.execution.escalation.task_budget_usd == Decimal("3.00")
    assert made.budget.escalation_model_usd == Decimal("3.00")


def test_a_zero_task_budget_gets_one_refusal_not_two(origin: Repo, tmp_path: Path) -> None:
    _, result = run_init(
        tmp_path,
        origin,
        escalate_to="top",
        escalation_task_budget_usd="0.00",
        escalation_pool_usd="5.00",
    )
    (problem,) = result.problems
    assert "escalation_task_budget_usd is not positive" in problem
    assert "below one escalated task's budget" not in problem


def test_init_refuses_a_task_budget_that_cannot_pay_for_one_request(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task(tier="standard", budget_usd="0.34")])
    assert not result.written
    assert any(
        "task api model_budget_usd is 0.34" in problem and "it must be at least 0.35" in problem
        for problem in result.problems
    ), result.problems
    assert not out.exists()
    _out, result = run_init(
        tmp_path / "again", origin, tasks=[task(tier="standard", budget_usd="0.35")]
    )
    assert result.problems == []


def test_init_refuses_an_escalated_task_budget_that_cannot_pay_for_one_request(
    origin: Repo, tmp_path: Path
) -> None:
    _out, result = run_init(
        tmp_path,
        origin,
        tasks=[task()],
        escalate_to="top",
        escalation_task_budget_usd="0.69",
        escalation_pool_usd="0.69",
    )
    assert not result.written
    (problem,) = result.problems
    assert problem.startswith("execution.escalation.task_budget_usd is 0.69")
    assert "it must be at least 0.70" in problem


def test_small_tier_tasks_at_one_dollar_with_a_standard_pool_are_funded(
    origin: Repo, tmp_path: Path
) -> None:
    _out, result = run_init(
        tmp_path,
        origin,
        tasks=[task("a", budget_usd="1.00"), task("b", budget_usd="1.00")],
        escalate_to="standard",
        escalation_pool_usd="12.00",
    )
    assert result.problems == []
    assert result.written


def test_review_names_only_the_tasks_that_can_move_up(origin: Repo, tmp_path: Path) -> None:
    tasks = [task("a"), task("b", tier="standard"), task("doc", kind="documentation")]
    out, result = run_init(tmp_path, origin, tasks=tasks, escalate_to="standard")
    assert result.problems == []
    assert prepare(out, origin.root).problems == []
    _code, output = agentctl("review", str(out), "--repo", str(origin.root))
    flat = re.sub(r"\s+", " ", output)
    assert "starts: task a on the small tier may move to the standard tier." in flat, output
    assert output.count("then 2 on standard-code@1") == 1, output


def test_review_of_a_spec_without_escalation_says_nothing_of_moving_up(
    origin: Repo, tmp_path: Path
) -> None:
    out, result = run_init(tmp_path, origin)
    assert result.problems == []
    assert prepare(out, origin.root).problems == []
    _code, output = agentctl("review", str(out), "--repo", str(origin.root))
    assert "YOU ARE AGREEING TO" in output
    assert "may move" not in output
    assert "escalation" not in output


@pytest.mark.parametrize(
    ("carried", "said"),
    [
        (["a"], "starts: task b on the small tier may move to the standard tier."),
        (["a", "b"], "no task left to run can move to the standard tier, but the $6.00"),
    ],
)
def test_review_does_not_say_a_carried_task_may_move_up(
    origin: Repo, tmp_path: Path, carried: list[str], said: str
) -> None:
    out, result = run_init(tmp_path, origin, tasks=[task("a"), task("b")], escalate_to="standard")
    assert result.problems == []
    assert prepare(out, origin.root).problems == []
    data = build(out, origin.root)
    taken = [
        {"id": name, "from_task": name, "from_run": "r1", "attempt": "1", "spent_usd": None}
        for name in carried
    ]
    data["carry"] = data["carry"] | {"state": "current", "from_run": "r1", "carried": taken}
    flat = re.sub(r"\s+", " ", render(data))
    assert flat.count(said) == 2, flat
