import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from relay_cloud import plans, prompts, screen, signals, states, tofu
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.tofu import Tofu


def _state(*resources: dict[str, object]) -> str:
    return json.dumps({"resources": list(resources)})


def _resource(
    kind: str, name: str, *instances: dict[str, object], **more: object
) -> dict[str, object]:
    return {"mode": "managed", "type": kind, "name": name, "instances": list(instances), **more}


def test_tainted_resources_are_found_by_address() -> None:
    text = _state(
        _resource("aws_sns_topic", "owner", {"status": "tainted"}),
        _resource(
            "aws_s3_bucket",
            "data",
            {"index_key": "inputs", "status": "tainted"},
            {"index_key": "reports"},
        ),
        _resource("aws_route_table", "a", {"index_key": 0, "status": "tainted"}),
        _resource("aws_thing", "b", {"status": "tainted"}, module="module.m"),
        {"mode": "data", "type": "aws_x", "name": "y", "instances": [{"status": "tainted"}]},
    )
    assert states.tainted(text) == [
        "aws_route_table.a[0]",
        'aws_s3_bucket.data["inputs"]',
        "aws_sns_topic.owner",
        "module.m.aws_thing.b",
    ]
    assert states.tainted(_state(_resource("aws_sns_topic", "owner", {}))) == []


def test_the_copy_planned_on_has_no_taint_and_nothing_else_changed() -> None:
    text = _state(
        _resource("aws_sns_topic", "owner", {"status": "tainted", "attributes": {"id": "x"}})
    )
    plain = json.loads(states.untainted(text))
    assert plain["resources"][0]["instances"] == [{"attributes": {"id": "x"}}]


def test_an_object_a_stopped_replace_left_aside_is_not_something_it_finishes() -> None:
    text = _state(_resource("aws_acm_certificate", "dashboard", {"deposed": "abc"}))
    with pytest.raises(CloudError, match="stopped replace left aside"):
        states.tainted(text)
    with pytest.raises(CloudError, match="not something I can read"):
        states.tainted("not json")


def _facts(plan: plans.Plan, finish: list[str]) -> screen.Facts:
    return screen.Facts(
        account="123456789012",
        region="us-west-2",
        profile="p",
        caller="arn",
        prefix="relay",
        email="o@example.com",
        month_limit="5",
        state_bucket="b",
        bucket_plan=None,
        plan=plan,
        dashboard_files=0,
        user_missing=False,
        finish=finish,
    )


def test_the_screen_says_which_half_made_resources_finish_and_which_are_kept() -> None:
    create = {
        "address": "aws_lambda_alias.api_live",
        "type": "aws_lambda_alias",
        "mode": "managed",
        "change": {"actions": ["create"]},
    }
    text = screen.render(
        _facts(
            plans.summarize({"resource_changes": [create]}),
            ["aws_lambda_alias.api_live", "aws_sns_topic.owner"],
        )
    )
    assert "  Finish: aws_lambda_alias.api_live, which an earlier run left half made." in text
    assert (
        "  Kept as it is: aws_sns_topic.owner, which an earlier run left half made. Nothing is "
        "done to it in AWS; only the mark that it was left half made is cleared." in text
    )


def test_an_index_key_with_a_quote_is_escaped_in_its_address() -> None:
    text = _state(_resource("aws_s3_bucket", "data", {"index_key": 'a"b\\c', "status": "tainted"}))
    assert states.tainted(text) == ['aws_s3_bucket.data["a\\"b\\\\c"]']


FAKE_TOFU = """#!/bin/bash
trap 'echo int >> "$RELAY_FAKE_LOG"' INT
echo started
for i in $(seq 1 30); do sleep 0.1; done
echo finished
"""


def _fake_run(tmp_path: Path, interrupts: int, *, safe: bool) -> tuple[list[str], list[str], bool]:
    tool = tmp_path / "bin"
    tool.mkdir()
    (tool / "tofu").write_text(FAKE_TOFU)
    (tool / "tofu").chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    said: list[str] = []
    runner = Tofu(
        tmp_path,
        tmp_path,
        {"PATH": f"{tool}:/usr/bin:/bin", "RELAY_FAKE_LOG": str(log)},
        said.append,
    )

    def interrupt() -> None:
        for _ in range(interrupts):
            time.sleep(0.4)
            os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    stopped = False
    try:
        runner._run(["apply"], what="applying", seconds=60, safe_to_stop=safe)
    except KeyboardInterrupt:
        stopped = True
    return said, log.read_text().split(), stopped


