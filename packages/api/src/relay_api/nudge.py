"""Ask the worker's starter to look at the store now, after a write that can make work."""

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

from botocore.config import Config

from relay_api import aws

FUNCTION = "RELAY_LIFECYCLE_FUNCTION"
QUALIFIER = "live"
LOG = logging.getLogger("relay_api")
_CONFIG = Config(connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 1})

type Nudge = Callable[[], None]


def nothing() -> None:
    return None


def lambda_client() -> Any:
    return aws.client("lambda", _CONFIG)


def warm(environ: Mapping[str, str]) -> None:
    """Build the Lambda client at start when the environment names a function. Makes no request
    and raises nothing: a client that cannot be built is tried again at the first nudge."""
    if environ.get(FUNCTION, ""):
        try:
            lambda_client()
        except Exception as error:
            LOG.warning("could not prepare the starter client: %s", type(error).__name__)


def make_nudge(environ: Mapping[str, str], client: Any = None) -> Nudge:
    """A function that invokes the starter without waiting for it, or `nothing` when the
    environment names no function. The client is the one `warm` built at start, or is built on the
    first call, so a client that cannot be built never stops the API starting. Every failure is
    logged once as a warning and dropped."""
    name = environ.get(FUNCTION, "")
    if not name:
        return nothing
    built = [client]

    def nudge() -> None:
        try:
            if built[0] is None:
                built[0] = lambda_client()
            built[0].invoke(
                FunctionName=name,
                Qualifier=QUALIFIER,
                InvocationType="Event",
                Payload=json.dumps({"source": "api"}).encode(),
            )
        except Exception as error:
            LOG.warning("could not nudge the starter: %s", type(error).__name__)

    return nudge
