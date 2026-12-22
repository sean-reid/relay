"""The route policies a handoff may name, the same ones the worker can route."""

from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import Field

from relay_domain.base import Contract

STANDARD_CODE = "standard-code@1"
GROUNDED_WRITING = "grounded-writing@1"
SMALL_CODE = "small-code@1"
TOP_CODE = "top-code@1"
ROUTE_POLICY_NAMES = (STANDARD_CODE, GROUNDED_WRITING, SMALL_CODE, TOP_CODE)


@dataclass(frozen=True)
class CodeTier:
    """What a code route policy is, in the terms a model asked to judge it can be given."""

    policy: str
    capability: str
    max_turns: int


CODE_TIERS = (
    CodeTier(SMALL_CODE, "the smallest and cheapest model", 60),
    CodeTier(STANDARD_CODE, "the mid-range model", 60),
    CodeTier(TOP_CODE, "the most capable model", 120),
)


def known_policies(names: tuple[str, ...] | list[str] = ROUTE_POLICY_NAMES) -> str:
    return ", ".join(sorted(names))


def route_policy_problem(name: str, what: str) -> str | None:
    """Why `name` cannot be the route policy of `what`, or None."""
    if name not in ROUTE_POLICY_NAMES:
        return f"{what} names the route policy {name}, which does not exist; the known ones are {known_policies()}"
    return None


CODE_ORDER = (SMALL_CODE, STANDARD_CODE, TOP_CODE)


def escalation_refusal(policy: str, to: str) -> str | None:
    """Why a task on `policy` never escalates to `to`, or None when it can.

    A task escalates only from a code tier strictly cheaper than `to`, in the order small,
    standard, top. Anything else (a documentation task, a task already on `to`, a task on a
    dearer tier, a target that is not a code tier) stays on its own policy.
    """
    if policy == to:
        return f"already runs on {to}"
    if policy not in CODE_ORDER:
        return f"runs on {policy}, which is not a code tier"
    if to not in CODE_ORDER:
        return f"cannot escalate to {to}, which is not a code tier"
    if CODE_ORDER.index(policy) > CODE_ORDER.index(to):
        return f"runs on {policy}, dearer than {to}"
    return None


def can_escalate(policy: str, to: str) -> bool:
    return escalation_refusal(policy, to) is None


STANDARD_MODEL = "claude-sonnet-5-5"
SMALL_MODEL = "claude-haiku-5-5"
TOP_MODEL = "claude-opus-5-5"


class Route(Contract):
    """Model, depth, and ceilings for one route policy."""

    model: str = Field(min_length=1)
    effort: str
    max_output_tokens: int = Field(ge=1)
    max_turns: int = Field(ge=1)


STANDARD_ROUTE = Route(
    model=STANDARD_MODEL, effort="medium", max_output_tokens=32_000, max_turns=60
)
GROUNDED_WRITING_ROUTE = Route(
    model=STANDARD_MODEL, effort="medium", max_output_tokens=16_000, max_turns=60
)
SMALL_ROUTE = Route(model=SMALL_MODEL, effort="medium", max_output_tokens=32_000, max_turns=60)
TOP_ROUTE = Route(model=TOP_MODEL, effort="high", max_output_tokens=32_000, max_turns=120)
DEFAULT_ROUTES: Mapping[str, Route] = {
    STANDARD_CODE: STANDARD_ROUTE,
    GROUNDED_WRITING: GROUNDED_WRITING_ROUTE,
    SMALL_CODE: SMALL_ROUTE,
    TOP_CODE: TOP_ROUTE,
}


REVIEW_ORDER = (STANDARD_CODE, TOP_CODE, SMALL_CODE)


def review_policy(policy: str, routes: Mapping[str, Route] = DEFAULT_ROUTES) -> str:
    """The route policy a review of an attempt that ran on `policy` runs on: the first of
    standard, top and small whose model is not the attempt's, else the attempt's own."""
    own = routes.get(policy)
    for name in REVIEW_ORDER:
        route = routes.get(name)
        if route is not None and (own is None or route.model != own.model):
            return name
    return policy


def model_of(policy: str, routes: Mapping[str, Route] = DEFAULT_ROUTES) -> str | None:
    found = routes.get(policy)
    return None if found is None else found.model
