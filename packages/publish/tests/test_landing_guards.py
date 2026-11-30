import subprocess
from typing import Any

import pytest

from relay_domain.stacking import MilestoneState
from relay_publish.landing_result import Action, NothingLanded, Published, Stepped
from relay_publish.publish import RefusedError
from relay_publish.stacktext import LandingText

RUN_ID = "abcd1234-0001"
REPOSITORY = "sean-reid/relay"
INTEGRATION = f"relay/run-{RUN_ID[:8]}/integration"
S = MilestoneState


def milestones(world: Any, count: int) -> None:
    world.records(*(world.milestone(f"m{n}") for n in range(1, count + 1)))


def until(world: Any, name: str, state: MilestoneState) -> None:
    while world.state(name) is not state:
        step = world.step()
        assert isinstance(step, Stepped)
        world.apply(step)


def landed(world: Any, name: str) -> None:
    """Step until `name` is merged and the index pull request is open."""
    until(world, name, S.MERGED)
    step = world.step()
    assert isinstance(step, Stepped)
    assert step.what is Action.INDEX_OPENED
    world.apply(step)


def delete(world: Any, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(world.bare), "update-ref", "-d", f"refs/heads/{branch}"], check=True
    )


def test_a_milestone_pull_request_closed_by_hand_is_refused_before_anything_is_pushed(
    world: Any,
) -> None:
    milestones(world, 2)
    until(world, "m1", S.PUBLISHED)
    world.github.pulls[0]["state"] = "closed"
    before = world.branches()
    with pytest.raises(RefusedError, match="pull request was closed without merging"):
        world.step()
    assert world.branches() == before
    assert world.branches()[INTEGRATION] == world.source


def test_a_milestone_merged_by_hand_is_refused_and_the_branch_is_left_as_it_is(
    world: Any,
) -> None:
    milestones(world, 2)
    until(world, "m2", S.PUBLISHED)
    first, second = (world.store.records[name] for name in ("m1", "m2"))
    world.git("checkout", "--quiet", "--detach", first.merged_head)
    world.git("merge", "--quiet", "--no-ff", "--message", "by hand", second.head)
    theirs = world.git("rev-parse", "HEAD")
    assert theirs != second.merged_head
    world.push(theirs, INTEGRATION)
    before = world.branches()
    with pytest.raises(RefusedError, match="merged by hand"):
        world.step()
    assert world.branches() == before
    assert world.branches()[INTEGRATION] == theirs


def test_an_index_body_edited_to_claim_a_milestone_is_empty_changes_nothing(
    world: Any,
) -> None:
    milestones(world, 2)
    landed(world, "m1")
    spoof = world.github.pulls[1]["body"].replace(
        "`m2`: Add m2, next", "`m2`: Add m2, adds nothing, already in the branch"
    )
    assert spoof != world.github.pulls[1]["body"]
    world.github.pulls[1]["body"] = spoof
    *_, last = world.drive()
    assert last == Published(world.github.pulls[1]["html_url"])
    assert world.state("m2") is S.MERGED
    assert len(world.github.pulls) == 3
    assert "`m2`: Add m2, merged" in world.github.pulls[1]["body"]


def test_the_recorded_index_is_kept_when_another_pull_request_is_open_too(world: Any) -> None:
    milestones(world, 2)
    landed(world, "m1")
    world.github.plant(REPOSITORY, INTEGRATION, "main", "open", world.source)
    *_, last = world.drive()
    assert last == Published(world.github.pulls[1]["html_url"])
    assert world.github.pulls[2]["body"] is None
    assert "`m2`: Add m2, merged" in world.github.pulls[1]["body"]


@pytest.mark.parametrize("count", [1, 2])
def test_an_index_closed_without_merging_is_refused_not_reported_published(
    world: Any, count: int
) -> None:
    milestones(world, count)
    landed(world, "m1")
    world.github.pulls[1]["state"] = "closed"
    with pytest.raises(RefusedError, match="closed without merging"):
        world.drive()
    assert len(world.github.pulls) == 2


def test_a_removed_integration_branch_after_the_last_milestone_ends_from_the_records(
    world: Any,
) -> None:
    milestones(world, 1)
    *_, last = world.drive()
    assert isinstance(last, Published)
    delete(world, INTEGRATION)
    assert world.step() == last
    assert INTEGRATION not in world.branches()


def test_a_removed_integration_branch_with_milestones_left_is_refused(world: Any) -> None:
    milestones(world, 2)
    landed(world, "m1")
    delete(world, INTEGRATION)
    before = world.snapshot()
    with pytest.raises(RefusedError, match="integration branch was removed"):
        world.step()
    assert world.snapshot() == before


def test_a_removed_integration_branch_when_every_milestone_failed_lands_nothing(
    world: Any,
) -> None:
    world.records(world.failed("m1"))
    world.stack = world.stack.model_copy(update={"integration_head": world.source})
    assert world.step() == NothingLanded(("m1",), ())
    assert INTEGRATION not in world.branches()


def test_an_index_body_github_trimmed_and_gave_back_with_crlf_is_not_edited_again(
    world: Any,
) -> None:
    milestones(world, 1)
    landed(world, "m1")
    pull = world.github.pulls[1]
    pull["body"] = pull["body"].rstrip().replace("\n", "\r\n")
    edits = world.patches()
    assert isinstance(world.step(), Published)
    assert world.patches() == edits


def test_a_milestone_the_manifest_does_not_name_pushes_nothing(world: Any) -> None:
    milestones(world, 1)
    world.apply(world.step())
    world.text = LandingText(world.text.summary, ())
    before = world.snapshot()
    with pytest.raises(RefusedError, match="names no milestone"):
        world.step()
    assert world.snapshot() == before
