from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fake_github import FakeGitHub

from relay_domain.stacking import MilestoneState
from relay_publish.landing_index import sha256
from relay_publish.landing_result import (
    Action,
    NothingLanded,
    Published,
    Stepped,
    Waiting,
    WaitKind,
)
from relay_publish.publish import RefusedError
from relay_store.stack import move_milestone

RUN_ID = "abcd1234-0001"
AT = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
INTEGRATION = f"relay/run-{RUN_ID[:8]}/integration"
A = Action
LandingWorld = Any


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


def test_the_index_pull_request_has_the_owners_words_and_a_retry_keeps_its_title(
    world: LandingWorld,
) -> None:
    world.text = replace(
        world.text, title="feat: parse and print", description="Parses the input and prints it."
    )
    world.records(world.milestone("m1"), world.milestone("m2"))
    landed(world, "m1")
    index = world.github.pulls[1]
    assert index["title"] == "feat: parse and print"
    assert index["body"].startswith("Parses the input and prints it.\n\nThis run lands in 2 steps")
    assert world.github.pulls[0]["title"] == "feat: add m1"
    assert world.github.pulls[0]["body"].startswith("Milestone `m1` of run `abcd1234`: Add m1.")
    *_, last = world.drive()
    assert last == Published(index["html_url"])
    assert index["title"] == "feat: parse and print"
    assert index["body"].count("Parses the input and prints it.") == 1
    assert "`m2`: Add m2, merged" in index["body"]


def settle(world: LandingWorld) -> Any:
    """Step to the end, calling every step twice with the same records."""
    for _ in range(60):
        first = world.step()
        before = world.snapshot()
        sent = len(world.github.requests)
        again = world.step()
        if not isinstance(first, Stepped):
            assert again == first
            return first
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
    raise AssertionError("landing did not settle")


def test_a_repeated_step_returns_the_same_change_and_sends_nothing_again(
    world: LandingWorld,
) -> None:
    three(world)
    assert isinstance(settle(world), Published)
    assert len(world.github.pulls) == 4
    assert world.patches() == 2


def test_a_repeat_on_the_empty_milestone_path(world: LandingWorld) -> None:
    first = world.milestone("m1")
    world.records(first, world.milestone("m2", head=first.head))
    last = settle(world)
    assert last == Published(world.github.pulls[1]["html_url"], (), ("m2",))
    assert len(world.github.pulls) == 2


def test_a_repeat_on_the_follow_up_index(world: LandingWorld) -> None:
    world.records(world.milestone("m1"), world.milestone("m2"))
    landed(world, "m1")
    world.push(world.stack.integration_head, "main")
    world.sync()
    last = settle(world)
    assert last == Published(world.github.pulls[3]["html_url"])
    assert len(world.github.pulls) == 4


def test_a_repeat_after_the_stack_change_was_stored_and_the_milestone_move_was_not(
    world: LandingWorld,
) -> None:
    world.records(world.milestone("m1"), world.milestone("m2"))
    for _ in range(3):
        world.apply(world.step())
    assert world.stack.integration_head == world.store.records["m1"].merged_head
    assert world.state("m1") is MilestoneState.PUBLISHED
    assert isinstance(settle(world), Published)


def test_a_repeat_after_the_milestone_move_was_stored_and_the_stack_change_was_not(
    world: LandingWorld,
) -> None:
    world.records(world.milestone("m1"), world.milestone("m2"))
    world.apply(world.step())
    world.apply(world.step())
    record = world.store.records["m1"]
    world.push(record.merged_head, INTEGRATION)
    move_milestone(world.store, record, MilestoneState.MERGED, AT, merged_at=AT)
    assert world.stack.integration_head == world.source
    assert isinstance(settle(world), Published)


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
