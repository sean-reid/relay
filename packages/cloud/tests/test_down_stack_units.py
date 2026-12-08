"""The parts of `down` for an install in a stack that need no OpenTofu: the authenticator app kept
across a refusal and a cut, a cancel that stops half way, a rerun with outputs that are empty or
old, a look that is denied, and a number that is declined."""

import json
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from stack_world import (
    marker,
    marker_text,
    outputs_file,
    run_down,
    stack_bucket,
    table,
)

from aws_sandbox import Sandbox
from relay_cloud import down_stack, protections, removal, status
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto

REGION = "us-west-2"
SOFTWARE = {"MfaConfiguration": "OPTIONAL", "SoftwareTokenMfaConfiguration": {"Enabled": True}}


class Cut(BaseException):
    """A run that ends where it is, as a kill does."""


class Breaks:
    """A client whose `name` fails on its `nth` call with `error`, and passes everything else."""

    def __init__(self, real: Any, name: str, error: BaseException, nth: int = 1) -> None:
        self.real, self.name, self.error, self.nth, self.calls = real, name, error, nth, 0

    def __getattr__(self, name: str) -> Any:
        if name != self.name:
            return getattr(self.real, name)

        def call(**kwargs: Any) -> Any:
            self.calls += 1
            if self.calls == self.nth:
                raise self.error
            return getattr(self.real, name)(**kwargs)

        return call


def denied(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, operation)


def a_pool(moto: Moto) -> tuple[Any, str]:
    idp = moto.client("cognito-idp")
    made = idp.create_user_pool(
        PoolName="relay-owner", DeletionProtection="ACTIVE", MfaConfiguration="OPTIONAL"
    )["UserPool"]["Id"]
    idp.set_user_pool_mfa_config(UserPoolId=made, **SOFTWARE)
    return idp, made


def protection(idp: Any, pool: str) -> str:
    return str(idp.describe_user_pool(UserPoolId=pool)["UserPool"]["DeletionProtection"])


def kept(into: dict[str, dict[str, Any]]) -> protections.Remembered:
    return protections.Remembered(into, lambda pool, settings: into.__setitem__(pool, settings))


