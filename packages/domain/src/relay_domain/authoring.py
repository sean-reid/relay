"""What the checks of a handoff cost to write, as far as it is observable.

`attachments/authoring.json` holds counts that follow from the spec and the commit alone, so it is
part of the hashed bundle and two inits of one spec still give one bundle. The time of the first
init and the proofs scoped since live in `authoring-state.json` beside the bundle, which prepare
neither lists nor hashes.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.identifiers import Sha256
from relay_domain.loading import load_json
from relay_domain.money import Usd

AUTHORING_FILE = "attachments/authoring.json"
AUTHORING_STATE_FILE = "authoring-state.json"
AUTHORING_MAX_BYTES = 16 * 1024


class AuthoringRecord(Contract):
    """The checks as init found them. `checks` leaves out regression guards, which are counted in
    `guards`. `check_lines` counts the committed files the authored visible checks run: a word of
    the command that is a file, or a directory, which counts every file under it, less files over
    1 MiB and past 8 MiB in all. Lock files, manifests and vendored sources are never counted. It is
    null when the files could not be read.
    `held_out_lines` counts the files init found for the held-out checks, not the Lean statement
    files or the upstream copies."""

    schema_version: Literal["1.0"]
    checks: int = Field(ge=0)
    guards: int = Field(ge=0)
    held_out_checks: int = Field(ge=0)
    check_lines: int | None = Field(ge=0)
    held_out_lines: int = Field(ge=0)
    drafting_usd: Usd | None = None


class AuthoringState(Contract):
    """What changes as a handoff is worked on. `first_init_at` is the first init of the directory;
    the wall time from it to a submit includes every idle hour, so it bounds the effort from above.
    `scoped_proofs` counts the scope runs that recorded a proof different from the previous one,
    which is the number of times a proof was acted on, not of times prove ran."""

    schema_version: Literal["1.0"]
    first_init_at: UtcDatetime
    inits: int = Field(ge=1)
    scoped_proofs: int = Field(ge=0)
    last_proof_sha256: Sha256 | None = None


def _read[T: BaseModel](model: type[T], data: bytes) -> T | None:
    if len(data) > AUTHORING_MAX_BYTES:
        return None
    try:
        return model.model_validate(load_json(data.decode("utf-8")))
    except ValueError:
        return None


def read_authoring(data: bytes) -> AuthoringRecord | None:
    """The record in `data`, or None when it is too large or is not one."""
    return _read(AuthoringRecord, data)


def read_state(data: bytes) -> AuthoringState | None:
    """The state in `data`, or None when it is too large or is not one."""
    return _read(AuthoringState, data)


def authoring_data(
    record: AuthoringRecord, state: AuthoringState | None, now: datetime
) -> dict[str, Any]:
    """What the review screen shows. Without the state there is no time and no proof count."""
    return {
        "checks": record.checks,
        "guards": record.guards,
        "held_out_checks": record.held_out_checks,
        "lines": None if record.check_lines is None else record.check_lines + record.held_out_lines,
        "scoped_proofs": None if state is None else state.scoped_proofs,
        "inits": None if state is None else state.inits,
        "minutes_since_first_init": None
        if state is None
        else max(0, int((now - state.first_init_at).total_seconds() // 60)),
    }
