"""What the loop survives: a store that fails, a record that does not load, a state file that cannot be written."""

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from fake_github import Reply
from held_out_support import submit_held_out
from loop_support import Shop
from question_support import ASK
from slice_support import GOOD, OWNER, SLICE, altered, scripted

import relay_controller.loop_state as loop_state
from relay_controller.local import carry
from relay_controller.loop import run_loop
from relay_controller.main import main
from relay_controller.scripted import Step
from relay_domain.states import RunState, TaskState
from relay_publish.publish import branch_name
from relay_store.local import RUN_RECORD_FILE, LocalStore

CRASH = Step(crash=True)


def beat(shop: Shop) -> int:
    path = shop.root / "loop" / "heartbeat.json"
    return int(json.loads(path.read_text())["cycle"]) if path.exists() else 0


def published(shop: Shop, *run_ids: str) -> Callable[[], bool]:
    return lambda: all(shop.state(r) is RunState.COMPLETED_WITH_PR for r in run_ids)


def state_file(shop: Shop) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((shop.root / "loop" / "state.json").read_text())
    return loaded


def run_until(shop: Shop, done: Callable[[], bool], **options: Any) -> None:
    """One loop process, sleeping between cycles, until `done()`; fails if it exits earlier."""
    beat_file = shop.root / "loop" / "heartbeat.json"
    beat_file.unlink(missing_ok=True)
    assert shop.loop(stop=done, once=False, **options) == 0
    assert done()


def test_a_run_whose_record_is_damaged_is_skipped_with_one_notice_and_the_rest_finish(
    shop: Shop,
) -> None:
    healthy = [shop.submit("one"), shop.submit("two")]
    damaged = shop.submit("three")
    (shop.root / "runs" / damaged / RUN_RECORD_FILE).write_text("{")
    said: list[str] = []
    run_until(shop, published(shop, *healthy), say=said.append)
    notices = [n for n in shop.heard.notices if n.run_id == damaged]
    assert len(notices) == 1
    assert "cannot be read" in notices[0].reason
    assert [n for n in shop.heard.notices if n.run_id in healthy] == []
    assert not any("damaged" in line for line in said)


