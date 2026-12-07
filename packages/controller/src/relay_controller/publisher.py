"""The seam between the controller loop and whatever publishes a run's pull request."""

from dataclasses import dataclass
from typing import Protocol

from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_publish.publish import Found


@dataclass(frozen=True)
class Done:
    """The pull request is open, or was; the run has moved on."""

    url: str


@dataclass(frozen=True)
class RetryAfter:
    """The other side asked for `seconds` of quiet."""

    seconds: float
    problem: str


@dataclass(frozen=True)
class Retry:
    """It failed in a way that waiting may heal; try again with growing pauses."""

    problem: str


@dataclass(frozen=True)
class Stuck:
    """It failed in a way waiting does not heal; the owner or the repository has to."""

    problem: str


@dataclass(frozen=True)
class Late:
    """A pull request is open for a run that ended first; the owner has to close it."""

    problem: str


Outcome = Done | RetryAfter | Retry | Stuck | Late


class Publisher(Protocol):
    def publish(self, run: RunRecord, request: PublishRequest) -> Outcome:
        """Publish the run `request` names, and record on the request what came of it.

        It returns its outcome for every failure it can name; only a stop signal escapes.
        """
        ...

    def open_pull(self, run: RunRecord) -> Found | None:
        """The pull request open or merged at the run's candidate, if there is one. The lookup
        is bounded in time and any failure raises."""
        ...

    def forget(self, run_id: str) -> None:
        """Drop what is kept for a run that ended."""
        ...
