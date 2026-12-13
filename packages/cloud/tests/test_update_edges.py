"""An error around the API, and an install whose API runs the package of a commit from before a
manifest field existed, with the worker stopped. The other cases are in
test_update_edges_checks.py."""

from pathlib import Path

import pytest
from update_support import (
    API,
    ARGS,
    ORDER,
    REFUSED,
    RELEASE,
    WORKER_AT,
    Installed,
    first_api_zip,
    live,
    machine_id,
    machine_untouched,
    put_api_package,
    record,
    release_parameter,
    settled,
    update,
    validates_pull_title,
)

from relay_cloud import lambdas
from stand_in_world import Terminal

pytestmark = pytest.mark.tofu


@pytest.fixture(scope="session")
def first_api(older: Installed, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return first_api_zip(older.root, tmp_path_factory)


@pytest.fixture
def installed(older: Installed) -> Installed:
    older.restore()
    return older


def test_an_error_around_the_api_that_is_not_its_check_says_where_it_and_the_release_stand(
    installed: Installed,
) -> None:
    moto = installed.moto
    terminal = Terminal(installed.sandbox, ARGS, command="update")
    terminal.wait_for("Type yes to go ahead")
    installed.health.on_ask = lambda: moto.deny("lambda:GetAlias")
    terminal.send("yes")
    done = terminal.finish()
    installed.health.on_ask = None
    moto.allow("lambda:GetAlias")
    out = done.output.replace("\r", "")
    assert done.code == 1, out[-3000:]
    assert "I couldn't read which version of relay-api its live alias serves" in out
    assert "I couldn't read which version the API's alias serves now." in out
    assert f"The worker's release was left at {installed.head[:12]}." in out
    assert "I couldn't read the install back to check it" in out
    again = update(installed)
    assert again.code == 0, again.output[-3000:]


def test_a_mixed_install_with_a_stopped_worker_ends_at_one_commit(
    installed: Installed, first_api: Path, tmp_path: Path
) -> None:
    """The API runs a package that refuses a manifest field the worker and the token function
    already know, the lifecycle and notify functions run an older commit's, and the worker
    machine is stopped."""
    moto = installed.moto
    put_api_package(moto, first_api)
    moto.client("ssm").put_parameter(Name=RELEASE, Value=WORKER_AT, Type="String", Overwrite=True)
    moto.client("ec2").stop_instances(InstanceIds=[machine_id(moto)])
    current = installed.root / "dist" / "relay-api.zip"
    assert REFUSED in validates_pull_title(first_api, tmp_path / "before")
    assert validates_pull_title(current, tmp_path / "now") == ""
    assert lambdas.package_sha(first_api) == live(moto)[API]["sha"]
    mark = len(moto.calls())
    done = update(installed)
    print(done.output)
    assert done.code == 0, done.output[-4000:]
    assert f"Worker release      {WORKER_AT[:12]} -> {installed.head[:12]}" in done.output
    settled(installed, dict.fromkeys(ORDER, True))
    assert lambdas.package_sha(current) == live(moto)[API]["sha"]
    assert release_parameter(moto) == installed.head
    state = moto.client("ec2").describe_instances()["Reservations"][0]["Instances"][0]
    assert state["State"]["Name"] == "stopped"
    machine_untouched(installed, mark)
    for name in ORDER:
        assert record(moto, name) == installed.head
