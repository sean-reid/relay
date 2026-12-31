import pytest

from relay_domain.catalog import load_catalog
from relay_domain.routes import (
    CODE_TIERS,
    DEFAULT_ROUTES,
    ROUTE_POLICY_NAMES,
    can_escalate,
    escalation_refusal,
    model_of,
    review_policy,
)

MODELS = {
    "small-code@2": "claude-haiku-5-5",
    "standard-code@2": "claude-sonnet-5-6",
    "grounded-writing@2": "claude-sonnet-5-6",
    "top-code@2": "claude-opus-5-6",
    "small-code@1": "claude-haiku-5-5",
    "standard-code@1": "claude-sonnet-5-5",
    "grounded-writing@1": "claude-sonnet-5-5",
    "top-code@1": "claude-opus-5-5",
}

REVIEWERS = {
    "small-code@2": "standard-code@2",
    "standard-code@2": "top-code@2",
    "grounded-writing@2": "top-code@2",
    "top-code@2": "standard-code@2",
    "small-code@1": "standard-code@1",
    "standard-code@1": "top-code@1",
    "grounded-writing@1": "top-code@1",
    "top-code@1": "standard-code@1",
}


def test_each_policy_keeps_its_model() -> None:
    assert {name: route.model for name, route in DEFAULT_ROUTES.items()} == MODELS, (
        "a policy keeps its model: give the newer one a new @version and keep the old entry, "
        "add its published price to a new catalog under relay_domain/catalogs, keep REVIEW_ORDER "
        "on a different model from each author, and check that routing advice and the pass "
        "chances of an estimate still find the new policy by its tier"
    )


@pytest.mark.parametrize("policy", ROUTE_POLICY_NAMES)
def test_the_author_and_the_reviewer_of_every_policy_are_priced(policy: str) -> None:
    catalog = load_catalog()
    for name in (policy, review_policy(policy)):
        model = model_of(name)
        assert model is not None
        catalog.price(model)


@pytest.mark.parametrize("policy", ROUTE_POLICY_NAMES)
def test_the_reviewer_is_another_model_of_the_same_version(policy: str) -> None:
    assert review_policy(policy) == REVIEWERS[policy]
    assert model_of(review_policy(policy)) != model_of(policy)


def test_new_handoffs_are_judged_on_the_newest_version() -> None:
    assert [tier.policy for tier in CODE_TIERS] == [
        "small-code@2",
        "standard-code@2",
        "top-code@2",
    ]


@pytest.mark.parametrize(
    ("policy", "to"), [("standard-code@1", "top-code@2"), ("small-code@2", "standard-code@1")]
)
def test_a_task_escalates_to_a_dearer_tier_of_another_version(policy: str, to: str) -> None:
    assert can_escalate(policy, to)


def test_a_task_never_escalates_to_another_version_of_its_own_tier() -> None:
    assert escalation_refusal("top-code@1", "top-code@2") == (
        "runs on top-code@1, the same tier as top-code@2"
    )
