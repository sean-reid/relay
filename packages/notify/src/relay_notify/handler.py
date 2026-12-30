"""The Lambda entry point: the owner topic's messages to the owner's phone."""

import functools
import os
from typing import Any

import boto3
from botocore.config import Config

from relay_domain.pushover import PUSHOVER
from relay_notify.cap import Cap
from relay_notify.service import Notifier, NtfyParameters

TOKEN_PARAMETER = "RELAY_PUSHOVER_TOKEN_PARAMETER"
USER_PARAMETER = "RELAY_PUSHOVER_USER_PARAMETER"
NTFY_PARAMETERS = (
    "RELAY_NTFY_TOPIC_PARAMETER",
    "RELAY_NTFY_URL_PARAMETER",
    "RELAY_NTFY_TOKEN_PARAMETER",
)
ATTEMPTS, CONNECT_SECONDS, READ_SECONDS = 2, 1, 3
CONFIG = Config(
    connect_timeout=CONNECT_SECONDS,
    read_timeout=READ_SECONDS,
    retries={"total_max_attempts": ATTEMPTS},
)
BASE_URL = "RELAY_PUSHOVER_BASE_URL"
LINK_PREFIX = "RELAY_LINK_PREFIX"
TABLE = "RELAY_TABLE_NAME"


@functools.cache
def notifier() -> Notifier:
    ssm = boto3.client("ssm", config=CONFIG)
    table = os.environ.get(TABLE)
    cap = Cap(boto3.client("dynamodb", config=CONFIG), table) if table else None
    names = [os.environ.get(variable) for variable in NTFY_PARAMETERS]
    # A version published before the settings carry these names has none of them.
    found = NtfyParameters(*map(str, names)) if all(names) else None
    return Notifier(
        ssm,
        os.environ[TOKEN_PARAMETER],
        os.environ[USER_PARAMETER],
        ntfy_parameters=found,
        base_url=os.environ.get(BASE_URL, PUSHOVER),
        link_prefix=os.environ.get(LINK_PREFIX, ""),
        cap=cap,
    )


def handle(event: dict[str, Any], context: object = None) -> None:
    notifier().process(event)
