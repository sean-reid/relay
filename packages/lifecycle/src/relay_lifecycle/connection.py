"""The store as the lifecycle function opens it: DynamoDB for records and S3 for manifests."""

import math
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from relay_domain.manifest import RunManifest
from relay_lifecycle.deadline import clamp_read_timeout
from relay_store.backend import BUCKET, DYNAMODB_ENDPOINT, S3_ENDPOINT, TABLE, endpoint_override
from relay_store.budget import clip
from relay_store.clients import Limits, dynamodb_client, s3_client
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.errors import StoreError, StoreUnavailableError
from relay_store.lifecycle import LifecycleRecords
from relay_store.local import MANIFEST_FILE
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.s3_uploads import inputs_prefix, require_hash

LIMITS = Limits(connect=1, read=3, attempts=1)
CALL_SECONDS = 5.0


class ManifestInputs(S3Inputs):
    """Inputs that read a revision's manifest and nothing else under it.

    `manifest` skips the bundle index and the check of the manifest against it, since the role
    this runs under can read `inputs/*/manifest.json` only. No other method is used.
    """

    def manifest(self, content_sha256: str) -> RunManifest:
        require_hash(content_sha256)
        with self._objects.bounded():
            data = self._objects.get(inputs_prefix(content_sha256) + MANIFEST_FILE)
        try:
            return RunManifest.model_validate_json(data)
        except ValueError as error:
            raise StoreError(f"the manifest under {content_sha256} is damaged") from error


def _within_budget(**_: object) -> None:
    if clip(math.inf) <= time.monotonic():
        raise StoreUnavailableError("the time given to read the store ran out")


@dataclass(frozen=True)
class Store:
    records: Records
    inputs: ManifestInputs
    control: ControlRecords
    lifecycle: LifecycleRecords


class StoreClients(NamedTuple):
    """The two clients a store is read through. They are costly to build and safe to keep."""

    dynamodb: Any
    s3: Any


def store_clients(environ: Mapping[str, str]) -> StoreClients:
    clients = StoreClients(
        dynamodb_client(endpoint_override(environ, DYNAMODB_ENDPOINT), LIMITS),
        s3_client(endpoint_override(environ, S3_ENDPOINT), LIMITS),
    )
    for client in clients:
        client.meta.events.register("before-call.*.*", _within_budget)
        client.meta.events.register("before-call.*.*", clamp_read_timeout)
    return clients


def open_store(environ: Mapping[str, str], clients: StoreClients | None = None) -> Store:
    """The table named by RELAY_TABLE_NAME and the bucket named by RELAY_INPUTS_BUCKET, read
    through `clients` when given."""
    missing = [name for name in (TABLE, BUCKET) if not environ.get(name)]
    if missing:
        raise StoreError(f"{', '.join(missing)} not set")
    dynamodb, s3 = clients or store_clients(environ)
    records = DynamoRecords(environ[TABLE], dynamodb, deadline_seconds=CALL_SECONDS)
    inputs = ManifestInputs(
        environ[BUCKET], s3, Path(tempfile.gettempdir()) / "relay-lifecycle", CALL_SECONDS
    )
    return Store(records, inputs, DynamoControl(records), DynamoLifecycle(records))
