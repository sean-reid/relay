import pytest
import yaml

from relay_domain.loading import load_json, load_yaml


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


@pytest.mark.parametrize(
    "text", ["base: {a: 1}\nrun:\n  <<: {a: 2}\n", "? [a, b]\n: 1\n", "? {a: 1}\n: 1\n"]
)
def test_merge_keys_and_compound_keys_are_refused(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        load_yaml(text)


def test_nested_duplicates_are_found() -> None:
    with pytest.raises(yaml.YAMLError, match="duplicate key 'a'"):
        load_yaml("outer:\n  - a: 1\n    a: 2\n")


def test_json_duplicate_keys_are_refused() -> None:
    assert load_json('{"a": {"b": 1}}') == {"a": {"b": 1}}
    with pytest.raises(ValueError, match="duplicate key 'target'"):
        load_json('{"checks": [{"target": "a", "target": "b"}]}')
