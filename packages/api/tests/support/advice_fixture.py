"""A real advice client over the wire fake of the classification service, with the key parameter
read through a scripted SSM client."""

from typing import Any

import boto3
from botocore.stub import Stubber

from fake_jev import FakeJev
from relay_api.advice import Advisor, KeySource

KEY = "tsk-live-0123456789-SECRET"
PARAMETER = "/relay/secrets/typesafe-api-key"
ASK_SECONDS = 3.0
SLOW_ASK_SECONDS = 0.6


def ssm(*replies: str | None) -> tuple[Any, Stubber]:
    """A real SSM client whose replies are scripted; None is a refused read."""
    client = boto3.client(
        "ssm", region_name="us-east-1", aws_access_key_id="id", aws_secret_access_key="secret"
    )
    stubber = Stubber(client)
    expected = {"Name": PARAMETER, "WithDecryption": True}
    for value in replies:
        if value is None:
            stubber.add_client_error(
                "get_parameter", "AccessDeniedException", expected_params=expected
            )
        else:
            stubber.add_response("get_parameter", {"Parameter": {"Value": value}}, expected)
    stubber.activate()
    return client, stubber


def advisor(
    jev: FakeJev,
    client: Any = None,
    repositories: tuple[str, ...] = ("owner/repo",),
    seconds: float = ASK_SECONDS,
) -> Advisor:
    key = None if client is None else KeySource(PARAMETER, client)
    return Advisor(frozenset(repositories), key, base_url=jev.url, ask_seconds=seconds)
