import pytest
import yaml

from relay_domain.yamlio import load_yaml


def test_plain_documents_load() -> None:
    assert load_yaml('budget:\n  total_usd: "20.00"\ntasks: [a, b]\n') == {
        "budget": {"total_usd": "20.00"},
        "tasks": ["a", "b"],
    }


def test_a_second_block_cannot_override_the_one_a_reviewer_read() -> None:
    with pytest.raises(yaml.YAMLError, match="duplicate key 'budget'"):
        load_yaml('budget:\n  total_usd: "20.00"\nbudget:\n  total_usd: "900.00"\n')


def test_aliases_are_refused() -> None:
    with pytest.raises(yaml.YAMLError, match="aliases"):
        load_yaml("a: &x [1, 2]\nb: *x\n")
