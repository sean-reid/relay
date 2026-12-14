"""No worker, broker, notify or lifecycle role can reach a repository's notes in the table."""

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infra" / "relay"
KEY = "REPO#octo-org/example"
LISTED = re.compile(
    r'test\s*=\s*"([\w:]+)"\s*variable\s*=\s*"dynamodb:LeadingKeys"\s*'
    r"values\s*=\s*(\[[^\]]*\]|local\.\w+)"
)


def leading_patterns(text: str) -> list[list[str]]:
    found = []
    for test, listed in LISTED.findall(text):
        if test == "Null":
            continue
        if listed.startswith("local."):
            name = listed.removeprefix("local.")
            listed = re.search(rf"{name}\s*=\s*(\[[^\]]*\])", text).group(1)  # type: ignore[union-attr]
        found.append(re.findall(r'"([^"]+)"', listed))
    return found


def test_no_leading_key_a_machine_role_may_use_matches_a_repository_notes_item() -> None:
    files = sorted(INFRA.glob("worker*.tf"))
    assert {file.name for file in files} >= {"worker_iam.tf", "worker_broker.tf"}
    checked = 0
    for file in files:
        for patterns in leading_patterns(file.read_text()):
            checked += 1
            assert patterns, file.name
            assert not any(fnmatch.fnmatchcase(KEY, pattern) for pattern in patterns), file.name
    assert checked >= 6
