import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fake_github import TOKEN, FakeGitHub

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.stacking import MilestoneRecord, MilestoneState, StackRecord
from relay_domain.tasks import CheckRecord
from relay_publish.github_app import GitHubApp
from relay_publish.landing import LandingRun, land_step
from relay_publish.landing_index import sha256
from relay_publish.landing_result import (
    Action,
    NothingLanded,
    Published,
    Step,
    Stepped,
    Waiting,
    WaitKind,
    stack_after,
)
from relay_publish.publish import RefusedError
from relay_publish.stacktext import LandingText, MilestoneText
from relay_store.stack import move_milestone, next_version

REPOSITORY = "sean-reid/relay"
RUN_ID = "abcd1234-0001"
AT = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
INTEGRATION = f"relay/run-{RUN_ID[:8]}/integration"
A = Action


def _git(directory: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class MemoryStack:
    """Milestone records saved the way the real stores save them: compare, then bump."""

    def __init__(self) -> None:
        self.records: dict[str, MilestoneRecord] = {}

    def save_milestone(
        self, record: MilestoneRecord, expected_version: int | None
    ) -> MilestoneRecord:
        held = self.records[record.milestone_id]
        assert held.version == expected_version
        saved = record.model_copy(update={"version": next_version(expected_version)})
        self.records[record.milestone_id] = saved
        return saved


class LandingWorld:
    """A bare repository behind the fake GitHub, a clone that builds commits, and the records."""

    def __init__(self, root: Path, github: FakeGitHub) -> None:
        self.github = github
        self.bare = root / "remote.git"
        self.work = root / "work"
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.bare)], check=True)
        subprocess.run(["git", "init", "--quiet", str(self.work)], check=True)
        self.git("remote", "add", "origin", str(self.bare))
        self.source = self.commit("base")
        self.push(self.source, "main")
        github.attach(REPOSITORY, self.bare)
        self.pulls = GitHubApp(TOKEN, github.url, github.clock.sleep)
        self.run = LandingRun(RUN_ID, REPOSITORY, "main", self.source)
        self.stack = StackRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            version=0,
            updated_at=AT,
            integration_branch=INTEGRATION,
        )
        self.store = MemoryStack()
        self.text = LandingText("add the parser and the printer", ())
        self.tip = self.source

    def git(self, *args: str) -> str:
        return _git(self.work, *args)

    def commit(self, name: str, parent: str | None = None) -> str:
        if parent:
            self.git("checkout", "--quiet", "--detach", parent)
        (self.work / name).write_text(name)
        self.git("add", name)
        self.git("commit", "--quiet", "--message", name)
        return self.git("rev-parse", "HEAD")

    def name(self, milestone_id: str) -> None:
        text = MilestoneText(milestone_id, f"Add {milestone_id}")
        self.text = LandingText(self.text.summary, (*self.text.milestones, text))

    def milestone(self, name: str, head: str | None = None) -> MilestoneRecord:
        """A checked milestone built on the integration tip so far, with its merged commit."""
        head = head or self.commit(f"{name}.txt", self.source)
        merged = head
        if self.tip != self.source:
            self.git("checkout", "--quiet", "--detach", self.tip)
            self.git("merge", "--quiet", "--no-ff", "--message", f"merge {name}", head)
            merged = self.git("rev-parse", "HEAD")
        base, self.tip = self.tip, merged
        self.name(name)
        passed = CheckRecord(
            check_id="tests",
            version=1,
            adapter=CheckAdapter.COMMAND,
            outcome=CheckOutcome.PASSED,
            commit=merged,
        )
        return MilestoneRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            milestone_id=name,
            state=MilestoneState.CHECKED,
            version=0,
            updated_at=AT,
            head=head,
            base=base,
            merged_head=merged,
            checks=(passed,),
        )

    def failed(self, name: str) -> MilestoneRecord:
        self.name(name)
        return MilestoneRecord(
            schema_version="1.0",
            run_id=RUN_ID,
            milestone_id=name,
            state=MilestoneState.FAILED,
            version=0,
            updated_at=AT,
            problem="the build broke on a secret detail",
        )

    def records(self, *milestones: MilestoneRecord) -> None:
        self.store.records = {record.milestone_id: record for record in milestones}

    def step(self) -> Step:
        return land_step(
            repo=self.work,
            remote=str(self.bare),
            run=self.run,
            stack=self.stack,
            milestones=tuple(self.store.records.values()),
            text=self.text,
            pulls=self.pulls,
            env=None,
            now=lambda: AT,
        )

    def apply(self, step: Stepped) -> None:
        if step.stack_changes:
            saved = stack_after(self.stack, step, AT)
            self.stack = saved.model_copy(update={"version": self.stack.version + 1})
        if step.target_state is not None:
            assert step.milestone_id is not None
            move_milestone(
                self.store,  # type: ignore[arg-type]
                self.store.records[step.milestone_id],
                step.target_state,
                AT,
                **step.milestone_changes,
            )

    def drive(self, limit: int = 60) -> list[Step]:
        """Step and store until a result that is not `Stepped`; every step, the last included."""
        seen: list[Step] = []
        for _ in range(limit):
            step = self.step()
            seen.append(step)
            if not isinstance(step, Stepped):
                return seen
            self.apply(step)
        raise AssertionError("landing did not settle")

    def state(self, name: str) -> MilestoneState:
        return self.store.records[name].state

    def branches(self) -> dict[str, str]:
        listing = _git(self.bare, "for-each-ref", "--format=%(refname:short) %(objectname)")
        return {line.split()[0]: line.split()[1] for line in listing.splitlines()}

    def pull_list(self) -> list[tuple[int, str, str, str]]:
        return [
            (p["number"], p["branch"], p["base"], "merged" if p["merged_at"] else p["state"])
            for p in self.github.pulls
        ]

    def snapshot(self) -> tuple[Any, ...]:
        bodies = [(p["number"], p["body"], p["title"]) for p in self.github.pulls]
        return (self.branches(), self.pull_list(), bodies, dict(self.github.comments))

    def sync(self) -> None:
        self.pulls.find(REPOSITORY, INTEGRATION, "main")

    def push(self, commit: str, branch: str) -> None:
        self.git("push", "--quiet", "origin", f"{commit}:refs/heads/{branch}")

    def patches(self) -> int:
        return len([seen for seen in self.github.requests if seen.method == "PATCH"])


