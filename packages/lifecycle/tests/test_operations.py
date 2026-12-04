"""Every AWS operation a tick makes is one the function's role allows, in the shape it allows it."""

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

from hung_fixture import LOST, MIN, boot, running

from records_fixture import T0
from relay_domain.lifecycle import Alert, AlertKind, HostUpdate, Parked, Sleep, Why
from relay_domain.work import MONTH_ACTOR
from rig_fixture import INSTANCE, Rig

ROOT = Path(__file__).resolve().parents[3]
POLICY = ROOT / "infra" / "platform" / "worker_lifecycle.tf"
INPUT_KEY = re.compile(r"^inputs/[0-9a-f]{64}/(manifest|bundle)\.json$")
TRANSACTED = {
    "Put": "dynamodb:PutItem",
    "Update": "dynamodb:UpdateItem",
    "Delete": "dynamodb:DeleteItem",
    "ConditionCheck": "dynamodb:ConditionCheckItem",
}
SERVICE = {
    "DescribeInstances": "ec2:DescribeInstances",
    "StartInstances": "ec2:StartInstances",
    "StopInstances": "ec2:StopInstances",
    "DescribeInstanceInformation": "ssm:DescribeInstanceInformation",
    "GetParameter": "ssm:GetParameter",
    "Publish": "sns:Publish",
    "GetItem": "dynamodb:GetItem",
    "BatchGetItem": "dynamodb:BatchGetItem",
    "Query": "dynamodb:Query",
    "PutItem": "dynamodb:PutItem",
    "GetObject": "s3:GetObject",
    "HeadObject": "s3:GetObject",
    "ListObjectsV2": "s3:ListBucket",
}
NEVER_MADE = {"dynamodb:BatchGetItem", "s3:ListBucket"}
RECOVERY = {"ec2:StopInstances", "ssm:DescribeInstanceInformation"}


def allowed() -> set[str]:
    text = POLICY.read_text("utf-8")
    start = text.index('data "aws_iam_policy_document" "lifecycle_worker"')
    block = text[start:].split("\n}\n")[0]
    found: set[str] = set()
    for body in re.findall(r"actions\s*=\s*\[(.*?)\]", block, re.S):
        found |= set(re.findall(r'"([^"]+)"', body))
    return found


def actions_of(name: str, params: dict[str, Any]) -> set[str]:
    if name == "TransactWriteItems":
        found = set()
        for item in params["TransactItems"]:
            (kind,) = item
            found.add(TRANSACTED[kind])
            assert item[kind]["Item"]["pk"] == {"S": "LIFECYCLE"}
        return found
    if name in ("GetObject", "HeadObject"):
        assert INPUT_KEY.match(params["Key"]), params["Key"]
    if name == "PutItem":
        assert params["Item"]["pk"] == {"S": "LIFECYCLE"}
    return {SERVICE[name]}


def test_the_policy_is_read_from_the_infrastructure() -> None:
    assert {"ec2:StartInstances", "dynamodb:PutItem", "s3:GetObject"} <= allowed()
    assert "dynamodb:Scan" not in allowed()


def test_every_operation_of_a_full_tick_is_allowed(rig: Rig) -> None:
    run_id = rig.submit()
    version = rig.store.records.run(run_id).version
    at = rig.now - timedelta(minutes=30)
    rig.store.lifecycle.sleep(
        Sleep(
            slept_at=at,
            wake_at=rig.now + timedelta(hours=1),
            cutover_at=T0,
            parked=(Parked(run_id=run_id, version=version, why=Why.HOLD),),
            release="v1.0.0",
            limit_usd="40.00",
            status=0,
            host_update=HostUpdate.OK,
        ),
        at,
    )
    rig.store.control.set_store(True, MONTH_ACTOR, rig.now - timedelta(hours=1))
    rig.store.lifecycle.alerted(Alert(kind=AlertKind.START_FAILED, at=at, key="start_failed:x"))

    rig.parameters(limit="60.00")
    rig.instance("stopped", rig.now - timedelta(days=1))
    rig.start_accepted()
    rig.tick()
    rig.parameters()
    rig.instance("terminated", rig.now - timedelta(days=1))
    rig.message()
    rig.tick(rig.now + timedelta(minutes=5))
    rig.parameters()
    rig.instance("running", rig.now - timedelta(minutes=1))
    rig.tick(rig.now + timedelta(minutes=10))

    seen = {name for name, _ in rig.history}
    assert {
        "DescribeInstances",
        "StartInstances",
        "GetParameter",
        "Publish",
        "GetItem",
        "Query",
        "GetObject",
        "TransactWriteItems",
    } <= seen
    used: set[str] = set()
    for name, params in rig.history:
        assert name in SERVICE or name == "TransactWriteItems", f"{name} is not mapped to an action"
        used |= actions_of(name, params)
    assert used <= allowed(), sorted(used - allowed())
    assert allowed() - used <= NEVER_MADE | RECOVERY, sorted(allowed() - used - NEVER_MADE)
    assert INSTANCE in str([p for n, p in rig.history if n == "StartInstances"])


def test_every_operation_of_a_recovery_is_allowed_and_stops_only_the_instance(rig: Rig) -> None:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    running(rig, hung + 41 * MIN, launched, state="stopping", stop=True)
    running(rig, hung + 57 * MIN, launched, state="stopping", message=True)
    used: set[str] = set()
    for name, params in rig.history:
        assert name in SERVICE or name == "TransactWriteItems", f"{name} is not mapped to an action"
        used |= actions_of(name, params)
    assert used >= RECOVERY
    assert used <= allowed(), sorted(used - allowed())
    stopped = [p for n, p in rig.history if n == "StopInstances"]
    assert [p["InstanceIds"] for p in stopped] == [[INSTANCE], [INSTANCE]]
