"""What `up` reads of a worker the state already holds, wholly or in part."""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from github_stand_in import shared_github

from aws_sandbox import REGION, Sandbox
from relay_cloud import provider_key, worker_screen, worker_step
from relay_cloud.aws import Connection
from relay_cloud.checkout import find
from relay_cloud.errors import CloudError
from relay_cloud.plans import summarize
from relay_cloud.prices import Worker
from relay_cloud.screen import Facts, render
from relay_cloud.standin import StandIn
from stand_in_world import Moto

GITHUB = shared_github().endpoint
KEY = "sk-test-0123456789abcdefghijklmnopqrstuvwxyz"


def state_of(**resources: dict[str, Any]) -> str:
    return json.dumps(
        {
            "resources": [
                {
                    "mode": "managed",
                    "type": kind.split("__")[0],
                    "name": kind.split("__")[1],
                    "instances": [{"index_key": 0, "attributes": attributes}],
                }
                for kind, attributes in resources.items()
            ]
        }
    )


def choose(moto: Moto, state: str) -> worker_step.Chosen:
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint, github=GITHUB))
    return worker_step.choose(connection, find(), {}, None, state, connection.stand_in)


def test_a_half_made_worker_keeps_the_zone_its_subnet_and_volume_are_in(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    moto.set_quota(default=5)
    state = state_of(
        aws_subnet__worker={"availability_zone": "us-west-2c"},
        aws_ebs_volume__worker_data={"availability_zone": "us-west-2c", "size": 100},
    )
    chosen = choose(moto, state)
    assert not chosen.kept
    assert (chosen.worker.zone, chosen.worker.data_volume_gb) == ("us-west-2c", 100)


def test_a_half_made_worker_in_a_zone_that_does_not_offer_the_type_is_said_plainly(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    state = state_of(aws_ebs_volume__worker_data={"availability_zone": "us-west-2z", "size": 64})
    with pytest.raises(CloudError, match=r"already in us-west-2z.*cannot move.*capacity"):
        choose(moto, state)


def facts(worker: Worker, kept: bool) -> Facts:
    return Facts(
        account="123456789012",
        region="us-west-2",
        profile=None,
        caller="arn:aws:iam::123456789012:user/me",
        prefix="relay",
        email="owner@example.com",
        month_limit="5",
        state_bucket="relay-tfstate-x",
        bucket_plan=None,
        plan=summarize({"resource_changes": []}),
        dashboard_files=0,
        user_missing=False,
        worker=worker_screen.WorkerFacts(worker, kept, "f" * 40, worker_screen.KEY_KEEP),
    )


def test_a_worker_that_is_there_keeps_its_type_and_the_size_its_volume_grew_to() -> None:
    state = state_of(
        aws_instance__worker={"availability_zone": "us-west-2b", "instance_type": "t4g.xlarge"},
        aws_ebs_volume__worker_data={"availability_zone": "us-west-2b", "size": 200},
    )
    connection = Connection("stand-in", REGION, StandIn("http://127.0.0.1:1", github=GITHUB))
    chosen = worker_step.choose(connection, find(), {}, None, state, connection.stand_in)
    assert chosen.kept
    assert (chosen.worker.instance_type, chosen.worker.data_volume_gb) == ("t4g.xlarge", 200)
    text = render(facts(chosen.worker, True))
    assert "a t4g.xlarge (4 vCPU, 16 GB) in us-west-2b, with a 200 GB data volume" in text
    assert "$0.1394 an hour ($0.1344 for the t4g.xlarge" in text
    assert "$16.64 a month for the disks (200 GB data and 8 GB root" in text


def test_a_name_filter_that_returns_empty_pages_with_a_next_token_is_followed() -> None:
    pages: list[dict[str, Any]] = [
        {"Parameters": [], "NextToken": "a"},
        {"Parameters": [], "NextToken": "b"},
        {"Parameters": [{"Name": "x"}]},
    ]
    seen: list[dict[str, Any]] = []

    class Ssm:
        def describe_parameters(self, **options: Any) -> dict[str, Any]:
            seen.append(dict(options))
            return pages[len(seen) - 1]

    assert provider_key.exists(Ssm())
    assert [o.get("NextToken") for o in seen] == [None, "a", "b"]

    class Empty:
        def describe_parameters(self, **_: Any) -> dict[str, Any]:
            return {"Parameters": []}

    assert not provider_key.exists(Empty())


def test_a_key_that_appeared_in_the_meantime_is_kept_and_the_owner_is_told(
    world: tuple[Moto, Sandbox], capsys: pytest.CaptureFixture[str]
) -> None:
    moto, _ = world
    ssm = moto.client("ssm")
    ssm.put_parameter(Name=provider_key.PARAMETER, Value="old" * 10, Type="SecureString")
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint))
    run: Any = SimpleNamespace(connection=connection)
    worker_step.store_key(run, provider_key.Secret(KEY), replace=False)
    assert "did not store yours" in capsys.readouterr().out
    found = ssm.get_parameter(Name=provider_key.PARAMETER, WithDecryption=True)["Parameter"]
    assert found["Value"] == "old" * 10
