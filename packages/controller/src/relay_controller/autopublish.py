"""Publishing for the controller loop, through the GitHub App and the relay_publish package."""

import contextlib
import sys
from collections.abc import Callable
from datetime import datetime

from relay_controller.publisher import Done, Late, Outcome, Retry, RetryAfter, Stuck
from relay_domain.events import Actor, ActorKind
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_publish.github_app import AppSession, configuration
from relay_publish.publish import (
    OpenedLateError,
    PublishError,
    PullState,
    RefusedError,
    branch_name,
)
from relay_publish.requested import NOTE, held_session, hidden_strings, publish_pending
from relay_publish.stack_pulls import head_unseen
from relay_publish.transport import ApiError
from relay_store.backend import Backend

AUTOMATIC = Actor(kind=ActorKind.CONTROLLER, id="automatic")
AUTOMATIC_NOTE = "the controller published it after the checks passed"
LONGEST_WAIT_SECONDS = 24 * 3600


def _warn(line: str) -> None:
    print(line, file=sys.stderr)


class AutoPublisher:
    """Publishes each run's pending request as the App, keeping one session per repository."""

    def __init__(
        self,
        backend: Backend,
        clock: Callable[[], datetime],
        sleep: Callable[[float], None],
        remote: str | None = None,
        warn: Callable[[str], None] = _warn,
    ) -> None:
        self._backend = backend
        self._clock = clock
        self._sleep = sleep
        self._remote = remote
        self._warn = warn
        self._sessions: dict[str, AppSession] = {}

    def publish(self, run: RunRecord, request: PublishRequest) -> Outcome:
        try:
            config = configuration()
        except PublishError as error:
            return self._unconfigured(request, error)
        attempt = publish_pending(
            self._backend,
            run,
            request,
            request.requested_by,
            self._remote,
            config=config,
            sessions=self._sessions,
            hidden=hidden_strings(self._backend, config, self._remote),
            note=AUTOMATIC_NOTE if request.requested_by == AUTOMATIC else NOTE,
            clock=self._clock,
            warn=self._warn,
            sleep=self._sleep,
        )
        if attempt.published is not None:
            return Done(attempt.published.url)
        assert attempt.problem is not None
        return _outcome(attempt.error, attempt.problem)

    def open_pull(self, run: RunRecord) -> str | None:
        """The address of the pull request open or merged for the run's candidate, if there is one.

        One lookup through the App; any failure raises.
        """
        candidate = self._backend.records.candidate(run.run_id)
        if candidate is None:
            return None
        session = held_session(self._sessions, run, configuration(), self._sleep)
        found = session.find(run.repository, branch_name(run.run_id), run.target_branch)
        return next(
            (
                pull.url
                for pull in found
                if pull.head == candidate.head and pull.state is not PullState.CLOSED
            ),
            None,
        )

    def close(self) -> None:
        for session in self._sessions.values():
            session.close()
        self._sessions.clear()

    def _unconfigured(self, request: PublishRequest, error: PublishError) -> Outcome:
        problem = str(error).partition(", or pass")[0]
        with contextlib.suppress(Exception):
            self._backend.records.fail_publish(request, problem, self._clock())
        return Stuck(problem)


def _outcome(error: Exception | None, problem: str) -> Outcome:
    if isinstance(error, ApiError) and error.rate_limited and error.retry_after is not None:
        return RetryAfter(min(max(error.retry_after, 1.0), LONGEST_WAIT_SECONDS), problem)
    if isinstance(error, OpenedLateError):
        return Late(problem)
    if isinstance(error, RefusedError):
        return Stuck(problem)
    if isinstance(error, ApiError) and error.status == 422 and not head_unseen(error):
        return Stuck(problem)
    return Retry(problem)