def test_the_first_ctrl_c_during_an_apply_does_not_reach_tofu_and_the_apply_finishes(
    tmp_path: Path,
) -> None:
    said, signals, stopped = _fake_run(tmp_path, 1, safe=False)
    assert stopped
    assert signals == []
    assert said == [tofu.WAIT_FOR_APPLY]


def test_the_second_ctrl_c_stops_the_apply_and_the_third_forces_it(tmp_path: Path) -> None:
    said, signals, _ = _fake_run(tmp_path, 2, safe=False)
    assert signals == ["int"]
    assert said == [tofu.WAIT_FOR_APPLY, tofu.STOP_APPLY]
    (tmp_path / "third").mkdir()
    said, signals, _ = _fake_run(tmp_path / "third", 3, safe=False)
    assert signals == ["int", "int"]
    assert said[-1] == tofu.FORCING


def test_a_plan_or_init_stops_on_the_first_ctrl_c(tmp_path: Path) -> None:
    said, signals, stopped = _fake_run(tmp_path, 1, safe=True)
    assert stopped
    assert signals == ["int"]
    assert said == [tofu.STOP_STEP]


def _wait_for(path: Path, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def _signalled_run(
    tmp_path: Path, number: int, *, safe: bool
) -> tuple[list[str], list[str], int | None]:
    tool = tmp_path / "bin"
    tool.mkdir()
    (tool / "tofu").write_text(FAKE_TOFU)
    (tool / "tofu").chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    said: list[str] = []
    runner = Tofu(
        tmp_path,
        tmp_path,
        {"PATH": f"{tool}:/usr/bin:/bin", "RELAY_FAKE_LOG": str(log)},
        said.append,
    )
    threading.Timer(0.5, os.kill, [os.getpid(), number]).start()
    before = signal.getsignal(number)
    caught: int | None = None
    try:
        runner._run(["apply"], what="applying", seconds=60, safe_to_stop=safe)
    except Terminated as stop:
        caught = stop.signum
    assert signal.getsignal(number) == before
    return said, log.read_text().split(), caught


@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGTERM])
def test_a_closed_terminal_or_sigterm_during_an_apply_is_held_until_it_finishes(
    tmp_path: Path, number: signal.Signals
) -> None:
    said, signals, caught = _signalled_run(tmp_path, number, safe=False)
    assert caught == number
    assert signals == []
    assert len(said) == 1
    assert "letting it finish and save its state first" in said[0]


@pytest.mark.parametrize("number", [signal.SIGHUP, signal.SIGTERM])
def test_a_closed_terminal_or_sigterm_during_a_plan_stops_the_step_once(
    tmp_path: Path, number: signal.Signals
) -> None:
    said, signals, caught = _signalled_run(tmp_path, number, safe=True)
    assert caught == number
    assert signals == ["int"]
    assert "This step changes nothing in AWS" in said[0]


def test_a_hangup_is_not_a_ctrl_c_so_a_later_ctrl_c_is_still_the_first(tmp_path: Path) -> None:
    tool = tmp_path / "bin"
    tool.mkdir()
    (tool / "tofu").write_text(FAKE_TOFU)
    (tool / "tofu").chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    said: list[str] = []
    runner = Tofu(
        tmp_path,
        tmp_path,
        {"PATH": f"{tool}:/usr/bin:/bin", "RELAY_FAKE_LOG": str(log)},
        said.append,
    )
    threading.Timer(0.4, os.kill, [os.getpid(), signal.SIGHUP]).start()
    threading.Timer(0.9, os.kill, [os.getpid(), signal.SIGINT]).start()
    with pytest.raises(Terminated):
        runner._run(["apply"], what="applying", seconds=60, safe_to_stop=False)
    assert log.read_text().split() == []
    assert said[-1] == tofu.WAIT_FOR_APPLY


def test_writing_to_a_terminal_that_is_gone_does_not_end_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone(*_: object, **__: object) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    monkeypatch.setattr("builtins.print", gone)
    prompts.say("anything")
    prompts.warn("anything")
    assert sys.stdout.name == os.devnull
    assert sys.stderr.name == os.devnull


def test_the_handlers_are_put_back_after_the_run_that_installed_them() -> None:
    before = {n: signal.getsignal(n) for n in (signal.SIGHUP, signal.SIGTERM)}

    def terminate() -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(1)

    with signals.ending_on_hangup(), pytest.raises(Terminated):
        terminate()
    assert {n: signal.getsignal(n) for n in before} == before
