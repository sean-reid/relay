"""The halves a run is carried with, and how a process chooses them."""

import ipaddress
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from relay_store.bundles import Bundles, FileBundles, S3Bundles
from relay_store.clients import Limits, dynamodb_client, one_session, s3_client, s3_evidence_client
from relay_store.control import ControlRecords
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.dynamo_lifecycle import DynamoLifecycle
from relay_store.dynamo_loop_lock import DynamoLoopLock
from relay_store.dynamo_notes import DynamoNotes
from relay_store.dynamo_outbox import DynamoOutbox
from relay_store.dynamo_stack import DynamoStack
from relay_store.errors import StoreError
from relay_store.evidence import EvidenceStore, FileEvidence
from relay_store.evidence_digest import DigestedEvidence, DynamoDigests
from relay_store.evidence_s3 import S3Evidence
from relay_store.inputs import Inputs
from relay_store.lifecycle import LifecycleRecords
from relay_store.local import LocalStore, default_root
from relay_store.local_control import LocalControl
from relay_store.local_lifecycle import LocalLifecycle
from relay_store.local_loop_lock import LocalLoopLock
from relay_store.local_notes import LocalNotes
from relay_store.local_outbox import LocalOutbox
from relay_store.local_stack import LocalStack
from relay_store.loop_lock import LoopLock
from relay_store.notes import NoteRecords
from relay_store.outbox import OutboxRecords
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.scratch import Scratch
from relay_store.stack import StackRecords

STORE = "RELAY_STORE"
TABLE = "RELAY_TABLE_NAME"
BUCKET = "RELAY_INPUTS_BUCKET"
EVIDENCE_BUCKET = "RELAY_EVIDENCE_BUCKET"
WORK = "RELAY_WORK"
DYNAMODB_ENDPOINT = "RELAY_AWS_ENDPOINT_DYNAMODB"
S3_ENDPOINT = "RELAY_AWS_ENDPOINT_S3"


@dataclass(frozen=True)
class Backend:
    records: Records
    inputs: Inputs
    scratch: Scratch
    evidence: EvidenceStore
    stack: StackRecords
    control: ControlRecords
    outbox: OutboxRecords
    loop_lock: LoopLock
    lifecycle: LifecycleRecords
    notes: NoteRecords
    bundles: Bundles
    digested: DigestedEvidence | None = None


def file_backend(root: Path) -> Backend:
    """The file store: records, inputs, scratch, and evidence all under `root`."""
    store = LocalStore(root)
    return Backend(
        store,
        store,
        store.scratch,
        FileEvidence(store.scratch),
        LocalStack(store),
        LocalControl(store),
        LocalOutbox(store),
        LocalLoopLock(store),
        LocalLifecycle(store),
        LocalNotes(store),
        FileBundles(store.scratch),
    )


def cloud_backend(
    table: str,
    bucket: str,
    evidence_bucket: str,
    work: Path,
    dynamodb_endpoint: str | None = None,
    s3_endpoint: str | None = None,
    limits: Limits | None = None,
) -> Backend:
    """Records in DynamoDB, inputs, evidence and commit bundles in S3, scratch and the input cache
    under `work`.

    `limits` replaces the clients' default timeouts and attempts."""
    _private(work)
    with one_session():
        records = DynamoRecords(table, dynamodb_client(dynamodb_endpoint, limits))
        inputs = S3Inputs(bucket, s3_client(s3_endpoint, limits), work / "inputs")
        evidence = S3Evidence(evidence_bucket, s3_evidence_client(s3_endpoint, limits))
        bundles = S3Bundles(evidence_bucket, s3_evidence_client(s3_endpoint, limits))
    return Backend(
        records,
        inputs,
        Scratch(work),
        evidence,
        DynamoStack(records),
        DynamoControl(records),
        DynamoOutbox(records),
        DynamoLoopLock(records),
        DynamoLifecycle(records),
        DynamoNotes(records),
        bundles,
        DigestedEvidence(evidence, DynamoDigests(table, records.client)),
    )


def _private(directory: Path) -> None:
    """Make the directory if needed, and require it to be ours, not a link, and mode 0700."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise StoreError(f"{directory} is a symbolic link; the work root must be a directory")
    if info.st_uid != os.getuid():
        raise StoreError(f"{directory} belongs to another user")
    directory.chmod(0o700)


def endpoint_override(environ: Mapping[str, str], name: str) -> str | None:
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


def selects_cloud(store: Path | None, environ: Mapping[str, str] = os.environ) -> bool:
    """Whether `open_backend` would choose DynamoDB and S3, decided without opening anything."""
    if store is not None or environ.get(STORE):
        return False
    return bool(environ.get(TABLE) or environ.get(BUCKET) or environ.get(EVIDENCE_BUCKET))


def open_backend(
    store: Path | None, environ: Mapping[str, str] = os.environ, limits: Limits | None = None
) -> Backend:
    """The backend `--store` and the environment select.

    `--store` and RELAY_STORE name the file store. Without either, RELAY_TABLE_NAME,
    RELAY_INPUTS_BUCKET, and RELAY_EVIDENCE_BUCKET together name DynamoDB and S3, and neither
    is the default file store.
    """
    table, bucket = environ.get(TABLE), environ.get(BUCKET)
    evidence = environ.get(EVIDENCE_BUCKET)
    if store is not None:
        return file_backend(store)
    if environ.get(STORE):
        if table or bucket or evidence:
            raise StoreError(
                f"{STORE} and {TABLE}, {BUCKET}, or {EVIDENCE_BUCKET} are both set; unset one"
            )
        return file_backend(Path(environ[STORE]))
    if table and bucket and evidence:
        work = Path(environ.get(WORK) or Path.home() / ".relay" / "work")
        return cloud_backend(
            table,
            bucket,
            evidence,
            work,
            endpoint_override(environ, DYNAMODB_ENDPOINT),
            endpoint_override(environ, S3_ENDPOINT),
            limits,
        )
    if table or bucket or evidence:
        names = {TABLE: table, BUCKET: bucket, EVIDENCE_BUCKET: evidence}
        missing = next(name for name, value in names.items() if not value)
        raise StoreError(
            f"{TABLE}, {BUCKET}, and {EVIDENCE_BUCKET} go together; {missing} is not set"
        )
    return file_backend(default_root())
