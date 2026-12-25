"""`attachments/authoring.json`: what the checks of a handoff cost to write, as far as it is observable."""

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import Sha256
from relay_domain.loading import load_json
from relay_domain.money import Usd

AUTHORING_FILE = "attachments/authoring.json"
AUTHORING_MAX_BYTES = 16 * 1024


class AuthoringRecord(Contract):
    """The first init of a handoff, and the checks as the last init wrote them.

    The wall time from `first_init_at` to a submit includes every idle hour, so it bounds the
    effort from above and is never the effort.
    """

    schema_version: Literal["1.0"]
    first_init_at: UtcDatetime
    inits: int = Field(ge=1)
    checks: int = Field(ge=0)
    held_out_checks: int = Field(ge=0)
    check_lines: int = Field(ge=0)
    held_out_lines: int = Field(ge=0)
    prove_rounds: int = Field(ge=0)
    last_proof_sha256: Sha256 | None = None
    drafting_usd: Usd | None = None


def read_authoring(data: bytes) -> AuthoringRecord | None:
    """The record in `data`, or None when it is too large or is not one."""
    if len(data) > AUTHORING_MAX_BYTES:
        return None
    try:
        return AuthoringRecord.model_validate(load_json(data.decode("utf-8")))
    except ValueError:
        return None


def authoring_data(record: AuthoringRecord, now: datetime) -> dict[str, Any]:
    """The record as the review screen shows it, with the minutes from first init to `now`."""
    return {
        "checks": record.checks,
        "held_out_checks": record.held_out_checks,
        "lines": record.check_lines + record.held_out_lines,
        "inits": record.inits,
        "prove_rounds": record.prove_rounds,
        "minutes_since_first_init": max(0, int((now - record.first_init_at).total_seconds() // 60)),
    }
