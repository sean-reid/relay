import json
from pathlib import Path

import pytest
from test_review import agentctl, make, prepare, proved, slice_repo

from repo_fixture import Repo

LINE = "reproduces the reported failure"


def reported(repo: Repo, tmp_path: Path, script: str) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    path = out / "acceptance.json"
    document = json.loads(path.read_text())
    for check in document["checks"]:
        if check["id"] == "api-has-reach":
            check["argv"] = ["sh", "-c", script]
            check["expected_failure"] = "AssertionError: reach"
    path.write_text(json.dumps(document))
    prepare(repo, out)
    return out


def test_a_check_that_reproduces_the_reported_failure_says_so(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = reported(repo, tmp_path, 'echo "AssertionError: reach is missing"; exit 1')
    proved(repo, out, tmp_path, capsys)
    _, output = agentctl("review", str(out))
    assert output.count(LINE) == 1
    document = json.loads(agentctl("review", str(out), "--json")[1])
    states = {c["id"]: c["reported_failure"] for t in document["tasks"] for c in t["checks"]}
    assert states["api-has-reach"] == "reproduced"
    assert [name for name, state in states.items() if state] == ["api-has-reach"]


def test_a_check_that_failed_for_another_reason_does_not(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = reported(repo, tmp_path, 'echo "KeyError: sink"; exit 1')
    proved(repo, out, tmp_path, capsys)
    _, output = agentctl("review", str(out))
    assert LINE not in output
    assert "has not shown that it does" in " ".join(output.split())


def test_changing_the_expected_failure_after_proving_makes_the_handoff_stale(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = reported(repo, tmp_path, 'echo "AssertionError: reach is missing"; exit 1')
    proved(repo, out, tmp_path, capsys)
    assert agentctl("review", str(out))[0] == 0
    path = out / "acceptance.json"
    path.write_text(path.read_text().replace("AssertionError: reach", "Anything"))
    code, output = agentctl("review", str(out))
    assert code == 2
    assert "acceptance.json changed since prepare" in output
    assert LINE not in output
