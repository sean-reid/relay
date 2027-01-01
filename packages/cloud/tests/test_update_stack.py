"""`relay-cloud update --outputs` for an install the owner's stack looks after, from the code of an
older commit to this checkout's: the functions, the worker release, the dashboard and the commit
file move, and nothing the stack owns does."""

import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from finish_world import Applied, finish_args, make_applied, plan_code
from update_support import (
    API,
    BASE,
    LIFECYCLE,
    NOTIFY,
    ORDER,
    RELEASE,
    STALE_PAGE,
    STATE_BUCKET,
    TOKEN,
    Installed,
    dashboard_bucket,
    index_page,
    live,
    record,
    release_parameter,
    settled,
    update,
    versions,
)

from aws_sandbox import REGION
from relay_cloud import build, lambdas
from relay_cloud.checkout import Checkout, find
from relay_cloud.release import head as head_of
from stand_in_world import ACCOUNT, Moto, run_with_yes, run_without_terminal

pytestmark = pytest.mark.tofu


def older_copy(package: Path) -> bytes:
    """The package with one more file, which is other code with another hash."""
    out = io.BytesIO()
    with zipfile.ZipFile(package) as source, zipfile.ZipFile(out, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item.filename))
        target.writestr("older.txt", "an older commit's code\n")
    return out.getvalue()


def commit_file(moto: Moto, shas: list[str]) -> None:
    entries = [{"sha": sha, "commit": BASE, "at": "2026-01-01T00:00:00Z"} for sha in shas]
    moto.client("s3").put_object(
        Bucket=STATE_BUCKET, Key="settings/commits.json", Body=json.dumps({"entries": entries})
    )


