"""The index pull request of a run that lands in steps: open it, keep its body current."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from relay_domain.stacking import MilestoneRecord, PullRequestRef, StackRecord
from relay_publish import stacktext
from relay_publish.landing_result import Action, Stepped
from relay_publish.publish import PublishError, PullState
from relay_publish.stack_pulls import NothingToMergeError, StackPulls


@dataclass(frozen=True)
class Indexed:
    """The index pull request is current. `empty` are the milestones its body already says add
    nothing, which a later call must not report differently."""

    url: str
    empty: frozenset[str]


def sha256(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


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
) -> Stepped | Indexed:
    """A `Stepped` while the index pull request or its record is not right, else `Indexed`.

    An open pull request from the integration branch into the base is the index, recorded or
    not. When none is open and the last one closed at an older integration head, a new one is
    opened for what landed after it; the old one is left alone.
    """
    found = pulls.find(repository, integration, base)
    live = next((pull for pull in found if pull.state is PullState.OPEN), None)
    earlier = next((pull for pull in found if pull.state is not PullState.OPEN), None)
    if live is None and earlier is not None and earlier.head == integration_head:
        return Indexed(earlier.url, empty)
    shown = stacktext.carried_empty(live.body, text) if live is not None else frozenset()
    empty = empty | shown
    body = stacktext.index_body(
        run_id, text, milestones, empty, earlier.url if earlier is not None else None
    )
    if live is None:
        try:
            live = pulls.open_pull(
                repository, integration, base, stacktext.index_title(run_id, text), body
            )
        except NothingToMergeError:
            if earlier is not None:
                return Indexed(earlier.url, empty)
            raise
        what = Action.INDEX_OPENED
    else:
        what = Action.INDEX_UPDATED
        if live.body.replace("\r\n", "\n") != body:
            pulls.edit_body(repository, live.number, body)
    if live.number < 1:
        raise PublishError("GitHub did not number the index pull request")
    reference = PullRequestRef(number=live.number, url=live.url)
    digest = sha256(body)
    if stack.index_pull_request == reference and stack.index_body_sha256 == digest:
        return Indexed(live.url, empty)
    return Stepped(what, {"index_pull_request": reference, "index_body_sha256": digest})
