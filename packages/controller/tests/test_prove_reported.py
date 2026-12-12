import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from prove_support import prepared, replace

from relay_controller.main import main
from repo_fixture import Repo

FAIL = 'echo "AssertionError: reach is missing"; exit 1'
OTHER = 'echo "KeyError: sink"; exit 1'


def prove(directory: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    code = main(["prove", str(directory), "--runner", "local", "--json"])
    out = capsys.readouterr()
    return code, json.loads(out.out), out.out + out.err


def check(document: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, dict[str, Any]] = {
        c["id"]: c for task in document["tasks"] for c in task["checks"]
    }
    return found[name]


def reported(script: str) -> Callable[[dict[str, Any]], None]:
    return lambda c: replace(
        c, "api-has-reach", argv=["sh", "-c", script], expected_failure="AssertionError: reach"
    )


def test_a_stub_failing_with_the_reported_error_fails(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document, _ = prove(prepared(repo, acceptance=reported(FAIL)), capsys)
    assert code == 0
    assert check(document, "api-has-reach")["classification"] == "fails"


def test_a_stub_failing_with_another_error_is_the_wrong_reason(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    code, document, _ = prove(prepared(repo, acceptance=reported(OTHER)), capsys)
    found = check(document, "api-has-reach")
    assert code == 1
    assert found["classification"] == "wrong_reason"
    assert found["reason"] == "it failed but not for the reported reason: KeyError: sink"


@pytest.mark.parametrize(
    ("pattern", "kind", "said"),
    [
        ("case-1: expected 1", "fails", "yes"),
        ("NoSuchError", "wrong_reason", "no"),
    ],
)
def test_a_held_out_check_says_only_whether_it_matched(
    repo: Repo, capsys: pytest.CaptureFixture[str], pattern: str, kind: str, said: str
) -> None:
    directory = prepared(
        repo,
        "held-out",
        acceptance=lambda c: replace(c, "api-held-out", expected_failure=pattern),
    )
    _, document, text = prove(directory, capsys)
    found = check(document, "api-held-out")
    assert found["classification"] == kind
    assert found["reason"].endswith(f"matches the reported failure: {said}")
    for leaked in ("the hidden answer", "case-1", "expected 1"):
        assert leaked not in text
