"""The three halves a run is carried with, and how a process chooses them."""

import ipaddress
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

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
    _private(work)
    records = DynamoRecords(table, dynamodb_client(dynamodb_endpoint))
    inputs = S3Inputs(bucket, s3_client(s3_endpoint), work / "inputs")
    return Backend(records, inputs, Scratch(work))


def _private(directory: Path) -> None:
    """Make the directory if needed, and require it to be ours, not a link, and mode 0700."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise StoreError(f"{directory} is a symbolic link; the work root must be a directory")
    if info.st_uid != os.getuid():
        raise StoreError(f"{directory} belongs to another user")
    directory.chmod(0o700)


def _endpoint(environ: Mapping[str, str], name: str) -> str | None:
    """An endpoint override, which must be http or https on this machine: credentials go to it."""
    url = environ.get(name)
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        local = host == "localhost" or (host is not None and ipaddress.ip_address(host).is_loopback)
        allowed = local and parts.scheme in ("http", "https")
    except ValueError:
        allowed = False
    if not allowed:
        raise StoreError(f"{name} must be an http or https URL on localhost or a loopback address")
    return url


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
            table,
            bucket,
            work,
            _endpoint(environ, DYNAMODB_ENDPOINT),
            _endpoint(environ, S3_ENDPOINT),
        )
    if table or bucket:
        missing = BUCKET if table else TABLE
        raise StoreError(f"{TABLE} and {BUCKET} go together; {missing} is not set")
    return file_backend(default_root())
