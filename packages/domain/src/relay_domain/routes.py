"""The route policies a handoff may name, the same ones the worker can route."""

from dataclasses import dataclass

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
