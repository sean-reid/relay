"""What a budget must hold to pay for the first request of the route it funds."""

from collections.abc import Mapping
from decimal import Decimal

from relay_domain.catalog import load_catalog
from relay_domain.cost import RequestTooLargeError, reservation_nanos
from relay_domain.manifest import RunManifest
from relay_domain.money import format_usd, from_nanos, to_nanos
from relay_domain.pricing import PriceCatalog, UnknownModelError
from relay_domain.routes import DEFAULT_ROUTES, SMALL_CODE, Route, can_escalate

# One live first request counted 4,524 prompt tokens: the bundled CLI's system prompt and tool
# definitions with a one-line brief. The rest is room for a task's brief, context and feedback.
PROMPT_ALLOWANCE_TOKENS = 12_000


def route_reservation(route: Route, catalog: PriceCatalog, prompt_tokens: int = 0) -> int:
    """The nanodollars the gateway reserves for one request on `route` with `prompt_tokens`
    of prompt and the route's whole output ceiling."""
    return reservation_nanos(prompt_tokens, route.max_output_tokens, catalog.price(route.model))


def first_request_nanos(
    policy: str, catalog: PriceCatalog, routes: Mapping[str, Route] = DEFAULT_ROUTES
) -> int | None:
    """What the first request of an attempt on `policy` reserves, or None for a route or a
    model this release does not know."""
    route = routes.get(policy)
    if route is None:
        return None
    try:
        return route_reservation(route, catalog, PROMPT_ALLOWANCE_TOKENS)
    except (UnknownModelError, RequestTooLargeError):
        return None


def _short(name: str, budget: Decimal, policy: str, least: int) -> str:
    shown = format_usd(from_nanos(least))
    return (
        f"{name} is {budget}, under the {shown} one {policy} request reserves "
        f"({PROMPT_ALLOWANCE_TOKENS} prompt tokens plus the route's output ceiling); "
        f"it must be at least {shown}"
    )


def funding_problems(
    manifest: RunManifest,
    catalog: PriceCatalog | None = None,
    routes: Mapping[str, Route] = DEFAULT_ROUTES,
) -> list[str]:
    """Each task budget that cannot pay for one request on the route it funds, with the least it
    must be. The manifest already holds the run's budget and the escalation pool to at least one
    task's. A route this release does not know is not checked."""
    catalog = catalog or load_catalog()
    problems: list[str] = []
    for task in manifest.tasks:
        policy = str(task.route_policy)
        least = first_request_nanos(policy, catalog, routes)
        if least is not None and to_nanos(task.model_budget_usd) < least:
            name = f"task {task.id} model_budget_usd"
            problems.append(_short(name, task.model_budget_usd, policy, least))
    breaker = manifest.budget.breaker_model_usd
    least = first_request_nanos(SMALL_CODE, catalog, routes)
    if breaker is not None and least is not None and to_nanos(breaker) < least:
        problems.append(_short("budget.breaker_model_usd", breaker, SMALL_CODE, least))
    escalation = manifest.execution.escalation
    if escalation is None:
        return problems
    target = str(escalation.to)
    if not any(can_escalate(str(task.route_policy), target) for task in manifest.tasks):
        return problems
    least = first_request_nanos(target, catalog, routes)
    if least is not None and to_nanos(escalation.task_budget_usd) < least:
        name = "execution.escalation.task_budget_usd"
        problems.append(_short(name, escalation.task_budget_usd, target, least))
    return problems
