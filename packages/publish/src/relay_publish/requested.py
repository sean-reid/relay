"""Publish the runs whose owner asked for it from the dashboard."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from relay_domain.events import Actor, StaleVersionError
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.github_app import AppConfig, AppSession, configuration
from relay_publish.publish import WORKSPACE_REPOSITORY, Published, PublishError
from relay_publish.publish import publish as publish_run
from relay_publish.scrub import sentence
from relay_store.backend import Backend
from relay_store.records import every_run

NOTE = "the owner requested it from the dashboard"
MOVED = "The run changed while it was being published."
UNEXPECTED = "Publishing failed unexpectedly; see the controller's log."


class AppConfigError(Exception):
    """The GitHub App is not set up on this machine; no request is touched."""


def publish_as_app(
    backend: Backend,
    record: RunRecord,
    actor: Actor,
    now: datetime,
    remote: str | None = None,
    note: str = "",
    config: AppConfig | None = None,
) -> Published:
    """Publish `record` through the GitHub App, which pushes with its own short-lived token."""
    session = AppSession(record.repository, config or configuration())
    try:
        return publish_run(
            backend.records,
            backend.inputs,
            backend.scratch,
            record.run_id,
            session,
            actor,
            now,
            remote,
            session.token,
            evidence=backend.evidence,
            note=note,
        )
    finally:
        session.close()


def _waiting(backend: Backend, run: RunRecord) -> PublishRequest | None:
    """The request this machine should act on for `run`, if it has one."""
    request = backend.records.publish_request(run.run_id)
    if request is None or not request.pending or request.run_version != run.version:
        return None
    held = backend.scratch.workspace(run.run_id) / WORKSPACE_REPOSITORY
    return request if Path(held).is_dir() else None


def publish_requested(
    backend: Backend,
    actor: Actor,
    remote: str | None = None,
    *,
    say: Callable[[str], None],
    warn: Callable[[str], None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Publish each publishing run that holds a pending request and whose repository is here.

    Each outcome is passed to `say` as it happens. A run that cannot be published has the reason
    recorded on its request, and the rest go on. Returns True if any run failed. The App's
    configuration is read once, and only if there is something to publish; if it is missing
    nothing is recorded.
    """
    records = backend.records
    publishing = [run for run in every_run(records) if run.state is RunState.PUBLISHING]
    work = [(run, request) for run in reversed(publishing) if (request := _waiting(backend, run))]
    if not work:
        return False
    try:
        config = configuration()
    except PublishError as error:
        raise AppConfigError(str(error).split("; set both")[0] + "; set both") from None
    hidden = (
        (str(config.key_file), "the key file"),
        (remote or "", "the remote"),
        (str(backend.scratch.root), "the work directory"),
        (str(Path.home()), "the home directory"),
    )
    failed = False
    for run, request in work:
        try:
            done = publish_as_app(backend, run, actor, clock(), remote, NOTE, config)
        except Exception as error:
            if isinstance(error, StaleVersionError):
                problem = MOVED
            elif isinstance(error, PublishError):
                problem = sentence(error, hidden)
            else:
                problem = UNEXPECTED
                warn(f"{run.run_id}  {type(error).__name__}: {sentence(error, hidden)}")
            say(f"{run.run_id}  failed: {problem}")
            failed = True
            try:
                records.fail_publish(request, problem, clock())
            except Exception as recording:
                warn(f"{run.run_id}  could not record the failure ({type(recording).__name__})")
        else:
            say(f"{run.run_id}  {done.branch}  {done.url}")
    return failed
