"""Choosing the stores from the environment, the way the controller and worker do."""

import logging
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError

from relay_api.advice import KeySource, make_advisor
from relay_api.app import create_app
from relay_api.auth import Authenticate
from relay_api.deps import no_key
from relay_api.nudge import make_nudge
from relay_api.pass_chance import make_pass_chance
from relay_api.publishing import listed_repositories
from relay_domain.installed import version_of
from relay_domain.money import Usd
from relay_store.backend import WORK, open_backend
from relay_store.clients import Limits
from relay_store.s3 import S3Inputs

# One store call ends within attempts x (connect + read) = 2 x (1 + 3) = 8 s, plus backoff, so a
# request budget of 18 s and one call in flight past it end inside the function's 29.
API_LIMITS = Limits(connect=1, read=3, attempts=2)
MONTH_LIMIT = "RELAY_MONTH_LIMIT_USD"
ANSWER_KEY = "RELAY_ANSWER_LINK_KEY"
ANSWER_KEY_PARAMETER = "RELAY_ANSWER_KEY_PARAMETER"
INPUTS_KEPT = 64
LOG = logging.getLogger("relay_api")


class ConfigError(Exception):
    pass


def month_limit(environ: Mapping[str, str]) -> str | None:
    """RELAY_MONTH_LIMIT_USD as a canonical decimal string, or None when unset or empty."""
    raw = environ.get(MONTH_LIMIT, "").strip()
    if not raw:
        return None
    try:
        return TypeAdapter(Usd).dump_python(TypeAdapter(Usd).validate_python(raw))  # type: ignore[no-any-return]
    except ValidationError as error:
        raise ConfigError(f"{MONTH_LIMIT} must be a non-negative decimal such as 250.00") from error


def answer_key(environ: Mapping[str, str]) -> Callable[[], str | None]:
    """Where answer links are checked against: the key in RELAY_ANSWER_LINK_KEY, else the one in
    the SSM parameter named by RELAY_ANSWER_KEY_PARAMETER, read on first use. With neither, no
    link opens."""
    literal = environ.get(ANSWER_KEY, "").strip()
    if literal:
        return lambda: literal
    parameter = environ.get(ANSWER_KEY_PARAMETER, "").strip()
    return KeySource(parameter, label="answer link key").get if parameter else no_key


def build_app(authenticate: Authenticate, environ: Mapping[str, str] = os.environ) -> FastAPI:
    """The app over DynamoDB and the S3 buckets named by RELAY_TABLE_NAME, RELAY_INPUTS_BUCKET, and
    RELAY_EVIDENCE_BUCKET. The function reads evidence and never writes it or probes the bucket;
    it keeps a digest of each object in the table.

    The input cache goes under
    RELAY_WORK, by default a directory in the temp directory, the one place a Lambda function
    can write.

    An invalid RELAY_MONTH_LIMIT_USD is logged once and the limit is reported as null: it is a
    display figure, and every route should not fail for it. `relay-api serve` refuses it first.
    """
    try:
        limit = month_limit(environ)
    except ConfigError as error:
        LOG.error("%s; reporting no limit", error)
        limit = None
    work = environ.get(WORK) or str(Path(tempfile.gettempdir()) / "relay-api")
    backend = open_backend(None, {**environ, WORK: work}, API_LIMITS)
    if isinstance(backend.inputs, S3Inputs):
        backend.inputs.keep_verified(INPUTS_KEPT)
    advisor = make_advisor(environ)
    return create_app(
        backend.records,
        backend.inputs,
        backend.evidence,
        backend.control,
        backend.lifecycle,
        backend.notes,
        authenticate,
        version_of("relay-api"),
        month_limit_usd=limit,
        nudge=make_nudge(environ),
        advisor=advisor,
        digested=backend.digested,
        answer_key=answer_key(environ),
        pass_chance=make_pass_chance(environ, advisor),
        bundles=backend.bundles,
        repositories=listed_repositories(environ),
    )
