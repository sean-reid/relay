import json
import os
import signal
import sys
import time

import pytest

from relay_cloud import plans, prompts, screen, signals, states
from relay_cloud.errors import CloudError, Terminated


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


def test_a_tainted_resource_in_the_module_keeps_its_address_and_is_named_as_plans_name_it() -> None:
    text = _state(
        _resource("aws_sns_topic", "owner", {"status": "tainted"}, module="module.relay"),
        _resource("aws_thing", "b", {"status": "tainted"}, module="module.m"),
    )
    assert states.tainted(text) == ["module.m.aws_thing.b", "module.relay.aws_sns_topic.owner"]
    assert states.tainted_names(text) == ["aws_sns_topic.owner", "module.m.aws_thing.b"]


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
