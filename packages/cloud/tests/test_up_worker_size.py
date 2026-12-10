"""`up` with the worker's type and data volume size: the flags on a first install, what is
planned and stored, and a later run that keeps them."""

import pytest
from domain_world import ARGS, clean, stored, variables

from aws_sandbox import Sandbox
from stand_in_world import Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu

SIZE = ["--worker-instance-type", "r7g.large", "--worker-volume-gb", "100"]


def machine(moto: Moto) -> dict[str, object]:
    ec2 = moto.client("ec2")
    found = ec2.describe_instances()["Reservations"][0]["Instances"][0]
    volume = ec2.describe_volumes()["Volumes"][0]
    return {
        "type": found["InstanceType"],
        "gb": volume["Size"],
        "volume": volume["VolumeId"],
        "attached": [a["InstanceId"] for a in volume["Attachments"]],
        "instance": found["InstanceId"],
    }


def test_a_flag_that_cannot_be_right_is_refused_in_one_line_before_anything_is_built(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    for flags, said in (
        (["--worker-instance-type", "m7i.large"], "'m7i.large' is not an arm64 Graviton type"),
        (["--worker-instance-type", "t4large"], "'t4large' is not an arm64 Graviton type"),
        (["--worker-volume-gb", "100.5"], "'100.5' is not a whole number of GB"),
        (["--worker-volume-gb", "30"], "30 is outside what the worker's module accepts"),
    ):
        done = run_without_terminal(sandbox, [*ARGS, *flags])
        assert done.code == 1, done.output
        assert said in done.output
        assert "I changed nothing." in done.output
        assert "Traceback" not in done.output
    assert moto.client("s3").list_buckets()["Buckets"] == []


def test_both_flags_on_a_first_install_are_planned_stored_and_kept_by_a_later_run(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, sandbox = world
    done = run_with_yes(sandbox, [*ARGS, *SIZE])
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes to go ahead")[0]
    assert "a r7g.large (2 vCPU, 16 GB) in us-west-2" in screen
    assert ", with a 100 GB data volume" in screen
    assert "$0.1121 an hour ($0.1071 for the r7g.large" in screen
    assert "$8.64 a month for the disks (100 GB data and 8 GB root" in screen
    assert "CPU credits" not in screen

    planned = variables(sandbox)
    assert (planned["worker_instance_type"], planned["worker_data_volume_gb"]) == ("r7g.large", 100)
    saved = stored(moto)
    assert (saved["worker_instance_type"], saved["worker_data_volume_gb"]) == ("r7g.large", 100)
    made = machine(moto)
    assert (made["type"], made["gb"]) == ("r7g.large", 100)
    assert made["attached"] == [made["instance"]]

    again = run_with_yes(sandbox, ARGS)
    assert again.code == 0, clean(again.output)[-3000:]
    assert "Nothing to change: relay is already set up at" in again.output
    assert machine(moto) == made
    assert stored(moto) == saved
    assert variables(sandbox)["worker_instance_type"] == "r7g.large"

    mark = len(moto.writes())
    refused = run_with_yes(sandbox, [*ARGS, "--worker-instance-type", "m7g.large"])
    assert refused.code == 1, clean(refused.output)[-3000:]
    assert "already a r7g.large with a 100 GB data volume" in refused.output
    assert "`uv run relay-cloud update --worker-instance-type m7g.large`" in refused.output
    assert moto.writes()[mark:] == []
    assert machine(moto) == made
