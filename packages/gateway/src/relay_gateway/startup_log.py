"""Drop the LiteLLM startup records that describe how this gateway is meant to run."""

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager

PROXY_LOGGER = "LiteLLM Proxy"

EXPECTED_FORMATTED = (
    "LITELLM_MASTER_KEY is not set! All requests will be treated as INTERNAL_USER with no admin "
    "access. Set LITELLM_MASTER_KEY for production use.",
    "dangerously_permit_weak_or_unset_master_key is on, so the proxy is starting with no master "
    "key, which accepts every request without authentication. Never run this outside local "
    "development.",
    "custom_auth is configured but 'custom_auth_run_common_checks' is not set. "
    "Problem: budgets, model-access allowlists, and per-model rate limits configured "
    "on your DB team/project records will NOT be enforced for custom-auth requests "
    "(rate limits set directly on the returned UserAPIKeyAuth still apply). "
    "Fix: set 'general_settings.custom_auth_run_common_checks: true'. "
    "Docs: https://docs.litellm.ai/docs/proxy/custom_auth",
)
EXPECTED_PATTERN = re.compile(r"gc\.freeze pinned \d+ startup objects")


class ExpectedStartup(logging.Filter):
    """Matches whole messages, so any other record on the logger still passes."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return message not in EXPECTED_FORMATTED and not EXPECTED_PATTERN.fullmatch(message)


@contextmanager
def expected_startup_silenced() -> Iterator[None]:
    """Filter the proxy logger for the gateway's lifetime and leave it, and the startup flag, as found."""
    import litellm

    logger = logging.getLogger(PROXY_LOGGER)
    drop = ExpectedStartup()
    suppressed = litellm.suppress_startup_output
    logger.addFilter(drop)
    try:
        yield
    finally:
        logger.removeFilter(drop)
        litellm.suppress_startup_output = suppressed  # type: ignore[misc]
