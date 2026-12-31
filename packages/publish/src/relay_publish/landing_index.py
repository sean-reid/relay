"""The index pull request of a run that lands in steps: open it, keep its body current."""

import hashlib
from collections.abc import Sequence

from relay_domain.stacking import MilestoneRecord, MilestoneState, PullRequestRef, StackRecord
from relay_publish import stacktext
from relay_publish.landing_result import Action, Stepped
from relay_publish.publish import Found, PublishError, PullState, RefusedError
from relay_publish.stack_pulls import NothingToMergeError, StackPulls

CLOSED_INDEX = (
    "the index pull request was closed without merging; that is the owner's call, "
    "so nothing was opened again"
)


def sha256(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _open(found: Sequence[Found], stack: StackRecord) -> Found | None:
    """The recorded index when it is still open, else any open one."""
    live = [pull for pull in found if pull.state is PullState.OPEN]
    recorded = stack.index_pull_request
    chosen = next((p for p in live if recorded and p.number == recorded.number), None)
    return chosen or (live[0] if live else None)


def _number(pull: Found) -> int:
    return pull.number


def sync_index(
    pulls: StackPulls,
    repository: str,
    run_id: str,
    base: str,
    integration: str,
    integration_head: str,
    stack: StackRecord,
    text: stacktext.LandingText,
    milestones: Sequence[MilestoneRecord],
    empty: frozenset[str],
    *,
    settled: bool,
) -> Stepped | str:
    """A `Stepped` while the index pull request or its record is not right, else its URL.

    The recorded index pull request is used while it is open, else any open one from the
    integration branch into the base. With none open, the latest earlier one decides: merged at
    the current integration head means nothing is left, merged earlier means a follow-up is
    opened for what landed after it, and closed without merging is refused. Until `settled`,
    the lines of milestones still checked are not compared: whether one adds nothing is learned
    only when landing tries it, and the body must not swing between the two readings.
    """
    found = pulls.find(repository, integration, base)
    live = _open(found, stack)
    earlier = max((p for p in found if p.state is not PullState.OPEN), key=_number, default=None)
    if live is None and earlier is not None:
        if earlier.state is PullState.CLOSED:
            raise RefusedError(CLOSED_INDEX)
        if earlier.head == integration_head:
            return earlier.url
    body = stacktext.index_body(
        run_id, text, milestones, empty, earlier.url if earlier is not None else None
    )
    ignore = [] if settled else [m.milestone_id for m in milestones if _checked(m)]
    matches = exact = False
    if live is None:
        try:
            live = pulls.open_pull(
                repository, integration, base, stacktext.index_title(run_id, text), body
            )
        except NothingToMergeError:
            if earlier is not None:
                return earlier.url
            raise
        what = Action.INDEX_OPENED
    else:
        what = Action.INDEX_UPDATED
        if live.number < 1:
            raise PublishError("GitHub did not number the index pull request")
        matches = stacktext.same_body(live.body, body, ignore)
        exact = stacktext.same_body(live.body, body)
        if not matches:
            pulls.edit_body(repository, live.number, body)
    if live.number < 1:
        raise PublishError("GitHub did not number the index pull request")
    reference = PullRequestRef(number=live.number, url=live.url)
    digest = sha256(body)
    recorded = stack.index_pull_request == reference
    if recorded and (stack.index_body_sha256 == digest or (matches and not exact)):
        return live.url
    return Stepped(what, {"index_pull_request": reference, "index_body_sha256": digest})


def _checked(record: MilestoneRecord) -> bool:
    return record.state is MilestoneState.CHECKED
