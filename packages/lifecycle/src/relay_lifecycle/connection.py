"""The store as the lifecycle function opens it: DynamoDB for records and S3 for manifests."""

import math
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from relay_domain.bundle import INDEX_FILE
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_lifecycle.deadline import TickDeadlineError, bound_attempt
from relay_store.backend import BUCKET, DYNAMODB_ENDPOINT, S3_ENDPOINT, TABLE, endpoint_override
from relay_store.budget import clip, remaining
from relay_store.clients import Limits, dynamodb_client, s3_client
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.dynamo_owed import DynamoOwed
from relay_store.dynamo_recoveries import DynamoRecoveries
from relay_store.errors import StoreError, StoreUnavailableError, UnknownInputsError
from relay_store.lifecycle import LifecycleRecords
from relay_store.local import MANIFEST_FILE
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.s3_errors import ObjectMissingError, mapped
from relay_store.s3_uploads import inputs_prefix, parse_index, require_hash

LIMITS = Limits(connect=1, read=3, attempts=2)
CALL_SECONDS = 5.0


class ManifestRefusedError(StoreError):
    """A manifest that does not match the bundle index its revision was kept with."""


class ManifestUnverifiedError(StoreError):
    """A manifest or index that could not be read, so it could not be checked."""


MANIFEST_BYTES = 1024 * 1024
INDEX_BYTES = 8 * 1024 * 1024


class ManifestInputs(S3Inputs):
    """Inputs that read a revision's index and manifest and nothing else under it.

    `manifest` believes a manifest only when the revision's index describes that revision and
    records the manifest's hash. A revision that fails is added to `refused`; one that could not
    be read for a reason other than being absent is added to `unverified`. No other method is
    used.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.refused: set[str] = set()
        self.unverified: set[str] = set()

    def manifest(self, content_sha256: str) -> RunManifest:
        require_hash(content_sha256)
        try:
            return self._checked(content_sha256)
        except ManifestRefusedError:
            self.refused.add(content_sha256)
            raise
        except (UnknownInputsError, TickDeadlineError):
            raise
        except StoreError as error:
            left = remaining()
            if left is not None and left <= 0:
                raise
            self.unverified.add(content_sha256)
            raise ManifestUnverifiedError(
                f"the manifest under {content_sha256} could not be read to check it"
            ) from error

    def _fetch(self, key: str, cap: int) -> bytes | None:
        """The object's bytes, None when absent. One over `cap` bytes is refused unread."""
        try:
            found = self._objects.call(
                partial(self.client.get_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            )
        except ObjectMissingError:
            return None
        if found["ContentLength"] > cap:
            found["Body"].close()
            raise ManifestRefusedError(f"{key} is over {cap} bytes")
        with mapped():
            return bytes(found["Body"].read())

    def _checked(self, content_sha256: str) -> RunManifest:
        kept = inputs_prefix(content_sha256)
        with self._objects.bounded():
            held = self._fetch(kept + INDEX_FILE, INDEX_BYTES)
            if held is None:
                raise UnknownInputsError(f"no inputs {content_sha256}")
            try:
                index = parse_index(held)
            except StoreError as error:
                raise ManifestRefusedError(
                    f"the index under {content_sha256} is damaged"
                ) from error
            if index.content_sha256 != content_sha256:
                raise ManifestRefusedError(f"the index under {content_sha256} describes others")
            data = self._fetch(kept + MANIFEST_FILE, MANIFEST_BYTES)
        if data is None:
            raise ManifestRefusedError(f"the manifest under {content_sha256} is gone")
        try:
            manifest = RunManifest.model_validate_json(data)
        except ValueError as error:
            raise ManifestRefusedError(f"the manifest under {content_sha256} is damaged") from error
        if manifest_hash(manifest) != index.manifest_sha256:
            raise ManifestRefusedError(
                f"the manifest under {content_sha256} is not the indexed one"
            )
        return manifest


def _within_budget(**_: object) -> None:
    if clip(math.inf) <= time.monotonic():
        raise StoreUnavailableError("the time given to read the store ran out")


@dataclass(frozen=True)
class Store:
    records: Records
    inputs: ManifestInputs
    control: ControlRecords
    lifecycle: LifecycleRecords
    recoveries: DynamoRecoveries
    owed: DynamoOwed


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
        client.meta.events.register("before-send.*.*", bound_attempt)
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
    return Store(
        records,
        inputs,
        DynamoControl(records),
        DynamoLifecycle(records),
        DynamoRecoveries(records),
        DynamoOwed(records),
    )
