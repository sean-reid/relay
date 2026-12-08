"""Publishing through the loop: the cutover, the policy, crashes, and the failures GitHub can give."""

import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_github import Reply
from idle_support import Exit
from loop_support import Shop
from slice_support import OWNER, scripted

import relay_publish.publish as publish_module
from relay_controller.autopublish import AUTOMATIC
from relay_controller.control import Wishes
from relay_controller.idling import IDLE
from relay_controller.local import carry
from relay_domain.control import Wanted
from relay_domain.events import ActorKind
from relay_domain.lifecycle import Why
from relay_domain.publishing import PublishRequest
from relay_domain.states import RunState
from relay_publish.github_app import AppSession, GitHubApp
from relay_publish.publish import branch_name
from relay_store.local import LocalStore

AMBIENT = "ambient@example.invalid"
PLACEHOLDER = "relay@localhost.invalid"


def on_request(run: dict[str, Any]) -> None:
    run["policy"]["publication"] = "on_request"


def done(shop: Shop, *run_ids: str) -> Callable[[], bool]:
    return lambda: all(shop.state(run_id) is RunState.COMPLETED_WITH_PR for run_id in run_ids)


def carried_to_publishing(shop: Shop, run_id: str) -> None:
    carry(shop.records, shop.records, shop.backend.scratch, run_id, scripted(), shop.wall)
    assert shop.state(run_id) is RunState.PUBLISHING


def request_of(shop: Shop, run_id: str) -> PublishRequest:
    request = shop.records.publish_request(run_id)
    assert request is not None
    return request


def state_file(shop: Shop) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((shop.root / "loop" / "state.json").read_text())
    return loaded


def completions(shop: Shop, run_id: str) -> list[Any]:
    return [e for e in shop.events(run_id) if e.new_state == RunState.COMPLETED_WITH_PR.value]


def mentions(shop: Shop, run_id: str) -> int:
    """How many requests GitHub has had about the run's branch."""
    branch = branch_name(run_id)

    def head(seen: Any) -> str:
        if seen.body:
            return str(seen.body.get("head", ""))
        query = parse_qs(urlsplit(seen.path).query)
        return str(query.get("head", [""])[0]).removeprefix("OWNER:")

    return sum(head(seen) == branch for seen in shop.github.requests)


def test_only_runs_that_reach_publishing_after_the_first_start_are_published(shop: Shop) -> None:
    old = shop.submit("old")
    carried_to_publishing(shop, old)
    shop.wall.jump(timedelta(minutes=1))
    shop.loop()
    cutover = state_file(shop)["cutover_at"]
    assert cutover == "2026-11-25T13:01:00Z"

    new = shop.submit("new")
    shop.wall.jump(timedelta(minutes=1))
    shop.until(done(shop, new))
    shop.cycles(10)
    assert shop.records.publish_request(old) is None
    assert shop.state(old) is RunState.PUBLISHING
    assert [pull["branch"] for pull in shop.pulls()] == [branch_name(new)]
    assert state_file(shop)["cutover_at"] == cutover

    asked = request_of(shop, new)
    assert (asked.requested_by.kind, asked.requested_by.id) == (ActorKind.CONTROLLER, "automatic")
    assert asked.requested_by == AUTOMATIC
    (finished,) = completions(shop, new)
    assert finished.actor == AUTOMATIC
    assert "the controller published it" in finished.rationale

    shop.records.request_publish(shop.records.run(old), OWNER, shop.wall())
    shop.until(done(shop, old))
    assert sorted(pull["branch"] for pull in shop.pulls()) == sorted(
        [branch_name(old), branch_name(new)]
    )
    (finished,) = completions(shop, old)
    assert finished.actor == OWNER
    assert "the owner requested it" in finished.rationale
    assert state_file(shop)["cutover_at"] == cutover


def test_an_on_request_run_waits_in_publishing_until_the_owner_asks(shop: Shop) -> None:
    run = shop.submit("asks first", on_request)
    shop.until(lambda: shop.state(run) is RunState.PUBLISHING)
    shop.cycles(10)
    assert shop.records.publish_request(run) is None
    assert shop.pulls() == []
    assert shop.github.requests == []

    shop.records.request_publish(shop.records.run(run), OWNER, shop.wall())
    shop.until(done(shop, run))
    assert [pull["branch"] for pull in shop.pulls()] == [branch_name(run)]


