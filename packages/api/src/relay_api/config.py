"""Choosing the stores from the environment, the way the controller and worker do."""

import os
import tempfile
from collections.abc import Mapping
from importlib.metadata import version
from pathlib import Path

from fastapi import FastAPI

from relay_api.app import create_app
from relay_api.auth import Authenticate
from relay_store.backend import WORK, open_backend


def build_app(authenticate: Authenticate, environ: Mapping[str, str] = os.environ) -> FastAPI:
    """The app over DynamoDB and the S3 buckets named by RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and
    RELAY_EVIDENCE_BUCKET. The function reads evidence and never writes it or probes the bucket.

    The input cache goes under
    RELAY_WORK, by default a directory in the temp directory, the one place a Lambda function
    can write.
    """
    work = environ.get(WORK) or str(Path(tempfile.gettempdir()) / "relay-api")
    backend = open_backend(None, {**environ, WORK: work})
    return create_app(
        backend.records,
        backend.inputs,
        backend.evidence,
        authenticate,
        version("relay-api"),
    )
