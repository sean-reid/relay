"""The record that binds an idempotency key to the content and run it first named."""

from typing import Annotated

from pydantic import StringConstraints

from relay_domain.base import Contract
from relay_domain.identifiers import Sha256
from relay_domain.runs import IdempotencyKey

RUN_ID = r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"


class Claim(Contract):
    key: IdempotencyKey
    content_sha256: Sha256
    run_id: Annotated[str, StringConstraints(pattern=RUN_ID)]


def conflict_message(claim: Claim, written: bool) -> str:
    holder = (
        f"belongs to run {claim.run_id}, which was submitted"
        if written
        else "was taken by a submission that did not finish,"
    )
    return f"idempotency key {claim.key} {holder} with different content ({claim.content_sha256})"
