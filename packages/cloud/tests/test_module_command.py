"""`relay-cloud module` on the stand-in: what it makes, the block it prints, and that the block
validates, formats and plans with OpenTofu and with Terraform in three kinds of stack."""

import dataclasses
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from module_caller import IGNORED, created, environment, execute, require
from module_run import (
    ARGS,
    BUCKET,
    block_of,
    record_of,
    relay_parameters,
    sandbox_for,
    uncomment_providers,
    with_worker_network,
)

from aws_sandbox import PROVIDER_KEY, REGION, Sandbox
from relay_cloud import module_block, module_record, plans, provider_key, screen, tofu
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from stand_in_world import (
    ACCOUNT,
    Moto,
    Result,
    objects,
    require_programs,
    run_with_yes,
    run_without_terminal,
)

pytestmark = pytest.mark.tofu

NEW_KEY = "sk-new-0123456789abcdefghijklmnopqrstuvwxyzABCDEF"


@dataclasses.dataclass
class Made:
    moto: Moto
    sandbox: Sandbox
    first: Result
    block: str
    children: Path


@pytest.fixture(scope="module")
def made(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Made:
    require_programs()
    sandbox = sandbox_for(stand_in_server, tmp_path_factory.mktemp("module") / "home")
    children = tmp_path_factory.mktemp("children") / "log"
    sandbox.env["RELAY_TEST_CHILD_LOG"] = str(children)
    first = run_with_yes(sandbox, ARGS, command="module")
    return Made(
        stand_in_server, sandbox, first, block_of(first) if first.code == 0 else "", children
    )


def test_it_shows_what_it_will_make_and_what_it_costs_before_it_does_anything(made: Made) -> None:
    assert made.first.code == 0, made.first.output
    text = made.first.output.replace("\r\n", "\n")
    shown = text.split("Type yes to go ahead")[0]
    assert re.search(
        rf"State bucket: {BUCKET}, versioned, encrypted and private \(\d+ to create\)", shown
    )
    assert "API package: upload it (" in shown
    assert "Token function package: upload it (" in shown
    assert f"Provider key: after you type yes I store it at {provider_key.PARAMETER}" in shown
    assert "What the block will create when you apply it, in your own stack:" in shown
    assert "Worker: the machine" in shown
    assert "Charged only for use: " in shown
    assert "Lambda, per request" in shown
    assert "When you apply the block it starts right away" in shown
    assert "first beat" not in shown
    assert "After the apply I wait" not in shown
    assert "nothing removes them" in shown
    assert "Nothing has been changed in AWS so far." in shown
    assert PROVIDER_KEY not in text


def test_it_makes_the_bucket_the_packages_the_key_and_one_record_with_no_secret(
    made: Made,
) -> None:
    s3 = made.moto.client("s3")
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert sorted(k.split("-")[0] for k in keys if k.startswith("artifacts/")) == [
        "artifacts/relay",
        "artifacts/relay",
    ]
    assert module_record.KEY in keys
    assert not list(made.sandbox.home.rglob("module.json"))
    record = record_of(made.moto)
    assert record["state_bucket"] == BUCKET
    assert (record["instance_type"], record["data_volume_gb"], record["budget_usd"]) == (
        "t4g.large",
        64,
        20,
    )
    assert record["api_artifact"]["s3_object_version"] in made.block
    assert PROVIDER_KEY not in json.dumps(record) + made.block
    assert relay_parameters(made.moto) == [(provider_key.PARAMETER, "SecureString")]


def test_no_process_the_command_started_could_read_the_provider_key(made: Made) -> None:
    lines = [json.loads(line) for line in made.children.read_text().splitlines()]
    assert len(lines) > 5
    assert [line["command"] for line in lines if line["leaked"]] == []


def test_running_it_again_prints_the_same_block_and_never_asks_for_the_key(made: Made) -> None:
    before = objects(made.moto)
    env = {k: v for k, v in made.sandbox.env.items() if k != "RELAY_TEST_KEY_ENV"}
    again = run_without_terminal(dataclasses.replace(made.sandbox, env=env), ARGS, command="module")
    assert again.code == 0, again.output
    assert block_of(again) == made.block
    assert "Type yes" not in again.output
    assert objects(made.moto) == before


def test_it_writes_a_file_and_never_overwrites_one(made: Made, tmp_path: Path) -> None:
    target = tmp_path / "relay.tf"
    done = run_without_terminal(made.sandbox, [*ARGS, "--out", str(target)], command="module")
    assert done.code == 0, done.output
    assert target.read_text() == made.block
    again = run_without_terminal(made.sandbox, [*ARGS, "--out", str(target)], command="module")
    assert again.code == 1
    assert "already exists, and I never overwrite a file" in again.output
    assert target.read_text() == made.block


def test_up_refuses_the_bucket_of_a_stack_and_module_refuses_one_up_set_up(made: Made) -> None:
    refused = run_without_terminal(made.sandbox, ARGS)
    assert refused.code == 1
    assert "belongs to your own Terraform or OpenTofu stack" in refused.output
    other = run_without_terminal(made.sandbox, [*ARGS, "--name-prefix", "other"], command="module")
    assert other.code == 1
    assert "already has a relay deployment that this command didn't make" in other.output


def test_a_record_that_was_edited_or_is_for_another_place_is_refused_and_nothing_changes(
    made: Made,
) -> None:
    s3 = made.moto.client("s3")
    good = record_of(made.moto)
    damages: list[Any] = [
        None,
        [],
        {**good, "data_volume_gb": "64"},
        {**good, "region": "eu-west-1"},
        {**good, "name_prefix": "other"},
        {**good, "account": "999999999999"},
        {**good, "state_bucket": "relay-tfstate-elsewhere"},
        {**good, "release": "main"},
    ]
    try:
        for damage in damages:
            s3.put_object(Bucket=BUCKET, Key=module_record.KEY, Body=json.dumps(damage).encode())
            before = objects(made.moto)
            done = run_without_terminal(made.sandbox, ARGS, command="module")
            assert done.code == 1, (damage, done.output)
            assert "not something I wrote" in done.output, damage
            assert objects(made.moto) == before
    finally:
        s3.put_object(Bucket=BUCKET, Key=module_record.KEY, Body=json.dumps(good).encode())


def test_replacing_the_key_asks_once_stores_the_new_one_and_prints_the_same_block(
    made: Made,
) -> None:
    env = {**made.sandbox.env, "RELAY_TEST_PROVIDER_KEY": NEW_KEY}
    sandbox = dataclasses.replace(made.sandbox, env=env)
    done = run_with_yes(sandbox, [*ARGS, "--replace-provider-key"], command="module")
    assert done.code == 0, done.output
    assert f"I replace the one at {provider_key.PARAMETER}" in done.output.replace("\r\n", "\n")
    assert "API package: upload" not in done.output
    assert block_of(done) == made.block
    stored = made.moto.client("ssm").get_parameter(Name=provider_key.PARAMETER, WithDecryption=True)
    assert stored["Parameter"]["Value"] == NEW_KEY
    assert NEW_KEY not in done.output


STACKS = {
    "none": ("", ("us_east_1",)),
    "own default and alias": (
        'provider "aws" {\n  region = "us-west-2"\n}\n\n'
        'provider "aws" {\n  alias  = "us_east_1"\n  region = "us-east-1"\n}\n',
        ("us_east_1",),
    ),
    "default elsewhere and aliases for relay": (
        'provider "aws" {\n  region = "us-east-2"\n}\n\n'
        'provider "aws" {\n  alias  = "relay"\n  region = "us-west-2"\n}\n\n'
        'provider "aws" {\n  alias  = "east"\n  region = "us-east-1"\n}\n',
        ("relay", "east"),
    ),
}


def plan_block(
    made: Made, tmp_path: Path, binary: str, text: str, theirs: str, aliases: Any
) -> Any:
    require(binary)
    shutil.copytree(find().root / "infra" / "relay", tmp_path / "relay", ignore=IGNORED)
    stack = tmp_path / "stack"
    stack.mkdir()
    release = record_of(made.moto)["release"]
    (stack / "main.tf").write_text(text.replace(module_block.source(release), "../relay"))
    if theirs:
        (stack / "theirs.tf").write_text(theirs)
    stand_in = StandIn(made.moto.endpoint)
    (stack / tofu.PROVIDER_OVERRIDE).write_text(
        tofu.provider_override(ACCOUNT, stand_in, tuple(aliases))
    )
    env = environment(made.sandbox, stand_in, tmp_path / "data")

    def run(*args: str) -> str:
        done = execute(binary, stack, env, *args)
        assert done.returncode == 0, done.stderr + done.stdout[-2000:]
        return done.stdout

    run("fmt", "-check", "-diff", "main.tf")
    run("init", "-input=false", "-no-color")
    run("validate", "-no-color")
    out = stack / "plan.tfplan"
    run("plan", "-input=false", "-no-color", f"-out={out}")
    return json.loads(run("show", "-json", str(out)))


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
@pytest.mark.parametrize("kind", list(STACKS))
def test_the_block_plans_in_a_stack_with_no_providers_or_with_its_own(
    made: Made, tmp_path: Path, binary: str, kind: str
) -> None:
    theirs, aliases = STACKS[kind]
    block = made.block
    if kind == "none":
        block = uncomment_providers(block)
    if kind.startswith("default elsewhere"):
        block = block.replace("    aws           = aws\n", "    aws           = aws.relay\n")
        block = block.replace("aws.us_east_1 = aws.us_east_1", "aws.us_east_1 = aws.east")
        assert "aws.relay" in block
    shown = plan_block(made, tmp_path, binary, block, theirs, aliases)
    made_here = created(shown)
    assert "aws_instance.worker[0]" in made_here
    assert made_here["aws_lambda_function.api"]["s3_bucket"] == BUCKET
    assert made_here["aws_lambda_function.api"]["s3_object_version"] in made.block


def test_a_zero_recorded_before_anything_is_applied_says_how_to_start_over(made: Made) -> None:
    s3 = made.moto.client("s3")
    good = record_of(made.moto)
    zero = json.dumps({**good, "month_limit_usd": "0"}).encode()
    try:
        s3.put_object(Bucket=BUCKET, Key=module_record.KEY, Body=zero)
        before = objects(made.moto)
        unflagged = ARGS[: ARGS.index("--month-limit-usd")]
        done = run_without_terminal(made.sandbox, unflagged, command="module")
        said = " ".join(done.output.split())
        assert done.code == 1, said[-4000:]
        assert "The month limit stored in the state bucket is '0'" in said
        assert "To start over, delete settings/module.json" in said
        assert objects(made.moto) == before
    finally:
        s3.put_object(Bucket=BUCKET, Key=module_record.KEY, Body=json.dumps(good).encode())


def test_the_block_does_not_plan_with_a_worker_limit_of_zero(made: Made, tmp_path: Path) -> None:
    block, changed = re.subn(
        r'(worker_month_limit_usd\s*=\s*)"[^"]*"', r'\1"0.00"', uncomment_providers(made.block)
    )
    assert changed == 1
    with pytest.raises(AssertionError) as refused:
        plan_block(made, tmp_path, "tofu", block, "", ("us_east_1",))
    said = " ".join(str(refused.value).replace("│", " ").split())
    assert "worker_month_limit_usd must be above zero" in said


def test_a_default_provider_in_another_region_is_refused_before_anything_is_made(
    made: Made, tmp_path: Path
) -> None:
    theirs, aliases = STACKS["default elsewhere and aliases for relay"]
    block = made.block.replace("aws.us_east_1 = aws.us_east_1", "aws.us_east_1 = aws.east")
    with pytest.raises(AssertionError) as refused:
        plan_block(made, tmp_path, "tofu", block, theirs, aliases)
    said = " ".join(str(refused.value).replace("│", " ").split())
    assert "The aws provider is in us-east-2" in said


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_the_worker_network_comment_works_once_it_is_used_as_it_says(
    made: Made, tmp_path: Path, binary: str
) -> None:
    ec2 = made.moto.client("ec2")
    vpc = ec2.create_vpc(CidrBlock="10.9.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.9.0.0/24", AvailabilityZone="us-west-2b")
    group = ec2.create_security_group(GroupName="mine", Description="mine", VpcId=vpc)["GroupId"]
    block = with_worker_network(
        uncomment_providers(made.block), subnet["Subnet"]["SubnetId"], group
    )
    shown = plan_block(made, tmp_path, binary, block, "", ("us_east_1",))
    made_here = created(shown)
    assert made_here["aws_instance.worker[0]"]["subnet_id"] == subnet["Subnet"]["SubnetId"]
    assert "aws_vpc.worker[0]" not in made_here
    assert made_here["aws_ebs_volume.worker_data[0]"]["availability_zone"] == "us-west-2b"


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_what_the_screen_said_the_block_creates_is_what_a_plan_of_it_creates(
    made: Made, tmp_path: Path, binary: str
) -> None:
    shown = plan_block(made, tmp_path, binary, uncomment_providers(made.block), "", ("us_east_1",))
    plan = plans.summarize(shown)
    text = made.first.output.replace("\r\n", "\n").split("Type yes to go ahead")[0]
    lines = screen.groups(plan)
    assert lines
    for line in lines:
        assert line in text
    alarms = sum(1 for kind in plan.types.values() if kind == "aws_cloudwatch_metric_alarm")
    assert f"CloudWatch alarms: {alarms} at" in text


def test_status_says_the_stack_looks_after_the_install_and_that_nothing_is_applied(
    made: Made,
) -> None:
    args = ["--profile", "stand-in", "--region", REGION]
    done = run_without_terminal(made.sandbox, args, command="status")
    assert done.code == 3, done.output
    text = " ".join(done.output.split())
    assert "Your own Terraform or OpenTofu stack looks after this install." in text
    assert "Recorded by `relay cloud module`: release" in text
    assert (
        f"I found none of its functions, tables, roles, user pools, APIs or distributions under the prefix relay in {REGION}."
        in text
    )
    assert "/relay/secrets/provider-api-key" not in text


@pytest.mark.parametrize("binary", ["tofu", "terraform"])
def test_answers_with_quotes_backslashes_templates_and_other_scripts_plan_as_they_were_typed(
    made: Made, tmp_path: Path, binary: str
) -> None:
    odd = 'o"w${x}%{y}' + chr(92) + "n\u00e9" + chr(0x1F600) + "@example.com"
    record = module_record.parse(record_of(made.moto), BUCKET, (ACCOUNT, REGION, "relay"))
    block = module_block.render(dataclasses.replace(record, owner_email=odd))
    shown = plan_block(made, tmp_path, binary, uncomment_providers(block), "", ("us_east_1",))
    subscription = created(shown)["aws_sns_topic_subscription.owner_email"]
    assert subscription["endpoint"] == odd
