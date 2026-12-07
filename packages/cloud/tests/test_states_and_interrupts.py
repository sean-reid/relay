import json
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from relay_cloud import plans, screen, states, tofu
from relay_cloud.errors import CloudError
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


def test_the_screen_names_what_an_earlier_run_left_half_made() -> None:
    plan = plans.summarize({"resource_changes": []})
    text = screen.render(
        screen.Facts(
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
            finish=["aws_sns_topic.owner"],
        )
    )
    assert "  Finish: aws_sns_topic.owner, which an earlier run left half made." in text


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


def test_every_sentence_of_the_apply_message_is_one_the_command_keeps() -> None:
    text = tofu.WAIT_FOR_APPLY
    assert "not safe" in text
    assert "15 minutes" in text
    assert "Press Ctrl-C again to stop it now" in text
    assert "half made" in text
