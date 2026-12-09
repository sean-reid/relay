"""`relay-cloud module` beside another run of it or of `up`, or after one that died: one of them gets
the account, and the advice the other prints works. Each test starts from an empty account."""

from pathlib import Path

import pytest
from module_run import ARGS, BUCKET, block_of, record_of, relay_parameters

from aws_sandbox import Sandbox, make_sandbox
from relay_cloud import module_record, provider_key
from stand_in_world import (
    Moto,
    Terminal,
    objects,
    require_programs,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu


def another_machine(moto: Moto, tmp_path: Path) -> Sandbox:
    """The same account from a second computer: its own home, and its own access key."""
    key = moto.client("iam").create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path / "second", moto.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    return sandbox


def test_two_runs_side_by_side_leave_one_record_and_both_print_the_same_block(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    first = Terminal(sandbox, ARGS, command="module")
    second = Terminal(another_machine(moto, tmp_path), ARGS, command="module")
    first.wait_for("Type yes to go ahead")
    second.wait_for("Type yes to go ahead")
    first.send("yes")
    one = first.finish()
    second.send("yes")
    two = second.finish()
    assert one.code == 0, one.output[-2000:]
    assert two.code == 0, two.output[-2000:]
    assert "recorded its answers while you were reading" in two.output
    assert block_of(two) == block_of(one)
    assert relay_parameters(moto) == [(provider_key.PARAMETER, "SecureString")]


def test_a_module_run_that_finishes_first_stops_an_up_that_was_waiting_for_its_yes(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    stack = Terminal(sandbox, ARGS, command="module")
    waiting = Terminal(another_machine(moto, tmp_path), ARGS)
    stack.wait_for("Type yes to go ahead")
    waiting.wait_for("Type yes to go ahead")
    stack.send("yes")
    assert stack.finish().code == 0
    before = objects(moto)
    waiting.send("yes")
    refused = waiting.finish()
    assert refused.code == 1, refused.output[-2000:]
    assert "belongs to your own Terraform or OpenTofu stack" in refused.output
    assert objects(moto) == before


def test_an_up_that_finishes_first_stops_a_module_that_was_waiting_for_its_yes(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    waiting = Terminal(another_machine(moto, tmp_path), ARGS, command="module")
    waiting.wait_for("Type yes to go ahead")
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]
    before = objects(moto)
    waiting.send("yes")
    refused = waiting.finish()
    assert refused.code == 1, refused.output[-2000:]
    assert "belongs to an install `up` set up" in refused.output
    assert objects(moto) == before


def test_the_advice_for_starting_over_is_complete_and_following_it_works(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    assert run_with_yes(sandbox, ARGS, command="module").code == 0
    other = ["--profile", "stand-in", "--region", ARGS[3], "--email", "other@example.com"]
    refused = run_without_terminal(sandbox, other, command="module")
    assert refused.code == 1
    text = " ".join(refused.output.split())
    assert "delete settings/module.json and settings/owner.json" in text
    assert f"the parameter {provider_key.PARAMETER}" in text
    s3 = moto.client("s3")
    for key in (module_record.KEY, "settings/owner.json"):
        s3.delete_object(Bucket=BUCKET, Key=key)
    moto.client("ssm").delete_parameter(Name=provider_key.PARAMETER)
    done = run_with_yes(sandbox, [*other, "--month-limit-usd", "6"], command="module")
    assert done.code == 0, done.output[-3000:]
    record = record_of(moto)
    assert (record["owner_email"], record["month_limit_usd"]) == ("other@example.com", "6")


def test_a_module_that_died_after_its_claim_is_gone_past_by_following_the_advice(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    stopped = run_with_yes(sandbox, ARGS, stop_after="packages", command="module")
    assert stopped.code == 3, stopped.output[-2000:]
    refused = run_without_terminal(sandbox, ARGS)
    assert refused.code == 1
    text = " ".join(refused.output.split())
    assert "`module` started on the state bucket" in text
    assert f"delete s3://{BUCKET}/settings/owner.json and run `up` again" in text
    moto.client("s3").delete_object(Bucket=BUCKET, Key="settings/owner.json")
    done = run_with_yes(sandbox, ARGS)
    assert done.code == 0, done.output[-3000:]


def test_an_up_that_died_after_its_claim_is_gone_past_by_following_the_advice(
    world: tuple[Moto, Sandbox],
) -> None:
    require_programs()
    moto, sandbox = world
    stopped = run_with_yes(sandbox, ARGS, stop_after="packages")
    assert stopped.code == 3, stopped.output[-2000:]
    refused = run_without_terminal(sandbox, ARGS, command="module")
    assert refused.code == 1
    text = " ".join(refused.output.split())
    assert "`up` started on the state bucket" in text
    assert f"delete s3://{BUCKET}/settings/owner.json and run `module` again" in text
    moto.client("s3").delete_object(Bucket=BUCKET, Key="settings/owner.json")
    done = run_with_yes(sandbox, ARGS, command="module")
    assert done.code == 0, done.output[-3000:]
    assert block_of(done)


def test_a_run_that_finds_another_run_s_different_answers_after_its_yes_stops(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    require_programs()
    moto, sandbox = world
    first = Terminal(sandbox, ARGS, command="module")
    different = [*ARGS[:-1], "9"]
    second = Terminal(another_machine(moto, tmp_path), different, command="module")
    first.wait_for("Type yes to go ahead")
    second.wait_for("Type yes to go ahead")
    first.send("yes")
    assert first.finish().code == 0
    second.send("yes")
    refused = second.finish()
    assert refused.code == 1, refused.output[-2000:]
    assert "recorded different answers first" in " ".join(refused.output.split())
    assert record_of(moto)["month_limit_usd"] == "5"
