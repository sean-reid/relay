"""The OpenTofu versions infra accepts, read from required_version in its versions.tf files."""

import re
from pathlib import Path

from relay_cloud.errors import CloudError

_CLAUSE = re.compile(r"^(>=|<=|!=|~>|>|<|=)?\s*([0-9]+(?:\.[0-9]+){0,2})$")
_REQUIRED = re.compile(r'^\s*required_version\s*=\s*"([^"]+)"', re.MULTILINE)

Version = tuple[int, int, int]


def parse(version: str) -> Version:
    numbers = [int(part) for part in version.split(".")]
    major, minor, patch = [*numbers, 0, 0][:3]
    return (major, minor, patch)


def _pessimistic_upper(text: str) -> Version:
    depth = max(len(text.split(".")) - 1, 1)
    parts = list(parse(text))
    parts[depth - 1] += 1
    return (parts[0], parts[1] if depth > 1 else 0, 0)


def satisfies(version: str, constraint: str) -> bool:
    found = parse(version)
    for clause in constraint.split(","):
        match = _CLAUSE.match(clause.strip())
        if match is None:
            raise CloudError(f"I can't read the version rule {constraint!r} in infra.")
        operator, text = match.group(1) or "=", match.group(2)
        bound = parse(text)
        checks = {
            ">=": found >= bound,
            "<=": found <= bound,
            "!=": found != bound,
            ">": found > bound,
            "<": found < bound,
            "=": found == bound,
            "~>": bound <= found < _pessimistic_upper(text),
        }
        if not checks[operator]:
            return False
    return True


def required(directory: Path) -> str:
    match = _REQUIRED.search((directory / "versions.tf").read_text())
    if match is None:
        raise CloudError(
            f"{directory}/versions.tf has no required_version. Use an intact copy of relay."
        )
    return match.group(1)
