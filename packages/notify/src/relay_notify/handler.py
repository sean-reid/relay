"""The Lambda entry point: the owner topic's messages to the owner's phone."""

import functools
import os
from typing import Any

import boto3
from botocore.config import Config

from relay_domain.pushover import PUSHOVER
from relay_notify.service import Notifier

TOKEN_PARAMETER = "RELAY_PUSHOVER_TOKEN_PARAMETER"
USER_PARAMETER = "RELAY_PUSHOVER_USER_PARAMETER"
CONFIG = Config(connect_timeout=1, read_timeout=3, retries={"total_max_attempts": 2})
BASE_URL = "RELAY_PUSHOVER_BASE_URL"
LINK_PREFIX = "RELAY_LINK_PREFIX"


@functools.cache
def notifier() -> Notifier:
    ssm = boto3.client("ssm", config=CONFIG)
    return Notifier(
        ssm,
        os.environ[TOKEN_PARAMETER],
        os.environ[USER_PARAMETER],
        base_url=os.environ.get(BASE_URL, PUSHOVER),
        link_prefix=os.environ.get(LINK_PREFIX, ""),
    )


def handle(event: dict[str, Any], context: object = None) -> None:
    notifier().process(event)
