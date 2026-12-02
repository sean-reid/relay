import pytest

from relay_domain.routes import CODE_TIERS, CodeTier
from relay_worker.sdk_worker import DEFAULT_ROUTES

FAMILY_OF = {
    "the smallest and cheapest model": "haiku",
    "the mid-range model": "sonnet",
    "the most capable model": "opus",
}


@pytest.mark.parametrize("tier", CODE_TIERS, ids=lambda tier: tier.policy)
def test_a_tier_describes_the_route_the_worker_runs(tier: CodeTier) -> None:
    route = DEFAULT_ROUTES[tier.policy]
    assert route.max_turns == tier.max_turns
    assert FAMILY_OF[tier.capability] in route.model