@pytest.fixture
def world(tmp_path: Path, github: FakeGitHub) -> Iterator[LandingWorld]:
    made = LandingWorld(tmp_path, github)
    yield made
    made.pulls.close()


def milestone_branch(name: str) -> str:
    return f"relay/run-{RUN_ID[:8]}/m/{name}"


def three(world: LandingWorld) -> None:
    world.records(*(world.milestone(name) for name in ("m1", "m2", "m3")))


def landed(world: LandingWorld, *names: str) -> None:
    """Step until each named milestone is merged and the index pull request has followed."""
    while not all(world.state(name) is MilestoneState.MERGED for name in names):
        step = world.step()
        assert isinstance(step, Stepped)
        world.apply(step)
    step = world.step()
    assert isinstance(step, Stepped)
    assert step.what is A.INDEX_OPENED
    world.apply(step)


def test_three_milestones_land_one_step_at_a_time(world: LandingWorld) -> None:
    three(world)
    base = {"main"}
    expected = [
        (A.INTEGRATION_PUSHED, base | {INTEGRATION}, []),
        (A.MILESTONE_OPENED, base | {INTEGRATION, milestone_branch("m1")}, [(1, "open")]),
        (A.INTEGRATION_ADVANCED, None, [(1, "open")]),
        (A.MILESTONE_MERGED, None, [(1, "merged")]),
        (A.INDEX_OPENED, None, [(1, "merged"), (2, "open")]),
        (A.MILESTONE_OPENED, None, [(1, "merged"), (2, "open"), (3, "open")]),
        (A.INTEGRATION_ADVANCED, None, [(1, "merged"), (2, "open"), (3, "open")]),
        (A.MILESTONE_MERGED, None, [(1, "merged"), (2, "open"), (3, "merged")]),
        (A.INDEX_UPDATED, None, [(1, "merged"), (2, "open"), (3, "merged")]),
        (A.MILESTONE_OPENED, None, [(1, "merged"), (2, "open"), (3, "merged"), (4, "open")]),
        (A.INTEGRATION_ADVANCED, None, [(1, "merged"), (2, "open"), (3, "merged"), (4, "open")]),
        (A.MILESTONE_MERGED, None, [(1, "merged"), (2, "open"), (3, "merged"), (4, "merged")]),
        (A.INDEX_UPDATED, None, [(1, "merged"), (2, "open"), (3, "merged"), (4, "merged")]),
    ]
    for what, branches, pulls in expected:
        step = world.step()
        assert isinstance(step, Stepped)
        assert step.what is what
        world.apply(step)
        if branches is not None:
            assert set(world.branches()) == branches
        assert [(n, state) for n, _, _, state in world.pull_list()] == pulls
    last = world.step()
    index = world.github.pulls[1]
    assert last == Published(index["html_url"])
    assert world.pull_list()[1:3] == [
        (2, INTEGRATION, "main", "open"),
        (3, milestone_branch("m2"), INTEGRATION, "merged"),
    ]
    assert world.branches()[INTEGRATION] == world.store.records["m3"].merged_head
    assert world.patches() == 2
    assert world.stack.index_pull_request is not None
    assert world.stack.index_pull_request.number == 2
    assert world.stack.index_body_sha256 == sha256(index["body"])
    assert world.stack.integration_head == world.store.records["m3"].merged_head
    for name in ("m1", "m2", "m3"):
        record = world.store.records[name]
        assert record.state is MilestoneState.MERGED
        assert record.merged_at is not None
        assert record.branch == milestone_branch(name)
    for line in ("`m1`: Add m1, merged", "`m3`: Add m3, merged"):
        assert line in index["body"]
    assert "merge commit" in index["body"]


