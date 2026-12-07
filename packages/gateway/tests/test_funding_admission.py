from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from relay_domain.catalog import load_catalog
from relay_domain.funding import PROMPT_ALLOWANCE_TOKENS, funding_problems
from relay_domain.manifest import RunManifest
from relay_domain.money import to_nanos
from relay_domain.routes import DEFAULT_ROUTES, STANDARD_CODE, TOP_CODE
from relay_gateway.admission import Admitter, AttemptBinding
from relay_gateway.ledger import InsufficientFundsError, MemoryLedger

HANDOFF = Path(__file__).parents[3] / "fixtures" / "handoffs" / "finite-model-demo"
NANO = Decimal("0.000000001")
TASK = "rust-implementation"


def _manifest(task_budget: Decimal, escalated: Decimal = Decimal("12.00")) -> RunManifest:
    data: dict[str, Any] = yaml.safe_load((HANDOFF / "run.yaml").read_text())
    data["budget"]["escalation_model_usd"] = format(escalated, "f")
    data["execution"]["escalation"] = {"to": TOP_CODE, "task_budget_usd": format(escalated, "f")}
    next(task for task in data["tasks"] if task["id"] == TASK)["model_budget_usd"] = format(
        task_budget, "f"
    )
    return RunManifest.model_validate(data)


def _admit(manifest: RunManifest, rung: int = 0) -> None:
    """The first request of an attempt, of the allowed prompt size, through the real admitter
    and a ledger limited by the manifest's own figures, the way the worker sets them."""
    route = DEFAULT_ROUTES[TOP_CODE if rung else STANDARD_CODE]
    binding = AttemptBinding(
        run_id="r1",
        task_id=TASK,
        attempt_id="a1",
        month="2026-11",
        model=route.model,
        max_output_tokens=route.max_output_tokens,
        rung=rung,
    )
    escalation, pool = manifest.execution.escalation, manifest.budget.escalation_model_usd
    assert escalation is not None
    assert pool is not None
    task = escalation.task_budget_usd if rung else manifest.task(TASK).model_budget_usd
    run = pool if rung else manifest.budget.model_usd
    _, wide, narrow, attempt = binding.scopes[:4]
    limits = dict.fromkeys(binding.scopes, to_nanos(Decimal("1000")))
    limits |= {wide: to_nanos(run), narrow: to_nanos(task), attempt: to_nanos(task)}
    Admitter(MemoryLedger(limits), load_catalog()).admit(
        binding,
        "q1",
        model=route.model,
        prompt_tokens=PROMPT_ALLOWANCE_TOKENS,
        max_tokens=route.max_output_tokens,
    )


def test_a_budget_the_check_accepts_is_admitted_and_one_nanodollar_under_is_refused() -> None:
    least = Decimal("0.35")
    at = _manifest(least)
    assert funding_problems(at) == []
    _admit(at)
    under = _manifest(least - NANO)
    assert len(funding_problems(under)) == 1
    with pytest.raises(InsufficientFundsError):
        _admit(under)


def test_the_escalation_budgets_are_admitted_at_the_least_and_refused_under_it() -> None:
    least = Decimal("0.70")
    at = _manifest(Decimal("1.00"), least)
    assert funding_problems(at) == []
    _admit(at, rung=1)
    under = _manifest(Decimal("1.00"), least - NANO)
    assert len(funding_problems(under)) == 1
    with pytest.raises(InsufficientFundsError):
        _admit(under, rung=1)