@pytest.fixture(scope="module")
def older(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Installed, Applied]:
    """A stack's install that was finished, then put back to the code of an older commit."""
    applied = make_applied(stand_in_server, tmp_path_factory)
    applied.sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    first = run_with_yes(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert first.code == 0, first.output[-3000:]
    moto, root = applied.moto, find().root
    env = dict(os.environ)
    packages = {
        TOKEN: build.package_broker(Checkout(root), env, reuse=True),
        LIFECYCLE: build.package_api(Checkout(root), env, reuse=True),
    }
    new = {name: lambdas.package_sha(path) for name, path in packages.items()}
    new[NOTIFY] = new[API] = new[LIFECYCLE]
    lam = moto.client("lambda")
    old: dict[str, str] = {}
    older_shas = []
    for name in ORDER:
        package = packages[TOKEN] if name == TOKEN else packages[LIFECYCLE]
        lam.update_function_code(FunctionName=name, ZipFile=older_copy(package))
        version = lam.publish_version(FunctionName=name)["Version"]
        lam.update_alias(FunctionName=name, Name="live", FunctionVersion=version)
        old[name] = version
        older_shas.append(live(moto)[name]["sha"])
    commit_file(moto, older_shas)
    moto.client("ssm").put_parameter(Name=RELEASE, Value=BASE, Type="String", Overwrite=True)
    moto.client("s3").put_object(Bucket=dashboard_bucket(moto), Key="index.html", Body=STALE_PAGE)
    instance = applied.values["worker_instance_id"]
    moto.client("ec2").stop_instances(InstanceIds=[instance])
    installed = Installed(moto, applied.sandbox, None, root, head_of(root, env), BASE, old, new)
    return installed, applied


def has_settings_file(moto: Moto) -> bool:
    try:
        moto.client("s3").head_object(Bucket=STATE_BUCKET, Key="settings/platform.json")
    except ClientError:
        return False
    return True


def test_a_recorded_zero_is_refused_and_nothing_is_written(
    older: tuple[Installed, Applied],
) -> None:
    installed, applied = older
    s3 = installed.moto.client("s3")
    at = {"Bucket": STATE_BUCKET, "Key": "settings/module.json"}
    good = s3.get_object(**at)["Body"].read()
    s3.put_object(**at, Body=json.dumps({**json.loads(good), "month_limit_usd": "0"}).encode())
    mark = len(installed.moto.writes())
    try:
        done = update(installed, "--outputs", str(applied.outputs))
        written = installed.moto.writes()[mark:]
    finally:
        s3.put_object(**at, Body=good)
    said = " ".join(done.output.split())
    assert done.code == 1, said[-3000:]
    assert "The month limit stored in the state bucket is '0'" in said
    assert "uv run relay cloud limit --month-usd USD" in said
    assert "Type yes" not in said
    assert written == []


def test_finish_refuses_a_recorded_zero_and_writes_nothing(
    older: tuple[Installed, Applied],
) -> None:
    installed, applied = older
    s3 = installed.moto.client("s3")
    at = {"Bucket": STATE_BUCKET, "Key": "settings/module.json"}
    good = s3.get_object(**at)["Body"].read()
    s3.put_object(**at, Body=json.dumps({**json.loads(good), "month_limit_usd": "0"}).encode())
    mark = len(installed.moto.writes())
    try:
        done = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
        written = installed.moto.writes()[mark:]
    finally:
        s3.put_object(**at, Body=good)
    said = " ".join(done.output.split())
    assert done.code == 1, said[-3000:]
    assert "uv run relay cloud limit --month-usd USD" in said
    assert written == []


def test_outputs_of_another_prefix_are_refused_and_nothing_is_written(
    older: tuple[Installed, Applied], tmp_path: Path
) -> None:
    installed, applied = older
    other = {
        name: value.replace("relay-", "other-") if isinstance(value, str) else value
        for name, value in applied.values.items()
    }
    file = tmp_path / "other.json"
    file.write_text(json.dumps(other))
    mark = len(installed.moto.writes())
    done = update(installed, "--outputs", str(file))
    assert done.code == 1, done.output[-3000:]
    assert "I changed nothing." in " ".join(done.output.split())
    assert "Type yes" not in done.output
    assert installed.moto.writes()[mark:] == []


def test_a_cut_after_the_token_function_is_finished_by_the_next_run_and_the_stack_never_changes(
    older: tuple[Installed, Applied],
) -> None:
    installed, applied = older
    moto = installed.moto
    before = plan_code(applied.stack, moto, applied.sandbox, applied.data)
    assert before == applied.plan_code
    flags = ("--outputs", str(applied.outputs))

    cut = update(installed, *flags, stop="broker")
    assert cut.code == 3, cut.output[-3000:]
    settled(installed, {TOKEN: True, LIFECYCLE: False, NOTIFY: False, API: False})
    assert release_parameter(moto) == BASE
    assert index_page(moto) == STALE_PAGE
    assert not has_settings_file(moto)

    done = update(installed, *flags)
    assert done.code == 0, done.output[-3000:]
    settled(installed, dict.fromkeys(ORDER, True))
    assert release_parameter(moto) == installed.head
    assert index_page(moto) != STALE_PAGE
    assert all(record(moto, name) == installed.head for name in ORDER)
    assert not has_settings_file(moto)
    assert versions(moto) != installed.old
    assert plan_code(applied.stack, moto, applied.sandbox, applied.data) == before

    again = update(installed, *flags)
    assert again.code == 0, again.output[-3000:]
    assert "Nothing to change" in again.output

    finished = run_without_terminal(applied.sandbox, finish_args(applied.outputs), command="finish")
    assert finished.code == 0, finished.output[-3000:]
    assert "Nothing to change" in finished.output


def test_down_without_outputs_prints_the_command_that_gets_them_and_writes_nothing(
    older: tuple[Installed, Applied],
) -> None:
    installed, _ = older
    mark = len(installed.moto.writes())
    done = run_without_terminal(
        installed.sandbox,
        ["--profile", "stand-in", "--region", REGION, "--confirm-account", ACCOUNT],
        command="down",
    )
    text = " ".join(done.output.split())
    assert done.code == 1, done.output[-2000:]
    assert "looked after by your own stack" in text
    assert "relay cloud down --outputs -" in text
    assert installed.moto.writes()[mark:] == []


def test_advice_flags_are_refused_before_anything_is_written_on_a_stack_install(
    older: tuple[Installed, Applied],
) -> None:
    installed, applied = older
    mark = len(installed.moto.writes())
    flags = ["--advice-repository", "a/one"]
    changed = update(installed, *flags)
    assert changed.code == 1, changed.output[-3000:]
    assert "set in your block as routing_repositories" in " ".join(changed.output.split())
    assert "Type yes" not in changed.output

    first = run_without_terminal(
        applied.sandbox,
        ["--profile", "stand-in", "--region", REGION, "--email", "owner@example.com", *flags],
    )
    assert first.code == 1, first.output[-3000:]
    assert "this install belongs to your own" in " ".join(first.output.split())
    assert "Type yes" not in first.output
    assert installed.moto.writes()[mark:] == []


def test_the_hourly_limit_flag_is_refused_before_anything_is_written_on_a_stack_install(
    older: tuple[Installed, Applied],
) -> None:
    installed, applied = older
    mark = len(installed.moto.writes())
    flags = ["--github-hourly-limit", "25"]
    changed = update(installed, *flags)
    assert changed.code == 1, changed.output[-3000:]
    assert "set in your block as broker_hourly_limit" in " ".join(changed.output.split())
    assert "Type yes" not in changed.output
    assert installed.moto.writes()[mark:] == []

    first = run_without_terminal(
        applied.sandbox,
        ["--profile", "stand-in", "--region", REGION, "--email", "owner@example.com", *flags],
    )
    assert first.code == 1, first.output[-3000:]
    assert "this install belongs to your own" in " ".join(first.output.split())
    assert "Type yes" not in first.output
