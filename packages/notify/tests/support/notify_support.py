"""Fixtures and builders for the notify tests: the two parameters, SSM behind a Stubber, topic events."""

from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from relay_notify.service import Notifier

TOKEN = "azGDORePK8gMaC0QOYAMyEEuzJnyUi"
USER = "uQiRzpo4DXghDmr9QzzfQu27cmVRsG"
TOKEN_PARAMETER = "/relay/secrets/pushover-api-token"
USER_PARAMETER = "/relay/secrets/pushover-user-key"


@pytest.fixture(autouse=True)
def aws(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")


@pytest.fixture
def ssm() -> tuple[Any, Stubber]:
    client = boto3.client("ssm", region_name="eu-west-2")
    return client, Stubber(client)


def read_secrets(stubber: Stubber, times: int = 1) -> None:
    """Queues `times` reads of the token and then the user key, each checked for decryption."""
    for _ in range(times):
        for name, value in ((TOKEN_PARAMETER, TOKEN), (USER_PARAMETER, USER)):
            stubber.add_response(
                "get_parameter",
                {"Parameter": {"Name": name, "Type": "SecureString", "Value": value, "Version": 1}},
                {"Name": name, "WithDecryption": True},
            )


LINK_PREFIX = "https://relay.example.com/"


def notifier(
    ssm: tuple[Any, Stubber], base_url: str, link_prefix: str = LINK_PREFIX, **options: Any
) -> Notifier:
    return Notifier(
        ssm[0],
        TOKEN_PARAMETER,
        USER_PARAMETER,
        base_url=base_url,
        link_prefix=link_prefix,
        **options,
    )


def record(subject: str | None, message: str, **attributes: str) -> dict[str, Any]:
    """One record as Lambda delivers it from the topic; `attributes` keep their names, with `_` for `.`."""
    return {
        "EventSource": "aws:sns",
        "Sns": {
            "Type": "Notification",
            "MessageId": "m-1",
            "Subject": subject,
            "Message": message,
            "MessageAttributes": {
                name.replace("_", "."): {"Type": "String", "Value": value}
                for name, value in attributes.items()
            },
        },
    }