def test_a_repeated_step_returns_the_same_change_and_sends_nothing_again(
    world: LandingWorld,
) -> None:
    three(world)
    for _ in range(60):
        first = world.step()
        before = world.snapshot()
        sent = len(world.github.requests)
        again = world.step()
        if not isinstance(first, Stepped):
            assert again == first
            break
        assert isinstance(again, Stepped)
        assert (again.stack_changes, again.milestone_id, again.milestone_changes) == (
            first.stack_changes,
            first.milestone_id,
            first.milestone_changes,
        )
        assert again.target_state == first.target_state
        assert world.snapshot() == before
        assert not [s for s in world.github.requests[sent:] if s.method in ("POST", "PATCH")]
        world.apply(first)
    else:
        raise AssertionError("landing did not settle")
    assert len(world.github.pulls) == 4
    assert world.patches() == 2


def test_a_diverged_integration_branch_is_refused_and_nothing_moves(world: LandingWorld) -> None:
    three(world)
    for _ in range(2):
        step = world.step()
        assert isinstance(step, Stepped)
        world.apply(step)
    assert world.state("m1") is MilestoneState.PUBLISHED
    world.push(world.commit("someone-else.txt", world.source), INTEGRATION)
    before = world.snapshot()
    with pytest.raises(RefusedError, match="nothing was pushed"):
        world.step()
    assert world.snapshot() == before


def test_an_integration_branch_that_is_not_the_runs_source_is_refused(
    world: LandingWorld,
) -> None:
    three(world)
    world.push(world.commit("taken.txt", world.source), INTEGRATION)
    before = world.snapshot()
    with pytest.raises(RefusedError, match="the branch is taken"):
        world.step()
    assert world.snapshot() == before


def test_a_milestone_already_in_the_integration_branch_is_skipped_and_reported(
    world: LandingWorld,
) -> None:
    first = world.milestone("m1")
    twice = world.milestone("m2", head=first.head)
    world.records(first, twice)
    *steps, last = world.drive()
    assert last == Published(world.github.pulls[1]["html_url"], (), ("m2",))
    assert world.state("m2") is MilestoneState.CHECKED
    assert [s.what for s in steps if isinstance(s, Stepped)].count(A.MILESTONE_OPENED) == 1
    assert len(world.github.pulls) == 2
    assert "`m2`: Add m2, adds nothing, already in the branch" in world.github.pulls[1]["body"]


def test_github_refusing_an_empty_milestone_pull_request_skips_it_too(
    world: LandingWorld, tmp_path_factory: pytest.TempPathFactory
) -> None:
    first = world.milestone("m1")
    spare = world.commit("m2.txt", world.source)
    world.records(first, world.milestone("m2", head=spare))
    landed(world, "m1")
    world.push(spare, "spare")
    other = tmp_path_factory.mktemp("other") / "clone"
    world.git("clone", "--quiet", str(world.bare), str(other))
    world.git("-C", str(other), "checkout", "--quiet", "--detach", f"origin/{INTEGRATION}")
    world.git("-C", str(other), "merge", "--quiet", "--no-ff", "--message", "theirs", spare)
    world.git("-C", str(other), "push", "--quiet", "origin", f"HEAD:refs/heads/{INTEGRATION}")
    steps = world.drive()
    assert [s.what for s in steps if isinstance(s, Stepped)] == [A.INDEX_UPDATED]
    assert steps[-1] == Published(world.github.pulls[1]["html_url"], (), ("m2",))
    assert milestone_branch("m2") in world.branches()
    assert len(world.github.pulls) == 2
    assert world.state("m2") is MilestoneState.CHECKED


