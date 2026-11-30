"""Land a run's milestones one step at a time: an integration branch, a pull request per
milestone into it, and one index pull request from it into the run's base.

`land_step` reads the records and the repository, does at most one outward thing, and returns
what the caller must store. It writes no record and keeps nothing between calls.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from relay_domain.stacking import (
    MilestoneRecord,
    MilestoneState,
    PullRequestRef,
    StackRecord,
    milestone_branch,
)
from relay_publish import stacktext
from relay_publish.landing_index import sync_index
from relay_publish.landing_result import (
    Action,
    NothingLanded,
    Published,
    Step,
    Stepped,
    Waiting,
    WaitKind,
)
from relay_publish.publish import (
    PublishError,
    PullState,
    RefusedError,
    _has_commit,
    _remote_head,
    refuse_option_like,
)
from relay_publish.stack_pulls import NothingToMergeError, StackPulls, _contains, push_plain

S = MilestoneState


@dataclass(frozen=True)
class LandingRun:
    """The run as landing needs it: `repository` is `owner/name`, `base_branch` is where the
    index pull request goes, `source_commit` is where the integration branch starts."""

    run_id: str
    repository: str
    base_branch: str
    source_commit: str


@dataclass(frozen=True)
class _Added:
    """The milestone adds nothing to the integration branch."""


def land_step(
    *,
    repo: Path,
    remote: str,
    run: LandingRun,
    stack: StackRecord,
    milestones: Sequence[MilestoneRecord],
    text: stacktext.LandingText,
    pulls: StackPulls,
    env: Mapping[str, str] | None,
    now: Callable[[], datetime],
) -> Step:
    """The next step of landing. `milestones` are in landing order, one in flight at a time.

    Every outward action looks first and acts only on what is missing, so a call with records
    that predate a finished action returns the same changes and sends nothing again.
    """
    refuse_option_like(remote)
    landing = _Landing(repo, remote, run, stack, text, pulls, env, now)
    head = landing.head(stack.integration_branch)
    if head is None:
        return landing.restore_integration()
    if stack.integration_head is None:
        return landing.adopt_integration(head)
    failed = tuple(m.milestone_id for m in milestones if m.state is S.FAILED)
    empty: set[str] = set()
    while True:
        front = landing.front(milestones, head, empty)
        if front is not None and front.state is S.PUBLISHED:
            return landing.finish(front, head)
        url = ""
        if any(m.state is S.MERGED for m in milestones):
            index = sync_index(
                pulls,
                run.repository,
                run.run_id,
                run.base_branch,
                stack.integration_branch,
                head,
                stack,
                text,
                milestones,
                frozenset(empty),
            )
            if isinstance(index, Stepped):
                return index
            if index.empty - empty:
                empty |= index.empty
                continue
            url = index.url
        if front is None:
            if url:
                return Published(url, failed, tuple(sorted(empty)))
            return NothingLanded(failed, tuple(sorted(empty)))
        if front.state is not S.CHECKED:
            return Waiting(
                WaitKind.NOT_READY,
                f"milestone {front.milestone_id} is {front.state.value}, not checked",
                front.milestone_id,
            )
        started = landing.start(front)
        if isinstance(started, _Added):
            empty.add(front.milestone_id)
            continue
        return started


class _Landing:
    def __init__(
        self,
        repo: Path,
        remote: str,
        run: LandingRun,
        stack: StackRecord,
        text: stacktext.LandingText,
        pulls: StackPulls,
        env: Mapping[str, str] | None,
        now: Callable[[], datetime],
    ) -> None:
        self.repo = repo
        self.remote = remote
        self.run = run
        self.stack = stack
        self.text = text
        self.pulls = pulls
        self.env = env
        self.now = now

    def head(self, branch: str) -> str | None:
        return _remote_head(self.repo, self.remote, f"refs/heads/{branch}", self.env)

    def local(self, commit: str, what: str) -> str:
        if not _has_commit(self.repo, commit):
            raise RefusedError(f"this machine does not hold {what} {commit}")
        return commit

    def holds(self, head: str, commit: str) -> bool:
        return head == commit or _contains(self.repo, head, commit)

    def restore_integration(self) -> Stepped:
        commit = self.local(self.stack.integration_head or self.run.source_commit, "the commit")
        push_plain(self.repo, self.remote, commit, self.stack.integration_branch, self.env)
        return Stepped(Action.INTEGRATION_PUSHED, {"integration_head": commit})

    def adopt_integration(self, head: str) -> Stepped:
        if head != self.run.source_commit:
            raise RefusedError(
                f"{self.stack.integration_branch} is at {head}, not the run's source "
                f"commit {self.run.source_commit}; the branch is taken"
            )
        return Stepped(Action.INTEGRATION_PUSHED, {"integration_head": head})

    def front(
        self, milestones: Sequence[MilestoneRecord], head: str, empty: set[str]
    ) -> MilestoneRecord | None:
        """The first milestone landing has not finished with, skipping those that add nothing."""
        for record in milestones:
            if record.state in (S.MERGED, S.FAILED) or record.milestone_id in empty:
                continue
            if record.state is S.CHECKED and record.head and self.holds(head, record.head):
                empty.add(record.milestone_id)
                continue
            return record
        return None

    def start(self, record: MilestoneRecord) -> Stepped | _Added:
        assert record.head is not None
        branch = milestone_branch(self.run.run_id, record.milestone_id)
        commit = self.local(record.head, "the milestone head")
        if self.head(branch) != commit:
            push_plain(self.repo, self.remote, commit, branch, self.env)
        return self.open_milestone(record, branch)

    def open_milestone(self, record: MilestoneRecord, branch: str) -> Stepped | _Added:
        integration = self.stack.integration_branch
        found = self.pulls.find(self.run.repository, branch, integration)
        taken = next(
            (p for p in found if p.state is PullState.OPEN and p.head != record.head), None
        )
        if taken is not None:
            raise RefusedError(
                f"{taken.url} is open from {branch} at {taken.head}, not the milestone's "
                f"{record.head}; the branch is taken"
            )
        mine = next((p for p in found if p.head == record.head), None)
        if mine is not None and mine.state is PullState.CLOSED:
            raise RefusedError(f"{mine.url} was closed without merging; nothing was opened")
        if mine is None:
            milestone = _named(self.text, record.milestone_id)
            try:
                mine = self.pulls.open_pull(
                    self.run.repository,
                    branch,
                    integration,
                    stacktext.milestone_title(milestone),
                    stacktext.milestone_body(self.run.run_id, milestone),
                )
            except NothingToMergeError:
                return _Added()
        if mine.number < 1:
            raise PublishError("GitHub did not number the milestone pull request")
        return Stepped(
            Action.MILESTONE_OPENED,
            milestone_id=record.milestone_id,
            milestone_changes={
                "branch": branch,
                "pull_request": PullRequestRef(number=mine.number, url=mine.url),
            },
            target_state=S.PUBLISHED,
        )

    def finish(self, record: MilestoneRecord, head: str) -> Stepped | Waiting:
        assert record.merged_head is not None
        assert record.pull_request is not None
        merged = self.local(record.merged_head, "the merged commit")
        integration = self.stack.integration_branch
        if self.stack.integration_head != merged:
            if not self.holds(head, merged):
                push_plain(self.repo, self.remote, merged, integration, self.env)
            return Stepped(Action.INTEGRATION_ADVANCED, {"integration_head": merged})
        if not self.holds(head, merged):
            raise RefusedError(f"{integration} no longer holds {merged}; nothing was pushed")
        number = record.pull_request.number
        pull = self.pulls.pull(self.run.repository, number)
        if pull.merged or pull.state is PullState.MERGED:
            when = _moment(pull.merged_at) or self.now()
            return Stepped(
                Action.MILESTONE_MERGED,
                milestone_id=record.milestone_id,
                milestone_changes={"merged_at": when},
                target_state=S.MERGED,
            )
        if pull.state is PullState.CLOSED:
            raise RefusedError(f"{pull.url} was closed without merging")
        return Waiting(
            WaitKind.UNMERGED,
            f"{pull.url} is not shown merged though {integration} holds {merged}",
            record.milestone_id,
            number,
            pull.head,
        )


def _named(text: stacktext.LandingText, milestone_id: str) -> stacktext.MilestoneText:
    for milestone in text.milestones:
        if milestone.id == milestone_id:
            return milestone
    raise RefusedError(f"the manifest names no milestone {milestone_id}")


def _moment(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None
