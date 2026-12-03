"""The owner's phone through the platform's owner topic: a publish, with no Pushover credential here."""

import re
import threading
import time
from collections.abc import Mapping
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from relay_controller.channels import (
    DASHBOARD_VARIABLE,
    TIMEOUT_SECONDS,
    ChannelError,
    notice_of,
    refusal_of,
)
from relay_controller.messages import Message, join_link
from relay_domain import notice as contract
from relay_domain.pushover import Notice, retry_after_seconds

TOPIC_VARIABLE = "RELAY_NOTICE_TOPIC_ARN"
_ARN = re.compile(r"arn:aws[a-z-]*:sns:([a-z0-9-]+):[0-9]{12}:[A-Za-z0-9_-]{1,256}")
# Codes no retry will change: a caller that is not allowed, a topic that is not there, a request
# or key the service will always refuse. Throttling, 5xx, timeouts, and anything unknown may pass.
_PERMANENT = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "AuthorizationError",
        "EndpointDisabled",
        "InvalidClientTokenId",
        "InvalidParameter",
        "InvalidParameterValue",
        "InvalidSecurity",
        "KMSAccessDenied",
        "KMSDisabled",
        "KMSInvalidState",
        "KMSNotFound",
        "KMSOptInRequired",
        "NotFound",
        "NotFoundException",
        "SignatureDoesNotMatch",
        "UnrecognizedClientException",
        "ValidationError",
        "ValidationException",
    }
)
_DENIED_STATUS = 403
_CODE = re.compile(r"[A-Za-z0-9_.]{1,64}")


class SnsChannel:
    """Tells the owner's phone by publishing a notice to the owner topic, once per `send`.

    `topic_arn` is the topic's. `dashboard` is the address links point at; without it a message
    goes without one. The outcomes are `PushoverChannel`'s: a notice outside the limits, or a
    request the topic will always refuse, a denied caller included, is permanent; everything else
    may pass.
    """

    def __init__(
        self,
        topic_arn: str,
        *,
        dashboard: str | None = None,
        client: Any = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> None:
        found = _ARN.fullmatch(topic_arn)
        if found is None:
            raise ValueError("the notice topic is an SNS topic ARN")
        if dashboard is not None:
            join_link(dashboard, "/")
        self._topic = topic_arn
        self._dashboard = dashboard
        self._timeout = timeout
        self._client = client or boto3.client(
            "sns",
            region_name=found.group(1),
            config=Config(
                connect_timeout=min(2, timeout),
                read_timeout=timeout,
                retries={"total_max_attempts": 1},
            ),
        )

    refusal_cause = "the notice topic and the role's permission to publish to it"

    def __repr__(self) -> str:
        return "SnsChannel()"

    def send(self, message: Message) -> None:
        notice = notice_of(message, self._dashboard)
        failure = refusal_of(lambda: contract.check_publishable(notice))
        if failure is not None:
            raise failure
        outcome: list[ChannelError | None] = []

        def work() -> None:
            outcome.append(self._publish(notice))

        worker = threading.Thread(target=work, daemon=True)
        deadline = time.monotonic() + self._timeout
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            raise ChannelError("the notice topic did not answer in time")
        if outcome and outcome[0] is not None:
            raise outcome[0]

    def _publish(self, notice: Notice) -> ChannelError | None:
        try:
            self._client.publish(
                TopicArn=self._topic,
                Subject=notice.title,
                Message=notice.body,
                MessageAttributes=contract.attributes(notice),
            )
        except ClientError as error:
            return _refusal(error)
        except (BotoCoreError, OSError):
            return ChannelError("the notice topic could not be reached")
        return None


def _refusal(error: ClientError) -> ChannelError:
    given = str(error.response.get("Error", {}).get("Code", ""))
    code = given if _CODE.fullmatch(given) else None
    meta = error.response.get("ResponseMetadata", {})
    if code in _PERMANENT or meta.get("HTTPStatusCode") == _DENIED_STATUS:
        return ChannelError(
            f"the notice topic refused the message ({code or 'denied'})",
            permanent=True,
            code=code,
        )
    headers: Mapping[str, str] = meta.get("HTTPHeaders", {})
    return ChannelError(
        "the notice topic could not take the message",
        retry_after=retry_after_seconds(headers.get("retry-after")),
        code=code,
    )


def sns_from_environment(env: Mapping[str, str]) -> SnsChannel | None:
    """The topic channel `env` configures, or None when `RELAY_NOTICE_TOPIC_ARN` is not set.

    `RELAY_DASHBOARD_URL`, when set, is the address links point at; a bad one raises `ValueError`.
    """
    topic = env.get(TOPIC_VARIABLE, "").strip()
    if not topic:
        return None
    return SnsChannel(topic, dashboard=env.get(DASHBOARD_VARIABLE) or None)
