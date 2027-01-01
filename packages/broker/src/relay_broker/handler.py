"""The Lambda entry point: `relay_broker.handler.handle`, event `{"run_id": "<id>"}`."""

import os
from collections.abc import Mapping
from typing import Any

from relay_broker.broker import LOG, Broker
from relay_broker.decide import HOURLY_LIMIT, MAX_HOURLY_LIMIT
from relay_broker.sources import KeySource
from relay_publish.appconfig import DEFAULT_API
from relay_store.backend import BUCKET, DYNAMODB_ENDPOINT, S3_ENDPOINT, TABLE, endpoint_override
from relay_store.clients import dynamodb_client, s3_client, ssm_client
from relay_store.dynamo import DynamoRecords
from relay_store.repository_list import PARAMETER_VARIABLE as REPOSITORIES_PARAMETER
from relay_store.repository_list import RepositoryList

KEY_PARAMETER = "RELAY_GITHUB_APP_KEY_PARAMETER"
ID_PARAMETER = "RELAY_GITHUB_APP_ID_PARAMETER"
API = "RELAY_GITHUB_API"
HOURLY_LIMIT_SETTING = "RELAY_BROKER_HOURLY_LIMIT"

_broker: Broker | None = None


def hourly_limit(environ: Mapping[str, str]) -> int:
    """The tokens an hour the owner set, or the default when it is unset or not a whole number
    from 1 to the maximum."""
    text = environ.get(HOURLY_LIMIT_SETTING)
    if text is None:
        return HOURLY_LIMIT
    if text.isascii() and text.isdigit() and 1 <= int(text) <= MAX_HOURLY_LIMIT:
        return int(text)
    LOG.warning(
        "hourly limit setting ignored",
        extra={"setting": HOURLY_LIMIT_SETTING, "value": text[:20], "used": HOURLY_LIMIT},
    )
    return HOURLY_LIMIT


def build(environ: Mapping[str, str], ssm: Any = None) -> Broker:
    """The broker the environment describes. The repositories it may issue for are read from
    the named parameter on every request, never from here."""
    client = ssm or ssm_client()
    return Broker(
        DynamoRecords(
            environ[TABLE], dynamodb_client(endpoint_override(environ, DYNAMODB_ENDPOINT))
        ),
        s3_client(endpoint_override(environ, S3_ENDPOINT)),
        environ[BUCKET],
        KeySource(client, environ[KEY_PARAMETER], environ[ID_PARAMETER]),
        RepositoryList(client, environ[REPOSITORIES_PARAMETER]),
        environ.get(API, DEFAULT_API),
        hourly_limit=hourly_limit(environ),
    )


def handle(event: object, context: object = None) -> dict[str, str]:
    global _broker
    if _broker is None:
        _broker = build(os.environ)
    return _broker.handle(event)