def test_a_refused_read_of_the_authenticator_names_its_call_and_changes_nothing(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    idp, pool = a_pool(moto)
    broken = Breaks(idp, "get_user_pool_mfa_config", denied("GetUserPoolMfaConfig"))
    with pytest.raises(CloudError, match="cognito-idp:GetUserPoolMfaConfig"):
        protections._pool_off(broken, pool, lambda: None, kept({}))
    assert protection(idp, pool) == "ACTIVE"
    assert protections._authenticator(idp, pool) == SOFTWARE


@pytest.mark.parametrize("how", ["refused", "cut"])
def test_an_authenticator_the_update_reset_is_set_again_by_a_rerun_and_by_a_cancel(
    world: tuple[Moto, Sandbox], how: str
) -> None:
    moto, _ = world
    idp, pool = a_pool(moto)
    memory: dict[str, dict[str, Any]] = {}
    if how == "refused":
        broken = Breaks(idp, "set_user_pool_mfa_config", denied("SetUserPoolMfaConfig"))
        with pytest.raises(CloudError, match="cognito-idp:SetUserPoolMfaConfig"):
            protections._pool_off(broken, pool, lambda: None, kept(memory))
    else:
        broken = Breaks(idp, "get_user_pool_mfa_config", Cut(), nth=2)
        with pytest.raises(Cut):
            protections._pool_off(broken, pool, lambda: None, kept(memory))
    assert memory[pool] == SOFTWARE
    assert protection(idp, pool) == "INACTIVE"
    assert protections._authenticator(idp, pool) != SOFTWARE

    assert protections._pool_off(idp, pool, lambda: None, kept(dict(memory))) is False
    assert protections._authenticator(idp, pool) == SOFTWARE

    idp.update_user_pool(UserPoolId=pool, PoolName="relay-owner")
    assert protections._authenticator(idp, pool) != SOFTWARE
    assert protections.restore(idp, pool, memory[pool]) is True
    assert protections._authenticator(idp, pool) == SOFTWARE
    assert protections.restore(idp, pool, memory[pool]) is False


def test_a_marker_without_the_authenticator_field_is_read_and_one_with_it_keeps_it(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    s3, name = stack_bucket(moto)
    old: dict[str, Any] = {
        "started_at": "2026-12-01T00:00:00+00:00",
        "account": ACCOUNT,
        "region": REGION,
        "name_prefix": "relay",
        "things": [],
        "format": 1,
    }
    s3.put_object(Bucket=name, Key="settings/removing.json", Body=json.dumps(old).encode())
    held = removal.read_held(s3, name, ACCOUNT)
    assert held is not None
    assert held.marker.authenticator == {}
    written = removal.write(
        s3, name, ACCOUNT, held, removal.Marker(**{**old, "authenticator": {"p": SOFTWARE}})
    )
    again = removal.read_held(s3, name, ACCOUNT)
    assert again is not None
    assert again.marker.authenticator == {"p": SOFTWARE}
    assert written.etag == again.etag


def things_with(pool: str) -> list[list[str]]:
    return [["aws_cognito_user_pool", pool], ["aws_dynamodb_table", "relay-main"]]


def test_a_stack_cancel_that_stops_between_its_claim_and_its_delete_is_finished_by_another(
    world: tuple[Moto, Sandbox],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    moto, _ = world
    s3, name = stack_bucket(moto)
    idp, pool = a_pool(moto)
    idp.update_user_pool(UserPoolId=pool, PoolName="relay-owner")
    marker(s3, name, things_with(pool), authenticator={pool: SOFTWARE})
    assert protections._authenticator(idp, pool) != SOFTWARE

    def cut(*_: Any, **__: Any) -> None:
        raise Cut

    with monkeypatch.context() as patched:
        patched.setattr(removal, "remove", cut)
        with pytest.raises(Cut):
            run_down(moto, tmp_path, cancel=True)
    held = removal.read_held(s3, name, ACCOUNT)
    assert held is not None
    assert held.marker.cancelled_at
    assert protections._authenticator(idp, pool) == SOFTWARE

    capsys.readouterr()
    told = status.status(
        status.StatusOptions("stand-in", REGION, "relay"),
        stand_in=StandIn(moto.endpoint),
        environ={},
    )
    assert told == 3
    assert "`uv run relay-cloud down --cancel` once more" in capsys.readouterr().out

    idp.update_user_pool(UserPoolId=pool, PoolName="relay-owner")
    assert run_down(moto, tmp_path, cancel=True) == 0
    assert removal.read_held(s3, name, ACCOUNT) is None
    assert protections._authenticator(idp, pool) == SOFTWARE


@pytest.mark.parametrize("given", ["", '{"table_name": {"value": "relay-other"}}'])
def test_a_rerun_after_the_apply_checks_that_everything_is_gone_before_it_reads_the_outputs(
    world: tuple[Moto, Sandbox], tmp_path: Path, given: str
) -> None:
    moto, _ = world
    s3, name = stack_bucket(moto)
    marker(s3, name, things_with("us-west-2_gone"), deleting=True)
    code = run_down(moto, tmp_path, outputs=outputs_file(tmp_path, given))
    assert code == 0
    with pytest.raises(ClientError):
        s3.head_bucket(Bucket=name)


@pytest.mark.parametrize("given", ["", '{"table_name": {"value": "relay-other"}}'])
def test_outputs_that_do_not_fit_while_something_is_left_say_to_run_without_them(
    world: tuple[Moto, Sandbox], tmp_path: Path, given: str
) -> None:
    moto, _ = world
    s3, name = stack_bucket(moto)
    table(moto)
    marker(s3, name, things_with("us-west-2_gone"), deleting=True)
    before = marker_text(s3, name)
    with pytest.raises(CloudError, match="without --outputs"):
        run_down(moto, tmp_path, outputs=outputs_file(tmp_path, given))
    assert marker_text(s3, name) == before


def test_a_look_that_is_denied_names_the_permission_and_is_not_taken_for_an_empty_account(
    world: tuple[Moto, Sandbox],
) -> None:
    moto, _ = world
    link = Connection("stand-in", REGION, StandIn(moto.endpoint))
    assert down_stack.nothing_in_aws(link, "relay")
    for action in ("ec2:DescribeInstances", "ec2:DescribeVolumes", "ec2:DescribeVpcs"):
        moto.deny(action)
        try:
            with pytest.raises(CloudError, match=action):
                down_stack.nothing_in_aws(link, "relay")
        finally:
            moto.allow(action)


def test_a_number_that_is_declined_leaves_the_marker_as_it_was(
    world: tuple[Moto, Sandbox], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moto, _ = world
    s3, name = stack_bucket(moto)
    marker(s3, name, [["aws_dynamodb_table", "relay-main"]])
    before = marker_text(s3, name)
    etag = removal.read_held(s3, name, ACCOUNT)
    monkeypatch.setattr(
        down_stack,
        "things_of",
        lambda *_: ([["aws_dynamodb_table", "relay-main"], ["aws_s3_bucket", "relay-new"]], ""),
    )
    code = run_down(
        moto,
        tmp_path,
        confirm_account="999999999999",
        outputs=outputs_file(tmp_path, "{}"),
    )
    assert code == 1
    assert marker_text(s3, name) == before
    assert removal.read_held(s3, name, ACCOUNT) == etag
