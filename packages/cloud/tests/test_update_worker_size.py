"""`update` with the worker's type and data volume size: a bigger machine and volume in place with
the volume and the release kept, and the refusals before anything changes."""

import pytest
from domain_world import clean, stored, variables
from stand_in_state import Standard
from update_support import (
    Installed,
    current_of,
    machine_id,
    refused,
    release_parameter,
    settings_file,
    update,
)

pytestmark = pytest.mark.tofu

SIZE = ["--worker-instance-type", "r7g.large", "--worker-volume-gb", "100"]
MAKES_AGAIN = ("RunInstances", "TerminateInstances", "CreateVolume", "DeleteVolume")


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def disks(i: Installed) -> dict[str, object]:
    ec2 = i.moto.client("ec2")
    volume = ec2.describe_volumes()["Volumes"][0]
    found = ec2.describe_instances(InstanceIds=[machine_id(i.moto)])["Reservations"][0][
        "Instances"
    ][0]
    return {
        "instance": found["InstanceId"],
        "type": found["InstanceType"],
        "state": found["State"]["Name"],
        "volume": volume["VolumeId"],
        "gb": volume["Size"],
        "attached": sorted(a["InstanceId"] for a in volume["Attachments"]),
    }


def test_a_first_install_stored_the_defaults_it_made(installed: Installed) -> None:
    saved = settings_file(installed.moto)
    assert (saved["worker_instance_type"], saved["worker_data_volume_gb"]) == ("t4g.large", 64)
    assert disks(installed)["type"] == "t4g.large"


def test_a_bigger_type_and_volume_are_changed_in_place_and_the_disk_and_release_are_kept(
    installed: Installed,
) -> None:
    moto = installed.moto
    before = disks(installed)
    release = release_parameter(moto)
    assert (before["type"], before["gb"], before["state"]) == ("t4g.large", 64, "stopped")
    mark = len(moto.calls())

    done = update(installed, *SIZE)
    out = clean(done.output)
    assert done.code == 0, out[-4000:]
    screen = out.split("Type yes")[0]
    assert "3 to update, 0 to create, 0 to delete" in screen
    assert "aws_iam_role_policy.lifecycle_worker[0] (policy)" in screen
    assert "aws_instance.worker[0] (instance_type" in screen
    assert "aws_ebs_volume.worker_data[0] (size" in screen
    assert "to replace" not in screen
    assert "stopped now, and its type changes in place from t4g.large (2 vCPU, 8 GB) to" in screen
    assert "r7g.large (2 vCPU, 16 GB). The apply starts it, so I stop it" in screen
    assert "Awake it costs $0.1121 an hour" in screen
    assert "from $0.0722 an hour" in screen
    assert "grown in place from 64 GB to 100 GB, and what is on it stays" in screen
    assert "bills $2.88 a month more" in screen
    assert "This adds no monthly cost" not in screen

    after = disks(installed)
    assert after == {**before, "type": "r7g.large", "gb": 100}
    assert release_parameter(moto) == release == installed.head
    called = {c["action"] for c in moto.calls()[mark:]}
    assert {"ec2:ModifyInstanceAttribute", "ec2:ModifyVolume"} <= called
    assert not {f"ec2:{a}" for a in MAKES_AGAIN} & called
    assert "ec2:StartInstances" in called
    assert "The apply started the worker machine, so I stop it again." in out

    saved = stored(moto)
    assert (saved["worker_instance_type"], saved["worker_data_volume_gb"]) == ("r7g.large", 100)
    assert variables(installed.sandbox)["worker_instance_type"] == "r7g.large"
    assert variables(installed.sandbox)["worker_data_volume_gb"] == 100

    again = update(installed)
    assert again.code == 0, again.output[-3000:]
    assert f"Nothing to change: every part is already at {installed.head[:12]}." in again.output
    assert disks(installed) == after

    lower = refused(installed, "is lower than the data volume's 100 GB", "--worker-volume-gb", "64")
    assert "Pass 100 or more" in lower.output
    assert disks(installed) == after


def test_a_type_that_is_not_arm64_or_a_volume_that_is_lower_is_refused_before_anything_changes(
    installed: Installed,
) -> None:
    before = disks(installed)
    refused(
        installed,
        "--worker-instance-type 'm7i.large' is not an arm64 Graviton type",
        "--worker-instance-type",
        "m7i.large",
    )
    refused(installed, "is outside what the worker's module accepts", "--worker-volume-gb", "63")
    refused(
        installed,
        "zz9g.large is not an instance type in us-west-2",
        "--worker-instance-type",
        "zz9g.large",
    )
    assert disks(installed) == before
    assert settings_file(installed.moto)["worker_instance_type"] == "t4g.large"
