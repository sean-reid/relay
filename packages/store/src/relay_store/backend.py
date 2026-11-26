"""The three halves a run is carried with, and how a process chooses them."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from relay_store.clients import dynamodb_client, s3_client
from relay_store.dynamo import DynamoRecords
from relay_store.errors import StoreError
from relay_store.inputs import Inputs
from relay_store.local import LocalStore, default_root
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.scratch import Scratch

STORE = "RELAY_STORE"
TABLE = "RELAY_TABLE_NAME"
BUCKET = "RELAY_INPUTS_BUCKET"
WORK = "RELAY_WORK"
DYNAMODB_ENDPOINT = "RELAY_AWS_ENDPOINT_DYNAMODB"
S3_ENDPOINT = "RELAY_AWS_ENDPOINT_S3"


class Backend(NamedTuple):
    records: Records
    inputs: Inputs
    scratch: Scratch


def file_backend(root: Path) -> Backend:
    """The file store: records, inputs, and scratch all under `root`."""
    store = LocalStore(root)
    return Backend(store, store, store.scratch)


def cloud_backend(
    table: str,
    bucket: str,
    work: Path,
    dynamodb_endpoint: str | None = None,
    s3_endpoint: str | None = None,
) -> Backend:
    """Records in DynamoDB and inputs in S3, with scratch and the input cache under `work`."""
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    records = DynamoRecords(table, dynamodb_client(dynamodb_endpoint))
    inputs = S3Inputs(bucket, s3_client(s3_endpoint), work / "inputs")
    return Backend(records, inputs, Scratch(work))


def open_backend(store: Path | None, environ: Mapping[str, str] = os.environ) -> Backend:
    """The backend `--store` and the environment select.

    `--store` and RELAY_STORE name the file store. Without either, RELAY_TABLE_NAME and
    RELAY_INPUTS_BUCKET together name DynamoDB and S3, and neither is the default file store.
    """
    table, bucket = environ.get(TABLE), environ.get(BUCKET)
    if store is not None:
        return file_backend(store)
    if environ.get(STORE):
        if table or bucket:
            raise StoreError(f"{STORE} and {TABLE} or {BUCKET} are both set; unset one")
        return file_backend(Path(environ[STORE]))
    if table and bucket:
        work = Path(environ.get(WORK) or Path.home() / ".relay" / "work")
        return cloud_backend(
            table, bucket, work, environ.get(DYNAMODB_ENDPOINT), environ.get(S3_ENDPOINT)
        )
    if table or bucket:
        missing = BUCKET if table else TABLE
        raise StoreError(f"{TABLE} and {BUCKET} go together; {missing} is not set")
    return file_backend(default_root())
