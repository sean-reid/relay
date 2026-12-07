"""What a budget must hold to pay for the first request of the route it funds."""

from collections.abc import Mapping
from decimal import Decimal

from relay_domain.catalog import load_catalog
from relay_domain.cost import RequestTooLargeError, reservation_nanos
from relay_domain.manifest import RunManifest
from relay_domain.money import format_usd, from_nanos, to_nanos
from relay_domain.pricing import PriceCatalog, UnknownModelError
from relay_domain.routes import DEFAULT_ROUTES, Route, can_escalate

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
    """Each budget that cannot pay for one request on the route it funds, with the least it
    must be. A route this release does not know is not checked."""
    catalog = catalog or load_catalog()
    problems: list[str] = []
    firsts: list[tuple[int, str]] = []
    for task in manifest.tasks:
        policy = str(task.route_policy)
        least = first_request_nanos(policy, catalog, routes)
        if least is None:
            continue
        firsts.append((least, policy))
        if to_nanos(task.model_budget_usd) < least:
            name = f"task {task.id} model_budget_usd"
            problems.append(_short(name, task.model_budget_usd, policy, least))
    problems += _escalation_problems(manifest, catalog, routes)
    if firsts:
        problems += _run_problems(manifest, *min(firsts))
    return problems


def _escalation_problems(
    manifest: RunManifest, catalog: PriceCatalog, routes: Mapping[str, Route]
) -> list[str]:
    escalation = manifest.execution.escalation
    if escalation is None:
        return []
    target = str(escalation.to)
    if not any(can_escalate(str(task.route_policy), target) for task in manifest.tasks):
        return []
    least = first_request_nanos(target, catalog, routes)
    if least is None:
        return []
    problems = []
    if to_nanos(escalation.task_budget_usd) < least:
        name = "execution.escalation.task_budget_usd"
        problems.append(_short(name, escalation.task_budget_usd, target, least))
    pool = manifest.budget.escalation_model_usd
    if pool is not None and to_nanos(pool) < least:
        problems.append(_short("budget.escalation_model_usd", pool, target, least))
    return problems


def _run_problems(manifest: RunManifest, least: int, policy: str) -> list[str]:
    budget = manifest.budget
    left = budget.model_usd - budget.verification_model_reserve_usd
    if to_nanos(left) >= least:
        return []
    shown = format_usd(from_nanos(least))
    needed = format_usd(budget.verification_model_reserve_usd + from_nanos(least))
    return [
        f"budget.model_usd is {budget.model_usd}, which leaves {left} after its "
        f"{budget.verification_model_reserve_usd} verification reserve, under the {shown} "
        f"the cheapest task's first request reserves on {policy}; "
        f"budget.model_usd must be at least {needed}"
    ]