class Crash:
    """Raises a stop signal once, right after the real call the loop made."""

    def __init__(self, patched: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        self.armed = True
        real = getattr(owner, name)

        def crash_after(*args: Any, **named: Any) -> Any:
            result = real(*args, **named)
            if self.armed:
                self.armed = False
                raise KeyboardInterrupt
            return result

        patched.setattr(owner, name, crash_after)


POINTS = {
    "the request is filed": (LocalStore, "request_publish"),
    "the branch is pushed": (publish_module, "_push"),
    "the pull request is opened": (GitHubApp, "open"),
}


@pytest.mark.parametrize("point", POINTS)
def test_a_loop_killed_at_each_point_of_publishing_publishes_exactly_once(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    run = shop.submit("once")
    crash = Crash(monkeypatch, *POINTS[point])
    with pytest.raises(KeyboardInterrupt):
        shop.until(done(shop, run))
    assert not crash.armed
    assert shop.state(run) is RunState.PUBLISHING
    filed = request_of(shop, run)

    shop.until(done(shop, run))
    shop.cycles(3)
    assert request_of(shop, run) == filed
    (pull,) = shop.pulls()
    candidate = shop.records.candidate(run)
    assert candidate is not None
    assert pull["head"]["sha"] == candidate.head
    assert shop.pushed(run) == candidate.head
    assert len(completions(shop, run)) == 1
    assert pull["html_url"] in completions(shop, run)[0].evidence


def test_every_commit_relay_pushed_is_by_the_placeholder_whatever_the_ambient_identity(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("ambient", at=datetime.now(UTC))
    environment = {
        "GIT_AUTHOR_NAME": "Someone Else",
        "GIT_AUTHOR_EMAIL": AMBIENT,
        "GIT_COMMITTER_NAME": "Someone Else",
        "GIT_COMMITTER_EMAIL": AMBIENT,
    }
    command = [
        sys.executable,
        "-c",
        "import sys; from relay_controller.main import main; sys.exit(main())",
        "loop",
        "--script",
        str(shop.script_path),
        "--store",
        str(shop.root),
        "--remote",
        str(shop.remote),
        "--once",
    ]
    for _ in range(8):
        finished = subprocess.run(
            command, env={**os.environ, **environment}, capture_output=True, text=True, check=False
        )
        assert finished.returncode == 0, finished.stderr
        if shop.state(run) is RunState.COMPLETED_WITH_PR:
            break
    assert shop.state(run) is RunState.COMPLETED_WITH_PR

    branch = branch_name(run)
    made = subprocess.run(
        ["git", "-C", str(shop.remote), "log", "--format=%ae %ce", f"main..{branch}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")
    lines = [line for line in made if line]
    assert len(lines) >= 4
    assert set(lines) == {f"{PLACEHOLDER} {PLACEHOLDER}"}
    assert (
        AMBIENT
        not in subprocess.run(
            ["git", "-C", str(shop.remote), "log", "--all", "--format=%ae%ce%an%cn"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )


def test_a_rate_limited_pull_request_waits_out_retry_after_and_other_runs_go_on(
    shop: Shop,
) -> None:
    limited = shop.submit("limited")
    shop.github.deny.append(Reply(403, "API rate limit exceeded", {"Retry-After": "900"}))
    shop.until(lambda: request_of_or_none(shop, limited) is not None, limit=10)
    shop.until(lambda: request_of(shop, limited).problem is not None, limit=5)
    problem = request_of(shop, limited).problem
    assert problem is not None
    assert "try again in about 15 minutes" in problem
    failed_at = shop.wall()
    held = state_file(shop)["runs"][limited]["publish"]
    assert datetime.fromisoformat(held["not_before"]) - failed_at == timedelta(seconds=900)
    asked = mentions(shop, limited)

    other = shop.submit("other")
    shop.until(done(shop, other))
    shop.cycles(3)
    assert mentions(shop, limited) == asked
    assert shop.state(limited) is RunState.PUBLISHING

    due = failed_at + timedelta(seconds=900)
    shop.wall.now = due - timedelta(seconds=20)
    shop.cycles(2)
    assert shop.wall() < due
    assert mentions(shop, limited) == asked
    shop.wall.now = due + timedelta(seconds=1)
    shop.until(done(shop, limited), limit=3)
    assert state_file(shop)["runs"] == {}
    assert [pull["branch"] for pull in shop.pulls(limited)] == [branch_name(limited)]


def request_of_or_none(shop: Shop, run_id: str) -> PublishRequest | None:
    found: PublishRequest | None = shop.records.publish_request(run_id)
    return found


def test_an_unreachable_github_backs_off_from_thirty_seconds_to_an_hour_and_one_success_resets(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("far")
    working = shop.github.url
    monkeypatch.setenv("RELAY_GITHUB_API", "http://127.0.0.1:1")
    shop.until(lambda: shop.state(run) is RunState.PUBLISHING)
    waits: list[float] = []
    for _ in range(9):
        shop.until(failed(shop, run, len(waits) + 1), limit=5)
        held = state_file(shop)["runs"][run]["publish"]
        waits.append((datetime.fromisoformat(held["not_before"]) - shop.wall()).total_seconds())
        shop.cycles(2)
        assert failures(shop, run) == len(waits)
        shop.wall.now = datetime.fromisoformat(held["not_before"])
    assert waits == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert [notice.count for notice in shop.heard.notices] == [3, 6]
    problem = request_of(shop, run).problem
    assert problem is not None
    assert "could not be reached" in problem

    monkeypatch.setenv("RELAY_GITHUB_API", working)
    shop.publisher.close()
    shop.until(done(shop, run), limit=3)
    assert state_file(shop)["runs"] == {}


def failed(shop: Shop, run_id: str, count: int) -> Callable[[], bool]:
    return lambda: failures(shop, run_id) >= count


def failures(shop: Shop, run_id: str) -> int:
    held = state_file(shop)["runs"].get(run_id, {}).get("publish")
    return 0 if held is None else int(held["count"])


def lookups(shop: Shop) -> int:
    return sum(seen.path.endswith("/installation") for seen in shop.github.requests)


Step = tuple[Callable[[], bool], Callable[[], None]]


def cycle_of(shop: Shop) -> int:
    beat = shop.root / "loop" / "heartbeat.json"
    return int(json.loads(beat.read_text())["cycle"]) if beat.exists() else 0


def running(shop: Shop, *steps: Step, cycles: int = 150) -> None:
    """One loop that is never restarted: each step's action runs once its condition holds.
    A step that never comes fails after `cycles` cycles."""
    pending = list(steps)
    (shop.root / "loop" / "heartbeat.json").unlink(missing_ok=True)

    def stop() -> bool:
        while pending and pending[0][0]():
            pending.pop(0)[1]()
        return not pending or cycle_of(shop) > cycles

    assert shop.loop(stop=stop, once=False) == 0
    assert not pending, f"{len(pending)} steps did not come within {cycles} cycles"


def three_cycles_on(shop: Shop) -> tuple[Callable[[], None], Callable[[], bool]]:
    """A marker to call when time is moved, and a condition that holds three cycles after it."""
    mark = [0]

    def set_mark() -> None:
        mark[0] = cycle_of(shop)

    return set_mark, lambda: cycle_of(shop) >= mark[0] + 3


def test_a_publish_that_cannot_heal_is_tried_hourly_and_told_of_once(shop: Shop) -> None:
    stuck = shop.submit("stuck")
    shop.github.installed.clear()
    others: list[str] = []
    steps: list[Step] = []

    def told_once() -> None:
        assert request_of(shop, stuck).problem is not None
        assert [(n.run_id, n.count) for n in shop.heard.notices] == [(stuck, 1)]
        held = state_file(shop)["runs"][stuck]["publish"]
        assert held["stuck"] is True
        assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(hours=1)
        others.append(shop.submit("other"))

    steps.append((failed(shop, stuck, 1), told_once))
    mark, later = three_cycles_on(shop)

    def other_failed() -> None:
        assert failures(shop, others[0]) == 1
        held = state_file(shop)["runs"][stuck]["publish"]
        wait = datetime.fromisoformat(held["not_before"]) - shop.wall()
        shop.wall.jump(wait - timedelta(minutes=1))
        mark()

    def not_yet() -> None:
        assert (failures(shop, stuck), lookups(shop)) == (1, 2)
        shop.wall.jump(timedelta(hours=1, minutes=1))

    steps.append((lambda: bool(others) and failed(shop, others[0], 1)(), other_failed))
    steps.append((later, not_yet))
    for attempt in (2, 3):

        def hourly() -> None:
            assert [n.run_id for n in shop.heard.notices].count(stuck) == 1
            shop.wall.jump(timedelta(hours=1, minutes=1))

        steps.append((failed(shop, stuck, attempt), hourly))

    def heal() -> None:
        assert [n.run_id for n in shop.heard.notices].count(stuck) == 1
        assert lookups(shop) == failures(shop, stuck) + failures(shop, others[0])
        shop.github.installed.add("OWNER/REPO")
        shop.wall.jump(timedelta(hours=1, minutes=1))

    steps.append((failed(shop, stuck, 4), heal))
    steps.append((lambda: done(shop, stuck, others[0])(), lambda: None))
    running(shop, *steps)
    assert [n.run_id for n in shop.heard.notices].count(stuck) == 1


def test_a_wait_that_is_not_stuck_survives_a_restart(shop: Shop) -> None:
    run = shop.submit("unknown")
    _refuse_pushes(shop, "error: the hook could not reach its database")
    shop.until(failed(shop, run, 1))
    held = state_file(shop)["runs"][run]["publish"]
    assert held["stuck"] is False
    seen = lookups(shop)
    for _ in range(3):
        shop.wall.jump(timedelta(seconds=5))
        shop.loop()
    assert (failures(shop, run), lookups(shop)) == (1, seen)
    assert state_file(shop)["runs"][run]["publish"]["not_before"] == held["not_before"]


def test_a_machine_with_one_stuck_run_tries_it_once_and_parks(shop: Shop) -> None:
    stuck = shop.submit("stuck")
    shop.github.installed.clear()
    shop.until(failed(shop, stuck, 1))
    seen = lookups(shop)
    exit_ = Exit(shop)
    assert exit_.loop() == IDLE
    assert (failures(shop, stuck), lookups(shop)) == (2, seen + 1)
    (left,) = exit_.left
    held = state_file(shop)["runs"][stuck]["publish"]
    assert left.wake_at == datetime.fromisoformat(held["not_before"])
    assert [(each.run_id, each.why) for each in left.parked] == [(stuck, Why.BACKOFF)]
    assert [n.run_id for n in shop.heard.notices] == [stuck]


def test_a_stuck_publish_is_tried_at_once_after_a_restart_and_the_owner_is_not_told_again(
    shop: Shop,
) -> None:
    stuck = shop.submit("stuck")
    shop.github.installed.clear()
    shop.until(failed(shop, stuck, 1))
    held = state_file(shop)["runs"][stuck]["publish"]
    assert (held["count"], held["stuck"]) == (1, True)
    assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(hours=1)
    assert [n.run_id for n in shop.heard.notices] == [stuck]

    shop.wall.jump(timedelta(minutes=5))
    shop.loop()
    held = state_file(shop)["runs"][stuck]["publish"]
    assert (held["count"], held["stuck"]) == (2, True)
    assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(hours=1)
    assert [n.run_id for n in shop.heard.notices] == [stuck]

    shop.github.installed.add("OWNER/REPO")
    shop.wall.jump(timedelta(minutes=5))
    shop.loop()
    assert done(shop, stuck)()
    assert [n.run_id for n in shop.heard.notices] == [stuck]
    assert state_file(shop)["runs"] == {}


TOO_LONG = Reply(
    422,
    "Validation Failed",
    errors=[
        {
            "resource": "Issue",
            "code": "custom",
            "field": "body",
            "message": "body is too long (maximum is 65536 characters)",
        }
    ],
)


def head_unseen(code: str) -> Reply:
    entry = {"resource": "PullRequest", "code": code, "field": "head"}
    return Reply(422, "Validation Failed", errors=[entry])


def test_a_422_that_waiting_cannot_heal_is_stuck_and_the_owner_can_publish_again(
    shop: Shop,
) -> None:
    run = shop.submit("too long")
    shop.github.deny.append(TOO_LONG)
    shop.until(failed(shop, run, 1))
    problem = request_of(shop, run).problem
    assert problem is not None
    assert problem.startswith(
        "GitHub refused to open the pull request (422): body is too long (maximum is 65536"
    )
    assert "local path" not in problem
    held = state_file(shop)["runs"][run]["publish"]
    assert held["stuck"] is True
    assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(hours=1)
    assert [(n.run_id, n.count) for n in shop.heard.notices] == [(run, 1)]

    candidate = shop.records.candidate(run)
    assert candidate is not None
    assert shop.pushed(run) == candidate.head
    assert shop.pulls(run) == []

    shop.wall.jump(timedelta(minutes=1))
    shop.records.request_publish(shop.records.run(run), OWNER, shop.wall())
    shop.until(done(shop, run), limit=3)
    assert [pull["branch"] for pull in shop.pulls(run)] == [branch_name(run)]
    assert shop.pushed(run) == candidate.head
    assert state_file(shop)["runs"] == {}


@pytest.mark.parametrize("code", ["invalid", "missing_field"])
def test_a_422_for_a_head_github_has_not_seen_yet_is_retried_with_backoff(
    shop: Shop, code: str
) -> None:
    run = shop.submit("too early")
    shop.github.deny.append(head_unseen(code))
    shop.until(failed(shop, run, 1))
    held = state_file(shop)["runs"][run]["publish"]
    assert held["stuck"] is False
    assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(seconds=30)
    shop.wall.jump(timedelta(seconds=31))
    shop.until(done(shop, run), limit=3)
    assert len(shop.pulls(run)) == 1


def test_a_missing_app_configuration_is_recorded_once_and_stops_nothing_else(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("unconfigured")
    monkeypatch.delenv("RELAY_GITHUB_APP_ID")
    shop.until(failed(shop, run, 1))
    problem = request_of(shop, run).problem
    assert problem is not None
    assert "RELAY_GITHUB_APP_ID" in problem
    assert "--as" not in problem
    assert shop.github.requests == []
    assert [(n.run_id, n.count) for n in shop.heard.notices] == [(run, 1)]


def test_a_pull_request_opened_as_the_owner_cancels_is_told_to_the_owner(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = shop.submit("cancelled while opening")
    carried_to_publishing(shop, run_id)
    shop.records.request_publish(shop.records.run(run_id), OWNER, shop.wall())
    real = AppSession.open

    def cancelled_first(self: AppSession, *args: Any) -> str:
        shop.backend.control.request(run_id, Wanted.CANCELLED, OWNER, shop.wall())
        Wishes(
            shop.backend.records,
            shop.backend.inputs,
            shop.backend.control,
            shop.backend.evidence,
            shop.heard,
            shop.wall,
        ).settle(run_id)
        return real(self, *args)

    monkeypatch.setattr(AppSession, "open", cancelled_first)
    shop.loop()
    assert shop.state(run_id) is RunState.CANCELLED
    [pull] = shop.pulls(run_id)
    [told] = [notice for notice in shop.heard.notices if notice.run_id == run_id]
    assert pull["html_url"] in told.reason
    assert "close it" in told.reason


def _refuse_pushes(shop: Shop, printing: str) -> None:
    hook = shop.remote / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\ncat >&2 <<'TEXT'\n{printing}\nTEXT\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


def test_a_push_github_refuses_for_good_is_told_once_and_tried_hourly(shop: Shop) -> None:
    run = shop.submit("refused")
    _refuse_pushes(
        shop,
        "error: GH013: Repository rule violations found for refs/heads/x.\n"
        "- GITHUB PUSH PROTECTION\n- Push cannot contain secrets",
    )
    mark, later = three_cycles_on(shop)
    seen: list[int] = []

    def first() -> None:
        problem = request_of(shop, run).problem
        assert problem is not None
        assert problem.startswith("GitHub's push protection found a secret")
        assert "GH013" not in problem
        held = state_file(shop)["runs"][run]["publish"]
        assert held["stuck"] is True
        assert [(n.run_id, n.count) for n in shop.heard.notices] == [(run, 1)]
        assert shop.pushed(run) is None
        seen.append(lookups(shop))
        shop.wall.jump(timedelta(minutes=50))
        mark()

    def waited() -> None:
        assert (failures(shop, run), lookups(shop)) == (1, seen[0])
        shop.wall.jump(timedelta(minutes=20))

    running(
        shop, (failed(shop, run, 1), first), (later, waited), (failed(shop, run, 2), lambda: None)
    )
    assert [n.run_id for n in shop.heard.notices] == [run]


def test_a_push_that_fails_in_a_way_nobody_recognises_is_retried_in_thirty_seconds(
    shop: Shop,
) -> None:
    run = shop.submit("unknown")
    _refuse_pushes(shop, "error: the hook could not reach its database")
    shop.until(failed(shop, run, 1))
    held = state_file(shop)["runs"][run]["publish"]
    assert held["stuck"] is False
    assert datetime.fromisoformat(held["not_before"]) - shop.wall() == timedelta(seconds=30)


def test_the_owner_can_fix_the_cause_and_the_run_publishes(shop: Shop) -> None:
    run = shop.submit("fixed")
    _refuse_pushes(shop, "Write access to repository not granted.")
    shop.until(failed(shop, run, 1))
    assert state_file(shop)["runs"][run]["publish"]["stuck"] is True
    (shop.remote / "hooks" / "pre-receive").unlink()
    shop.wall.jump(timedelta(hours=1, minutes=1))
    shop.loop()
    assert done(shop, run)()
    assert shop.pulls(run)
