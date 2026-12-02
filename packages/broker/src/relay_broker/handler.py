"""The Lambda entry point: `relay_broker.handler.handle`, event `{"run_id": "<id>"}`."""

import os
from collections.abc import Mapping
from typing import Any

from relay_broker.broker import Broker
from relay_broker.sources import KeySource, RepositoryList
from relay_publish.appconfig import DEFAULT_API
from relay_store.backend import BUCKET, DYNAMODB_ENDPOINT, S3_ENDPOINT, TABLE, endpoint_override
from relay_store.clients import dynamodb_client, s3_client, ssm_client
from relay_store.dynamo import DynamoRecords

REPOSITORIES_PARAMETER = "RELAY_BROKER_REPOSITORIES_PARAMETER"
KEY_PARAMETER = "RELAY_GITHUB_APP_KEY_PARAMETER"
ID_PARAMETER = "RELAY_GITHUB_APP_ID_PARAMETER"
API = "RELAY_GITHUB_API"

_broker: Broker | None = None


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
    )


def handle(event: object, context: object = None) -> dict[str, str]:
    global _broker
    if _broker is None:
        _broker = build(os.environ)
    return _broker.handle(event)
