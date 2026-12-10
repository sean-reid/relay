"""`update` resizing the worker when something goes wrong around the apply: the machine the
apply starts is stopped again, one that woke before the apply is left alone, and the stored size
only follows what the state holds."""

import contextlib
import threading
from collections.abc import Iterator

import pytest
from domain_world import clean
from stand_in_state import Standard
from update_support import STATE_BUCKET, Installed, current_of, machine_id, settings_file, update

from stand_in_world import Moto, Result

pytestmark = pytest.mark.tofu

SIZE = ["--worker-instance-type", "r7g.large", "--worker-volume-gb", "100"]


@pytest.fixture
def installed(restored: Standard) -> Installed:
    return current_of(restored)


def instance(i: Installed) -> dict[str, str]:
    found = i.moto.client("ec2").describe_instances(InstanceIds=[machine_id(i.moto)])
    one = found["Reservations"][0]["Instances"][0]
    return {"type": one["InstanceType"], "state": one["State"]["Name"]}


@contextlib.contextmanager
def denied_once_the_machine_starts(moto: Moto, action: str) -> Iterator[None]:
    """The stand-in refuses `action` from the first start of the machine on, which is after the
    apply has begun and before the machine is stopped again."""
    ended = threading.Event()

    def watch() -> None:
        while not ended.is_set():
            if any(c["action"] == "ec2:StartInstances" for c in moto.calls()):
                moto.deny(action)
                return
            ended.wait(0.2)

    moto.forget_calls()
    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        yield
    finally:
        ended.set()
        watcher.join()


def test_an_apply_that_fails_after_the_type_changed_leaves_the_machine_stopped_and_the_size_unstored(
    installed: Installed,
) -> None:
    with denied_once_the_machine_starts(installed.moto, "ec2:DescribeInstanceAttribute"):
        done = update(installed, *SIZE)
    out = clean(done.output)
    assert done.code == 1, out[-3000:]
    assert "The apply started the worker machine, so I stop it again." in out
    assert "The worker machine is stopped again." in out
    assert instance(installed) == {"type": "r7g.large", "state": "stopped"}
    saved = settings_file(installed.moto)
    assert (saved["worker_instance_type"], saved["worker_data_volume_gb"]) == ("t4g.large", 64)


def test_a_worker_that_woke_before_the_apply_is_refused_and_nothing_is_applied(
    installed: Installed,
) -> None:
    moto = installed.moto
    moto.client("s3").delete_object(Bucket=STATE_BUCKET, Key="settings/commits.json")
    moto.forget_calls()
    moto.hold("s3:PutCommitsFile")
    result: list[Result] = []
    runner = threading.Thread(target=lambda: result.append(update(installed, *SIZE)))
    runner.start()
    moto.wait_held("s3:PutCommitsFile")
    moto.client("ec2").start_instances(InstanceIds=[machine_id(moto)])
    moto.release("s3:PutCommitsFile")
    runner.join(timeout=600)
    out = clean(result[0].output)
    assert result[0].code == 1, out[-3000:]
    assert "is running" in out or "is pending" in out
    assert "I changed nothing" in out
    assert "ec2:ModifyInstanceAttribute" not in {c["action"] for c in moto.calls()}
    assert "ec2:StopInstances" not in {c["action"] for c in moto.calls()}
    assert instance(installed)["type"] == "t4g.large"
    assert instance(installed)["state"] in ("running", "pending")
    assert settings_file(moto)["worker_instance_type"] == "t4g.large"


def test_a_stop_that_fails_is_said_and_the_size_is_stored_since_the_apply_worked(
    installed: Installed,
) -> None:
    with denied_once_the_machine_starts(installed.moto, "ec2:StopInstances"):
        done = update(installed, *SIZE)
    out = clean(done.output)
    assert done.code == 1, out[-3000:]
    assert "The apply worked. I could not stop the worker machine" in out
    assert "powers itself off after about 10 minutes" in out
    assert instance(installed)["type"] == "r7g.large"
    saved = settings_file(installed.moto)
    assert (saved["worker_instance_type"], saved["worker_data_volume_gb"]) == ("r7g.large", 100)
