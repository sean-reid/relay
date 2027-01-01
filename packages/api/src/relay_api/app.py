"""The control API: a FastAPI app built over the records and inputs it is given."""

from collections.abc import Callable

from fastapi import FastAPI

from relay_api import errors
from relay_api.advice import Advisor
from relay_api.auth import Authenticate
from relay_api.deps import Services, no_key, no_list
from relay_api.guard import REQUEST_SECONDS, Guard
from relay_api.nudge import Nudge, nothing
from relay_api.pass_chance import PassChance
from relay_api.routes import router
from relay_api.timing import Timing, to_stdout
from relay_store.bundles import Bundles
from relay_store.control import ControlRecords
from relay_store.evidence import EvidenceStore
from relay_store.evidence_digest import DigestedEvidence
from relay_store.inputs import Inputs
from relay_store.lifecycle import LifecycleRecords
from relay_store.notes import NoteRecords
from relay_store.records import Records
from relay_store.s3 import S3Inputs


def create_app(
    records: Records,
    inputs: Inputs,
    evidence: EvidenceStore,
    control: ControlRecords,
    lifecycle: LifecycleRecords,
    notes: NoteRecords,
    authenticate: Authenticate,
    version: str,
    request_seconds: float = REQUEST_SECONDS,
    month_limit_usd: str | None = None,
    nudge: Nudge = nothing,
    advisor: Advisor | None = None,
    log_line: Callable[[str], None] = to_stdout,
    digested: DigestedEvidence | None = None,
    answer_key: Callable[[], str | None] = no_key,
    pass_chance: PassChance | None = None,
    bundles: Bundles | None = None,
    repositories: Callable[[], frozenset[str] | None] = no_list,
) -> FastAPI:
    """Build the app. Uploads are presigned, so the inputs half has to be S3. Evidence is only read; `digested`, when given, is the cloud evidence read through its digests. `bundles`, when given, is where an attempt's commit is read from."""
    if not isinstance(inputs, S3Inputs):
        raise TypeError("the API needs the S3 inputs store; the file store cannot presign uploads")
    app = FastAPI(
        title="relay",
        version=version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = Services(
        records,
        inputs,
        evidence,
        control,
        lifecycle,
        notes,
        authenticate,
        version,
        month_limit_usd,
        nudge,
        advisor,
        digested,
        answer_key,
        pass_chance,
        bundles,
        repositories=repositories,
    )
    errors.install(app)
    app.add_middleware(Guard, authenticate=authenticate, request_seconds=request_seconds)
    app.add_middleware(Timing, emit=log_line)
    app.include_router(router)
    return app
