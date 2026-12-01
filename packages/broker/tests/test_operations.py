import json
from typing import Any

from relay_broker.decide import PER_RUN_SECONDS
from relay_domain.states import RunState
from tf_text import POLICY, block, grants

World = Any


def watch(client: Any, seen: list[tuple[str, str, bytes]]) -> None:
    """Record each operation the client sends, as its IAM action and the request body."""

    def record(model: Any, params: dict[str, Any], **_: Any) -> None:
        body = params.get("body")
        seen.append(
            (
                f"{model.service_model.endpoint_prefix}:{model.name}",
                model.name,
                body if isinstance(body, bytes) else b"",
            )
        )

    client.meta.events.register_first("before-call.*.*", record)


def test_every_operation_a_request_makes_is_in_the_brokers_role(world: World) -> None:
    seen: list[tuple[str, str, bytes]] = []
    for client in (world.records.client, world.inputs.client, world.stubber.client):
        watch(client, seen)
    run = world.publishing()
    queued = world.queued("queued-too")
    assert queued.state is RunState.QUEUED
    del seen[:]
    assert "token" in world.ask(run.run_id)
    world.ask(run.run_id)
    world.ask(world.no_such_run)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    world.ask(run.run_id)
    world.ask(queued.run_id)
    used = {action for action, _, _ in seen}
    assert used >= {"dynamodb:GetItem", "dynamodb:PutItem", "s3:GetObject", "ssm:GetParameter"}
    policy = grants(block("data", POLICY, "broker"))
    allowed = set().union(*policy.values())
    assert used <= allowed, used - allowed


def test_every_write_the_function_makes_is_under_the_broker_partition(world: World) -> None:
    seen: list[tuple[str, str, bytes]] = []
    watch(world.records.client, seen)
    run = world.publishing()
    del seen[:]
    world.ask(run.run_id)
    world.github.clock.advance(PER_RUN_SECONDS + 1)
    world.ask(run.run_id)
    writes = [
        body for action, name, body in seen if name in {"PutItem", "UpdateItem", "DeleteItem"}
    ]
    assert len(writes) == 4
    for body in writes:
        assert json.loads(body)["Item"]["pk"] == {"S": "BROKER"}
    assert {name for _, name, _ in seen} == {"GetItem", "PutItem"}