def test_a_listing_that_fails_for_three_cycles_does_not_stop_the_loop(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("one")
    shop.loop()
    real = LocalStore.runs
    failures = {"left": 3}

    def runs(self: LocalStore, *args: Any, **named: Any) -> Any:
        if failures["left"]:
            failures["left"] -= 1
            raise OSError("ghs_secret the store is down")
        return real(self, *args, **named)

    monkeypatch.setattr(LocalStore, "runs", runs)
    said: list[str] = []
    run_until(shop, published(shop, run), say=said.append)
    assert shop.wall.slept[:3] == [15.0, 15.0, 15.0]
    assert [line for line in said if "could not be listed" in line] == [
        "loop: the runs could not be listed (OSError)"
    ] * 3
    assert not any("ghs_secret" in line for line in said)


class Failing:
    """Makes the loop's state writes raise OSError while `on` is set."""

    def __init__(self, patched: pytest.MonkeyPatch) -> None:
        self.on = False
        self.calls = 0
        real = loop_state.write_atomically

        def write(path: Any, text: str) -> None:
            if self.on:
                self.calls += 1
                raise OSError(28, "No space left on device")
            real(path, text)

        patched.setattr(loop_state, "write_atomically", write)


def test_a_publish_that_finishes_while_the_state_cannot_be_saved_still_completes(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = Failing(monkeypatch)
    run = shop.submit("one")
    shop.loop()
    cutover = state_file(shop)["cutover_at"]
    failing.on = True
    shop.github.deny.append(Reply(403, "API rate limit exceeded", {"Retry-After": "120"}))
    said: list[str] = []
    run_until(shop, published(shop, run), say=said.append)
    assert failing.calls >= 2
    assert len([line for line in said if "was not saved" in line]) == 1
    assert state_file(shop)["cutover_at"] == cutover
    assert [pull["branch"] for pull in shop.pulls()] == [branch_name(run)]


def test_a_step_that_fails_while_the_state_cannot_be_saved_backs_off_in_memory_and_catches_up(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = Failing(monkeypatch)
    shop.loop()
    broken = submit_held_out(shop.repo, shop.records)
    good = shop.submit("one")
    failing.on = True
    said: list[str] = []

    def stop() -> bool:
        if beat(shop) == 3 and failing.on:
            failing.on = False
        return beat(shop) >= 4

    shop.loop(stop=stop, once=False, scripted=False, say=said.append)
    assert [n.count for n in shop.heard.notices if n.run_id == broken] == [1]
    assert len([line for line in said if "was not saved" in line]) == 1
    held = state_file(shop)["runs"][broken]["step"]
    assert held["count"] == 1
    assert shop.state(broken) is RunState.QUEUED
    assert shop.state(good) is not RunState.QUEUED


def test_a_first_start_that_cannot_write_its_state_refuses(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    Failing(monkeypatch).on = True
    shop.submit("one")
    with pytest.raises(OSError, match="No space"):
        shop.loop()
    assert not (shop.root / "loop" / "state.json").exists()


def test_a_clock_behind_a_run_already_publishing_still_leaves_that_run_alone(shop: Shop) -> None:
    old = shop.submit("old")
    ahead = shop.wall() + timedelta(hours=1)
    carry(shop.records, shop.records, shop.backend.scratch, old, scripted(), lambda: ahead)
    assert shop.state(old) is RunState.PUBLISHING
    latest = max(e.at for e in shop.events(old) if e.new_state == "publishing")
    assert latest == ahead

    shop.cycles(10)
    cutover = state_file(shop)["cutover_at"]
    assert cutover == (latest + timedelta(microseconds=1)).isoformat().replace("+00:00", "Z")
    assert shop.records.publish_request(old) is None
    assert shop.pulls() == []

    new = shop.submit("new")
    shop.wall.jump(timedelta(hours=2))
    shop.until(published(shop, new))
    assert shop.records.publish_request(old) is None
    assert state_file(shop)["cutover_at"] == cutover


def test_an_answered_question_ends_the_wait_for_a_sibling_task_that_is_backing_off(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("mixed", lambda m: m["execution"].update(deadline_hours=720))
    shop.script = altered(api=(ASK, *GOOD.tasks["api"]), cli=(CRASH,) * 12)
    calls: list[str] = []
    real = carry

    def spy(records: Any, inputs: Any, scratch: Any, run_id: str, *rest: Any, **named: Any) -> Any:
        calls.append(run_id)
        return real(records, inputs, scratch, run_id, *rest, **named)

    monkeypatch.setattr("relay_controller.loop.carry", spy)
    for _ in range(8):
        shop.loop()
        shop.wall.jump(timedelta(hours=2))
    states = {t.task_id: t.state for t in shop.records.tasks(run)}
    assert states["api"] is TaskState.BLOCKED
    (cli,) = [t for t in shop.records.tasks(run) if t.task_id == "cli"]
    assert cli.state is TaskState.READY
    shop.wall.jump(timedelta(minutes=1))
    answered = {"done": False}
    at_answer: list[int] = []

    def stop() -> bool:
        cycle = beat(shop)
        if cycle == 2 and not answered["done"]:
            answered["done"] = True
            (question,) = [q for q in shop.records.questions(run) if q.pending]
            shop.records.answer_question(question, "The check", OWNER, shop.wall())
            at_answer.append(len(calls))
        return cycle >= 3

    shop.loop(stop=stop, once=False)
    assert len(calls) - at_answer[0] == 1
    api = {t.task_id: t for t in shop.records.tasks(run)}["api"]
    assert api.state is not TaskState.BLOCKED


def test_an_interval_of_zero_or_less_is_refused(shop: Shop) -> None:
    for value in ("0", "-1", "nan"):
        with pytest.raises(SystemExit) as raised:
            main(["loop", "--script", str(SLICE / "script.json"), f"--interval={value}"])
        assert raised.value.code == 2
    with pytest.raises(Exception, match="more than zero seconds"):
        run_loop(
            shop.backend,
            shop.worker,
            publisher=shop.publisher,
            clock=shop.wall,
            sleep=shop.wall.sleep,
            notifier=shop.heard,
            stop=lambda: True,
            interval=0,
        )
