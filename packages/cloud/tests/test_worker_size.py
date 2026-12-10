"""The worker's size the owner asks for: the flags' parsing and checks, the type read from the
stand-in, and what the screens say of the machine and its price."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from github_stand_in import shared_github
from typer.testing import CliRunner

from aws_sandbox import REGION, Sandbox
from relay_cloud import limits, main, worker_size, worker_step
from relay_cloud.aws import Connection
from relay_cloud.checkout import find
from relay_cloud.errors import CloudError
from relay_cloud.settings import Settings
from relay_cloud.standin import StandIn
from relay_cloud.worker_size import Given, settle
from stand_in_world import Moto

GITHUB = shared_github().endpoint
HELD = {"instance_type": "t4g.large", "volume_gb": 64}
SHA = "0123456789abcdef0123456789abcdef01234567"
NOW = datetime(2026, 12, 7, 18, 52, tzinfo=UTC)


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


def stored(kind: str = "", gb: int = 0) -> Settings:
    return Settings(
        "123456789012",
        REGION,
        "relay",
        "o@example.com",
        "5",
        worker_instance_type=kind,
        worker_data_volume_gb=gb,
    )


@pytest.mark.parametrize(
    "kind", ["t4g.large", "m7g.large", "r7g.large", "c8g.2xlarge", "r7gd.xlarge", "x2gd.metal"]
)
def test_a_graviton_type_is_accepted(kind: str) -> None:
    assert worker_size.instance_type(kind) == kind


@pytest.mark.parametrize(
    "kind",
    ["m7i.large", "t3.large", "a1.medium", "c7gn.large", "r7g", "R7G.large", "", "r7g.l arge"],
)
def test_any_other_type_is_refused_with_the_families_to_use(kind: str) -> None:
    with pytest.raises(CloudError) as raised:
        worker_size.instance_type(kind)
    text = str(raised.value)
    assert f"--worker-instance-type {kind!r} is not an arm64 Graviton type" in text
    assert "ends in g or gd, such as t4g.large, m7g.large or r7g.large" in text
    assert text.endswith("I changed nothing.")


def test_a_volume_is_a_whole_number_of_gb_in_the_range_the_module_takes() -> None:
    assert [worker_size.volume_gb(t) for t in ("64", " 100 ", "500")] == [64, 100, 500]
    for text in ("100.5", "1e2", "-100", "", "big"):
        with pytest.raises(CloudError, match="is not a whole number of GB"):
            worker_size.volume_gb(text)
    for text in ("63", "501", "0"):
        with pytest.raises(CloudError, match="outside what the worker's module accepts, 64 to 500"):
            worker_size.volume_gb(text)


def test_the_size_is_the_flag_then_the_machine_then_what_is_stored_then_the_defaults() -> None:
    assert settle(Given(), None, {}) == ("t4g.large", 64)
    assert settle(Given(), None, HELD) == ("t4g.large", 64)
    assert settle(Given(), stored("m7g.large", 100), {}) == ("m7g.large", 100)
    assert settle(Given(), stored("m7g.large", 100), HELD) == ("t4g.large", 100)
    assert settle(Given(), stored(), {"instance_type": "t4g.xlarge", "volume_gb": 200}) == (
        "t4g.xlarge",
        200,
    )
    assert settle(Given("r7g.large", "150"), stored("m7g.large", 100), HELD) == ("r7g.large", 150)
    assert settle(Given(volume_gb="100"), stored("m7g.large"), HELD) == ("t4g.large", 100)


def test_a_volume_never_goes_below_the_stored_or_the_current_size() -> None:
    for held, kept, flag in ((100, 0, "64"), (200, 0, "100"), (64, 150, "100"), (200, 150, "150")):
        with pytest.raises(CloudError) as raised:
            settle(Given(volume_gb=flag), stored("t4g.large", kept), {**HELD, "volume_gb": held})
        floor = max(held, kept)
        text = str(raised.value)
        assert f"--worker-volume-gb {flag} is lower than the data volume's {floor} GB" in text
        assert f"Pass {floor} or more" in text
    assert settle(Given(volume_gb="200"), stored(gb=150), {**HELD, "volume_gb": 200})[1] == 200


def test_a_stored_size_below_the_machine_s_is_not_a_request_to_shrink_it() -> None:
    assert settle(Given(), stored("t4g.large", 64), {**HELD, "volume_gb": 100}) == (
        "t4g.large",
        100,
    )


def test_a_machine_type_the_account_has_and_a_zone_that_offers_it_are_read_from_ec2(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    moto.set_quota(default=8)
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint, github=GITHUB))
    placed = limits.check(connection, "r7g.large")
    assert (placed.vcpus, placed.zone.startswith(REGION)) == (2, True)
    with pytest.raises(CloudError, match=r"m7i\.large does not run arm64, which the worker needs"):
        limits.check(connection, "m7i.large")
    with pytest.raises(CloudError, match=r"zz9g\.large is not an instance type in us-west-2"):
        limits.check(connection, "zz9g.large")


def test_a_new_worker_is_placed_with_the_type_the_flag_asks_for(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    moto.set_quota(default=8)
    connection = Connection("stand-in", REGION, StandIn(moto.endpoint, github=GITHUB))
    chosen = worker_step.choose(
        connection, find(), {}, None, None, connection.stand_in, Given("r7g.large", "100")
    )
    assert not chosen.kept
    assert (chosen.worker.instance_type, chosen.worker.data_volume_gb) == ("r7g.large", 100)
    assert chosen.vcpus == 2


def test_a_worker_that_is_there_is_not_resized_by_up_and_the_refusal_names_update() -> None:
    state = state_of(
        aws_instance__worker={"availability_zone": "us-west-2b", "instance_type": "t4g.large"},
        aws_ebs_volume__worker_data={"availability_zone": "us-west-2b", "size": 64},
    )
    connection = Connection("stand-in", REGION, StandIn("http://127.0.0.1:1", github=GITHUB))

    def choose(given: Given) -> worker_step.Chosen:
        return worker_step.choose(connection, find(), {}, None, state, connection.stand_in, given)

    with pytest.raises(CloudError) as raised:
        choose(Given("r7g.large", "100"))
    text = str(raised.value)
    assert "already a t4g.large with a 64 GB data volume" in text
    assert (
        "`uv run relay-cloud update --worker-instance-type r7g.large --worker-volume-gb 100`"
        in text
    )
    assert choose(Given("t4g.large", "64")).worker.instance_type == "t4g.large"
    with pytest.raises(CloudError, match=r"update --worker-volume-gb 100`"):
        choose(Given(volume_gb="100"))


def test_both_flags_reach_the_options_of_up(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def run(options: Any) -> int:
        seen.append(options)
        return 0

    monkeypatch.setattr(main, "run_command", run)
    flags = ["--worker-instance-type", "r7g.large", "--worker-volume-gb", "100"]
    assert CliRunner().invoke(main.app, ["up", *flags]).exit_code == 0
    assert [(o.worker_instance_type, o.worker_volume_gb) for o in seen] == [("r7g.large", "100")]
    seen.clear()
    assert CliRunner().invoke(main.app, ["up"]).exit_code == 0
    assert [(o.worker_instance_type, o.worker_volume_gb) for o in seen] == [(None, None)]
