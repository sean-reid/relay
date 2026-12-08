"""A removal that is killed, carried on, and run beside another, until it is finished: the real commands,
real OpenTofu, the stand-in."""

import pytest
from an_install import READ_ARGS, STATE_BUCKET, Installed, install
from botocore.exceptions import ClientError
from down_world import (
    CONFIRM,
    down,
    kill_at,
    names,
    second,
    seed,
    started,
    versions,
)

from stand_in_world import Moto, run_without_terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    installed = install(stand_in_server, tmp_path_factory.mktemp("two-runs"))
    seed(installed)
    stand_in_server.beats = False
    return installed


def test_killed_in_three_groups_a_down_is_carried_on_and_two_downs_leave_one_to_finish(
    shared: Installed,
) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    buckets = names(shared)

    for action, after in (
        ("events:DisableRule", "Turning off the schedule"),
        ("ec2:StopInstances", "Stopping the worker"),
        ("dynamodb:UpdateTable", "Stopping the worker"),
    ):
        kill_at(shared, action, READ_ARGS, after=after)
        assert shared.marker() is not None

    # A down that has claimed deleting beats a cancel that comes later.
    began = down(shared, stop="emptied")
    assert began.code == 3, began.output
    assert shared.marker().deleting_since  # type: ignore[union-attr]
    refused = down(shared, "--cancel")
    assert refused.code == 1, refused.output
    assert "so the removal can no longer be cancelled" in refused.output
    assert "Run `uv run relay-cloud down` to finish it. I changed nothing." in refused.output
    assert not any(versions(moto, b) for b in buckets.values())

    # Two downs after deleting began: the run whose write lands first at each group goes on.
    moto.hold("s3:PutMarker", key)
    loser = started(shared, READ_ARGS)
    try:
        loser.wait_for("Marking the removal as started.")
        moto.wait_held("s3:PutMarker")
        winner = second(shared, other, stop="plan")
    finally:
        moto.release("s3:PutMarker")
    done = loser.finish()
    assert winner.code == 3, winner.output
    assert done.code == 1, done.output
    assert (
        "Another run of down wrote the removal marker first, so I stopped, and that run goes on."
        in (done.output)
    )
    assert "Run `uv run relay-cloud down` again to finish whatever it leaves." in done.output

    finished = down(shared)
    assert finished.code == 0, finished.output[-3000:]
    assert finished.output.count("Removed. I checked") == 1
    with pytest.raises(ClientError):
        moto.client("s3").head_bucket(Bucket=STATE_BUCKET)
    again = run_without_terminal(shared.sandbox, [*READ_ARGS, *CONFIRM], command="down")
    assert again.code == 1
    assert "Removed. I checked" not in again.output
