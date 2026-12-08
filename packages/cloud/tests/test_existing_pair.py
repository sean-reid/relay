"""The look for an existing deployment lets exactly the App's two parameters through, and nothing
else."""

import io
import zipfile

import pytest

from aws_sandbox import PROFILE, REGION, Sandbox
from relay_cloud import existing
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.standin import StandIn
from stand_in_world import ACCOUNT, Moto

ID = "/relay/secrets/github-app-id"
KEY = "/relay/secrets/github-app-key"
TARGET = (ACCOUNT, REGION, "relay")


def connection(moto: Moto) -> Connection:
    return Connection(PROFILE, REGION, StandIn(moto.endpoint))


def put(moto: Moto, *names: str) -> None:
    ssm = moto.client("ssm")
    for name in names:
        ssm.put_parameter(Name=name, Value="x", Type="SecureString")


def test_the_pair_alone_is_not_a_deployment(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    put(moto, ID, KEY)
    found = existing.look(connection(moto), "relay")
    assert not found
    existing.refuse_if_not_ours(found, None, None, TARGET)


@pytest.mark.parametrize(
    "names",
    [
        [ID, KEY, "/relay/config/month_limit_usd"],
        [ID, KEY, "/relay/secrets/provider-api-key"],
        [ID],
        [KEY],
    ],
)
def test_the_pair_with_anything_else_or_half_of_it_still_refuses(
    world: tuple[Moto, Sandbox], names: list[str]
) -> None:
    moto, _ = world
    put(moto, *names)
    found = existing.look(connection(moto), "relay")
    assert found
    with pytest.raises(CloudError, match="already has a relay deployment"):
        existing.refuse_if_not_ours(found, None, None, TARGET)


def test_the_pair_with_a_function_still_refuses(world: tuple[Moto, Sandbox]) -> None:
    moto, _ = world
    put(moto, ID, KEY)
    role = moto.client("iam").create_role(
        RoleName="elsewhere",
        AssumeRolePolicyDocument='{"Version":"2012-10-17","Statement":[]}',
    )["Role"]["Arn"]
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("main.py", "def handler(event, context): return {}\n")
    moto.client("lambda").create_function(
        FunctionName="relay-api",
        Runtime="python3.12",
        Role=role,
        Handler="main.handler",
        Code={"ZipFile": code.getvalue()},
    )
    found = existing.look(connection(moto), "relay")
    assert found
    assert "relay-api" in found.describe()
    with pytest.raises(CloudError, match="already has a relay deployment"):
        existing.refuse_if_not_ours(found, None, None, TARGET)
