"""An install that has no Pushover parameters forwards nothing and does not fail.

SSM here is moto's, so the answer for a missing parameter is the one the service gives."""

import logging
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from pushover_server import Server
from pushover_server import pushover as pushover

from notify_support import TOKEN, TOKEN_PARAMETER, USER, USER_PARAMETER, record
from relay_notify.service import Notifier


@pytest.fixture
def ssm() -> Iterator[Any]:
    with mock_aws():
        yield boto3.client("ssm", region_name="eu-west-2")


def notifier(ssm: Any, pushover: Server) -> Notifier:
    return Notifier(ssm, TOKEN_PARAMETER, USER_PARAMETER, base_url=pushover.base_url)


def store(ssm: Any, name: str, value: str) -> None:
    ssm.put_parameter(Name=name, Value=value, Type="SecureString")


def test_with_no_parameters_a_message_is_left_alone_and_nothing_is_raised(
    pushover: Server, ssm: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    notifier(ssm, pushover).process({"Records": [record("Run failed", "It failed.")]})
    assert pushover.seen == []
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_with_only_one_parameter_the_message_raises_so_the_mistake_is_seen(
    pushover: Server, ssm: Any
) -> None:
    store(ssm, TOKEN_PARAMETER, TOKEN)
    with pytest.raises(ClientError, match="ParameterNotFound"):
        notifier(ssm, pushover).process({"Records": [record("Run failed", "It failed.")]})
    assert pushover.seen == []


def test_once_the_parameters_exist_the_next_message_is_forwarded(
    pushover: Server, ssm: Any
) -> None:
    service = notifier(ssm, pushover)
    service.process({"Records": [record("First", "before")]})
    store(ssm, TOKEN_PARAMETER, TOKEN)
    store(ssm, USER_PARAMETER, USER)
    service.process({"Records": [record("Second", "after")]})
    (seen,) = pushover.seen
    assert seen.form["title"] == "Second"


def test_a_parameter_that_cannot_be_read_still_raises(pushover: Server, ssm: Any) -> None:
    def denied(**_: Any) -> None:
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetParameter"
        )

    ssm.get_parameter = denied
    with pytest.raises(ClientError, match="AccessDenied"):
        notifier(ssm, pushover).process({"Records": [record("x", "y")]})