def test_a_failed_milestone_is_reported_and_landing_goes_on_to_the_next(
    world: LandingWorld,
) -> None:
    world.records(world.milestone("m1"), world.failed("m2"), world.milestone("m3"))
    *_, last = world.drive()
    assert isinstance(last, Published)
    assert last.failed == ("m2",)
    assert last.empty == ()
    assert [world.state(name) for name in ("m1", "m2", "m3")] == [
        MilestoneState.MERGED,
        MilestoneState.FAILED,
        MilestoneState.MERGED,
    ]
    body = world.github.pulls[1]["body"]
    assert "`m2`: Add m2, failed, see the run" in body
    assert "secret detail" not in body


def test_a_run_whose_milestones_all_failed_lands_nothing(world: LandingWorld) -> None:
    world.records(world.failed("m1"))
    *_, last = world.drive()
    assert last == NothingLanded(("m1",), ())
    assert world.github.pulls == []


def test_a_milestone_that_is_not_checked_yet_is_the_builders_to_finish(
    world: LandingWorld,
) -> None:
    built = world.milestone("m1").model_copy(update={"state": MilestoneState.BUILT, "checks": ()})
    world.records(built)
    *_, last = world.drive()
    assert isinstance(last, Waiting)
    assert last.kind is WaitKind.NOT_READY
    assert last.milestone_id == "m1"


def test_an_index_merged_early_gets_a_follow_up_when_more_lands(world: LandingWorld) -> None:
    world.records(world.milestone("m1"), world.milestone("m2"))
    landed(world, "m1")
    first = dict(world.github.pulls[1])
    assert world.stack.integration_head is not None
    world.push(world.stack.integration_head, "main")
    world.sync()
    assert world.pull_list()[1][3] == "merged"
    *_, last = world.drive()
    assert len(world.github.pulls) == 4
    follow_up = world.github.pulls[3]
    assert (follow_up["branch"], follow_up["base"], follow_up["state"]) == (
        INTEGRATION,
        "main",
        "open",
    )
    assert "was closed before every milestone landed" in follow_up["body"]
    assert world.github.pulls[1]["body"] == first["body"]
    assert world.stack.index_pull_request is not None
    assert world.stack.index_pull_request.number == 4
    assert last == Published(follow_up["html_url"])


def test_an_index_merged_after_the_last_milestone_needs_no_follow_up(
    world: LandingWorld,
) -> None:
    world.records(world.milestone("m1"))
    landed(world, "m1")
    assert world.stack.integration_head is not None
    world.push(world.stack.integration_head, "main")
    world.sync()
    *_, last = world.drive()
    assert last == Published(world.github.pulls[1]["html_url"])
    assert len(world.github.pulls) == 2


def lagging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeGitHub, "_sync", lambda self, pull: None)


def test_a_pull_request_github_does_not_show_merged_is_waited_on_with_what_to_count(
    world: LandingWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.records(world.milestone("m1"))
    for _ in range(3):
        step = world.step()
        assert isinstance(step, Stepped)
        world.apply(step)
    assert world.stack.integration_head == world.store.records["m1"].merged_head
    lagging(monkeypatch)
    before = world.snapshot()
    waiting = world.step()
    assert isinstance(waiting, Waiting)
    assert (waiting.kind, waiting.milestone_id, waiting.pull_request) == (
        WaitKind.UNMERGED,
        "m1",
        1,
    )
    assert waiting.head == world.store.records["m1"].head
    assert world.step() == waiting
    assert world.snapshot() == before
    assert world.state("m1") is MilestoneState.PUBLISHED


def test_a_milestone_pull_request_closed_without_merging_is_refused(
    world: LandingWorld,
) -> None:
    world.records(world.milestone("m1"))
    for _ in range(3):
        step = world.step()
        assert isinstance(step, Stepped)
        world.apply(step)
    world.github.pulls[0]["state"] = "closed"
    with pytest.raises(RefusedError, match="closed without merging"):
        world.step()
