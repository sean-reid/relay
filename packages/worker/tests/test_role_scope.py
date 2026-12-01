"""The worker role's statements against what the loop does to DynamoDB Local and the S3 server.

The loop runs for real, scripted, with a recorder on its clients (see role_scenario). Every
recorded check must be allowed by the statements in `worker_iam.tf`, and the statements must
grant nothing the recording did not use, so a change to either side fails here.
"""

from pathlib import Path

import pytest
from aws_recorder import Touch
from iam_text import WORKER_IAM, Check, Statement, allows, statements, unused
from role_scenario import cloud_with_recorder, run


def checks_of(touches: list[Touch]) -> list[Check]:
    found = []
    for touch in touches:
        if touch.action.startswith("dynamodb:"):
            index = touch.path if touch.resource == "index" else ""
            found.append(
                Check(touch.action, "dynamodb", touch.resource, touch.resource, touch.keys, index)
            )
        else:
            found.append(Check(touch.action, "s3", touch.resource, touch.resource, (), touch.path))
    return found


def refused(found: list[Statement], checks: list[Check]) -> list[Check]:
    return [check for check in checks if not allows(found, check)]


def changed(replace: str, by: str) -> list[Statement]:
    text = WORKER_IAM.read_text("utf-8")
    assert text.count(replace) == 1, replace
    return statements(text.replace(replace, by))


def test_the_role_allows_what_the_loop_does_and_nothing_more(
    cloud_settings: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, recorder = cloud_with_recorder(cloud_settings, monkeypatch)
    checks = checks_of(run(backend, recorder, tmp_path))
    assert recorder.refused == []
    found = statements()

    assert refused(found, checks) == []
    assert unused(found, checks) == []

    seen = {(c.action, c.name, c.keys[0] if c.keys else c.path.split("/")[0]) for c in checks}
    assert ("dynamodb:DeleteItem", "table", "STORE") in seen
    assert ("dynamodb:BatchGetItem", "table", "OUTBOX") in seen
    assert ("dynamodb:PutItem", "table", "LIFECYCLE") in seen
    assert ("dynamodb:Query", "index", "RUNS") in seen
    assert ("s3:ListBucket", "evidence", "runs") in seen
    assert ("s3:PutObject", "evidence", "probe") in seen
    assert ("s3:GetObject", "inputs", "inputs") in seen
    assert {c.action for c in checks if c.name == "inputs"} == {"s3:GetObject"}

    narrowed = {
        "an action the loop uses is removed": changed('"dynamodb:UpdateItem", ', ""),
        "a partition the loop uses is removed": changed('"OUTBOX", "LIFECYCLE"]', '"OUTBOX"]'),
        "the lock delete is removed": changed('"dynamodb:DeleteItem"', '"dynamodb:Query"'),
        "the evidence listing moves": changed('["runs/*"]', '["inputs/*"]'),
        "the index is another one": changed("/index/gsi1", "/index/gsi2"),
        "the evidence objects are fewer": changed("/runs/*/evidence/*", "/runs/*/other/*"),
    }
    for what, role in narrowed.items():
        assert refused(role, checks), what

    widened = {
        "an action the loop never uses": changed(
            '"dynamodb:PutItem"]', '"dynamodb:PutItem", "dynamodb:BatchWriteItem"]'
        ),
        "a partition the loop never touches": changed(
            '"OUTBOX", "LIFECYCLE"]', '"OUTBOX", "LIFECYCLE", "KEY#*"]'
        ),
        "a prefix the loop never lists": changed('["runs/*"]', '["runs/*", "probe/*"]'),
        "an object path the loop never reads": changed("/inputs/*", "/*"),
    }
    for what, role in widened.items():
        assert refused(role, checks) == [], what
        assert unused(role, checks), what
