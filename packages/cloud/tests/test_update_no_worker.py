"""An install that has no worker, made by `up` from a commit before the worker existed.

`up` must not add a worker beside an API that runs another commit, `update` must work without
one, and `up` then adds the worker. Each step is what the screen before it said to do."""

import dataclasses
import json
import os
from pathlib import Path

import pytest
from older_commit import clone_at, git

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket, build, lambdas
from relay_cloud.checkout import Checkout, find
from stand_in_world import ACCOUNT, Moto, require_programs, run_with_yes

pytestmark = pytest.mark.tofu

STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
ARGS = ["--profile", "stand-in", "--region", REGION]
UP_ARGS = [*ARGS, "--email", "owner@example.com", "--month-limit-usd", "7"]

WORKERLESS = os.environ.get("RELAY_WORKERLESS_BASE", "abba392d46eb863c4588657a5e827b3b53d823ca")
API = "relay-api"


@dataclasses.dataclass
class Bare:
    moto: Moto
    sandbox: Sandbox
    root: Path


def instances(moto: Moto) -> list[str]:
    found = moto.client("ec2").describe_instances()["Reservations"]
    return [i["InstanceId"] for r in found for i in r["Instances"]]


@pytest.fixture(scope="module")
def bare(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Bare:
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("bare") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    root = find().root
    released = clone_at(root, tmp_path_factory.mktemp("workerless") / "relay", WORKERLESS)
    made = run_with_yes(sandbox, UP_ARGS, released=released)
    assert made.code == 0, made.output[-4000:]
    assert instances(stand_in_server) == []
    return Bare(stand_in_server, sandbox, root)


def live_api(moto: Moto) -> str:
    config = moto.client("lambda").get_function_configuration(FunctionName=API, Qualifier="live")
    return str(config["CodeSha256"])


def test_up_refuses_to_add_a_worker_beside_an_api_at_another_commit(bare: Bare) -> None:
    mark = len(bare.moto.writes())
    done = run_with_yes(bare.sandbox, UP_ARGS)
    assert done.code == 1, done.output[-3000:]
    assert "`up` would add the worker" in done.output
    assert "Run `uv run relay cloud update` first, then run `uv run relay cloud up` again." in (
        done.output
    )
    assert "Type yes" not in done.output
    written = bare.moto.writes()[mark:]
    assert written == [], written
    assert instances(bare.moto) == []


def test_update_refuses_a_token_limit_for_an_install_with_no_worker(bare: Bare) -> None:
    mark = len(bare.moto.writes())
    done = run_with_yes(bare.sandbox, [*ARGS, "--github-hourly-limit", "20"], command="update")
    assert done.code == 1, done.output[-3000:]
    assert "no token function to limit" in " ".join(done.output.split())
    assert "Type yes" not in done.output
    assert bare.moto.writes()[mark:] == []


def test_update_moves_an_install_with_no_worker(bare: Bare) -> None:
    current = lambdas.package_sha(build.package_api(Checkout(bare.root), os.environ, reuse=True))
    assert live_api(bare.moto) != current
    done = run_with_yes(bare.sandbox, ARGS, command="update")
    print(done.output)
    assert done.code == 0, done.output[-4000:]
    out = done.output.replace("\r", "")
    assert "This install has no worker machine." in out
    assert "Worker              none; `uv run relay cloud up` adds one" in out
    assert live_api(bare.moto) == current
    assert instances(bare.moto) == []
    body = bare.moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="settings/commits.json")
    known = {e["sha"]: e["commit"] for e in json.loads(body["Body"].read())["entries"]}
    assert known[current] == git(bare.root, "rev-parse", "HEAD")


def test_up_then_adds_the_worker(bare: Bare) -> None:
    done = run_with_yes(bare.sandbox, UP_ARGS)
    assert done.code == 0, done.output[-4000:]
    assert len(instances(bare.moto)) == 1
