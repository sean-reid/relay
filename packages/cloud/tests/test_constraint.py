import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from relay_cloud import checkout, constraint
from relay_cloud.errors import CloudError

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("version", "rule", "expected"),
    [
        ("1.12.4", ">= 1.12.4, < 2.0.0", True),
        ("1.12.3", ">= 1.12.4, < 2.0.0", False),
        ("1.13.10", ">= 1.12.4, < 2.0.0", True),
        ("2.0.0", ">= 1.12.4, < 2.0.0", False),
        ("1.12.9", "~> 1.12.4", True),
        ("1.13.0", "~> 1.12.4", False),
        ("1.99.0", "~> 1.12", True),
        ("2.0.0", "~> 1.12", False),
        ("1.12.4", "= 1.12.4", True),
        ("1.12.5", "!= 1.12.5", False),
    ],
)
def test_a_version_is_checked_against_the_rule(version: str, rule: str, expected: bool) -> None:
    assert constraint.satisfies(version, rule) is expected


def test_a_rule_it_cannot_read_is_an_error() -> None:
    with pytest.raises(CloudError, match="can't read the version rule"):
        constraint.satisfies("1.12.4", "around 1.12")


def test_every_infra_directory_states_one_rule_and_it_is_the_one_the_command_uses() -> None:
    rules = {
        constraint.required(ROOT / "infra" / name) for name in ("bootstrap", "relay", "platform")
    }
    assert rules == {">= 1.12.4, < 2.0.0"}
    assert checkout.find().root == ROOT


def _tofu_versions(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "tofu_version":
                found.add(str(value))
            elif key == "tofu":
                found.update(str(v) for v in (value if isinstance(value, list) else [value]))
            else:
                found |= _tofu_versions(value)
    elif isinstance(node, list):
        for item in node:
            found |= _tofu_versions(item)
    return found


def test_ci_checks_the_oldest_and_a_newer_version_the_rule_accepts() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    times = json.loads((ROOT / "packages/cloud/ci_times.json").read_text())
    versions = _tofu_versions(workflow) - {"${{ matrix.tofu }}"}
    versions |= {times["pinned"]["tofu"], times["newer"]["tofu"]}
    rule = constraint.required(ROOT / "infra" / "platform")
    assert versions >= {"1.12.4", "1.13.10"}
    assert all(constraint.satisfies(version, rule) for version in versions)


def test_ci_plans_the_example_with_the_oldest_terraform_the_rule_accepts_and_the_newest_here() -> (
    None
):
    text = (ROOT / ".github/workflows/ci.yml").read_text()
    versions = set(re.findall(r"'(1\.[0-9]+\.[0-9]+)'", text.split("terraform_version:")[1]))
    rule = constraint.required(ROOT / "infra" / "relay")
    assert versions - {"1.12.4"} == {"1.13.0", "1.17.2"}
    assert all(constraint.satisfies(version, rule) for version in versions - {"1.12.4"})
    assert not constraint.satisfies("1.12.2", rule)
