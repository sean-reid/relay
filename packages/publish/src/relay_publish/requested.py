"""Publish the runs whose owner asked for it from the dashboard."""

import math
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from relay_domain.events import Actor, StaleVersionError
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_publish.brokered import Invoke
from relay_publish.github_app import ApiError, AppConfig, AppSession, configuration
from relay_publish.publish import WORKSPACE_REPOSITORY, Published, PublishError
from relay_publish.publish import publish as publish_run
from relay_publish.scrub import sentence
from relay_publish.tokens import RepositoryUnavailableError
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
    session: AppSession | None = None,
) -> Published:
    """Publish `record` through the GitHub App, which pushes with its own short-lived token.

    A `session` the caller keeps is used as it is and left open, so its token and what it has read
    carry over to the next call; without one, a session lives for this call alone.
    """
    owned = session is None
    if session is None:
        session = AppSession(record.repository, config or configuration(), run_id=record.run_id)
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
            control=backend.control,
        )
    finally:
        if owned:
            session.close()


def _count(number: int, unit: str, about: bool) -> str:
    if number == 1:
        return f"1 {unit}"
    return f"{'about ' if about else ''}{number} {unit}s"


def _wait_in_words(seconds: float) -> str:
    if seconds > 24 * 3600:
        return "about a day"
    if seconds < 60:
        return _count(max(math.ceil(seconds), 1), "second", False)
    if seconds < 3600:
        return _count(math.ceil(seconds / 60), "minute", True)
    return _count(math.ceil(seconds / 3600), "hour", True)


def _problem(error: PublishError, hidden: tuple[tuple[str, str], ...]) -> str:
    """The sentence to record for a failed publish; a rate limit says when to try again."""
    if isinstance(error, ApiError) and error.rate_limited:
        when = (
            f"in {_wait_in_words(error.retry_after)}"
            if error.retry_after is not None
            else "later, as GitHub gave no time"
        )
        error = PublishError(f"GitHub is limiting how often relay can publish; try again {when}")
    return sentence(error, hidden)


def _waiting(backend: Backend, run: RunRecord) -> PublishRequest | None:
    """The request this machine should act on for `run`, if it has one."""
    request = backend.records.publish_request(run.run_id)
    if request is None or not request.pending or request.run_version != run.version:
        return None
    held = backend.scratch.workspace(run.run_id) / WORKSPACE_REPOSITORY
    return request if Path(held).is_dir() else None


@dataclass(frozen=True)
class Attempt:
    """What one try at a pending request came to: the pull request, or what went wrong."""

    published: Published | None = None
    problem: str | None = None
    error: Exception | None = None


def hidden_strings(
    backend: Backend, config: AppConfig, remote: str | None
) -> tuple[tuple[str, str], ...]:
    """What a recorded problem must not show, with the words that stand in for each."""
    held = (
        (remote or "", "the remote"),
        (str(backend.scratch.root), "the work directory"),
        (str(Path.home()), "the home directory"),
    )
    return held if config.function else ((str(config.key_file), "the key file"), *held)


def held_session(
    sessions: MutableMapping[str, AppSession],
    run: RunRecord,
    config: AppConfig,
    sleep: Callable[[float], None] = time.sleep,
    invoke: Invoke | None = None,
) -> AppSession:
    """The session kept for the run's repository, or for the run when a function issues tokens."""
    key = run.run_id if config.function else run.repository
    session = sessions.get(key)
    if session is None:
        session = sessions[key] = AppSession(
            run.repository, config, sleep, run_id=run.run_id, invoke=invoke
        )
    return session


def publish_pending(
    backend: Backend,
    run: RunRecord,
    request: PublishRequest,
    actor: Actor,
    remote: str | None,
    *,
    config: AppConfig,
    sessions: MutableMapping[str, AppSession],
    hidden: tuple[tuple[str, str], ...],
    note: str,
    clock: Callable[[], datetime],
    warn: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
    invoke: Invoke | None = None,
) -> Attempt:
    """Publish one run as the App and record on its request what became of it.

    A failure is recorded as one scrubbed sentence and returned with the error that caused it;
    nothing but a stop signal escapes. `sessions` holds one session per repository, or one per
    run when a token function issues the tokens, `invoke` standing in for the call to it.
    """
    key = run.run_id if config.function else run.repository
    session = held_session(sessions, run, config, sleep, invoke)
    try:
        done = publish_as_app(backend, run, actor, clock(), remote, note, config, session=session)
    except Exception as error:
        if isinstance(error, StaleVersionError):
            problem = MOVED
        elif isinstance(error, PublishError):
            problem = _problem(error, hidden)
            if isinstance(error, RepositoryUnavailableError) and (dead := sessions.pop(key, None)):
                dead.close()
        else:
            problem = UNEXPECTED
            warn(f"{run.run_id}  {type(error).__name__}: {sentence(error, hidden)}")
        try:
            backend.records.fail_publish(request, problem, clock())
        except Exception as recording:
            warn(f"{run.run_id}  could not record the failure ({type(recording).__name__})")
        return Attempt(problem=problem, error=error)
    if config.function and (finished := sessions.pop(key, None)):
        finished.close()
    return Attempt(published=done)


def publish_requested(
    backend: Backend,
    actor: Actor,
    remote: str | None = None,
    *,
    say: Callable[[str], None],
    warn: Callable[[str], None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sessions: MutableMapping[str, AppSession] | None = None,
) -> bool:
    """Publish each publishing run that holds a pending request and whose repository is here.

    Each outcome is passed to `say` as it happens. A run that cannot be published has the reason
    recorded on its request, and the rest go on. Returns True if any run failed. The App's
    configuration is read once, and only if there is something to publish; if it is missing
    nothing is recorded. Sessions are kept by repository in `sessions`, which a long-running caller
    passes in to keep tokens and reads across passes and closes itself; without it they are closed
    when the pass ends.
    """
    records = backend.records
    publishing = [
        run
        for run in every_run(
            records,
            lambda run_id: warn(f"run {run_id} is not published: its record cannot be read"),
        )
        if run.state is RunState.PUBLISHING
    ]
    work = [(run, request) for run in reversed(publishing) if (request := _waiting(backend, run))]
    if not work:
        return False
    try:
        config = configuration()
    except PublishError as error:
        raise AppConfigError(str(error).split("; set both")[0] + "; set both") from None
    hidden = hidden_strings(backend, config, remote)
    failed = False
    held: MutableMapping[str, AppSession] = {} if sessions is None else sessions
    try:
        for run, request in work:
            attempt = publish_pending(
                backend,
                run,
                request,
                actor,
                remote,
                config=config,
                sessions=held,
                hidden=hidden,
                note=NOTE,
                clock=clock,
                warn=warn,
            )
            if attempt.published is not None:
                say(f"{run.run_id}  {attempt.published.branch}  {attempt.published.url}")
            else:
                say(f"{run.run_id}  failed: {attempt.problem}")
                failed = True
    finally:
        if sessions is None:
            for session in held.values():
                session.close()
    return failed
