"""infra/relay's image build project, repositories and the permissions around them, planned on empty state."""

import json
from pathlib import Path
from typing import Any

import pytest
from module_caller import Caller, created

from aws_sandbox import Sandbox
from relay_cloud.checkout import find
from relay_cloud.standin import StandIn
from relay_controller.environments import ENVIRONMENTS
from stand_in_world import Moto, require_programs

pytestmark = pytest.mark.tofu

IMAGES = ["generic", "go", "lean", "node", "ops", "python", "rust", "tofu"]


def test_the_module_has_a_repository_for_each_environment_image_directory() -> None:
    assert sorted({spec.image_dir.name for spec in ENVIRONMENTS.values()}) == IMAGES
    on_disk = sorted(p.name for p in (find() / "images").iterdir() if p.is_dir())
    assert on_disk == IMAGES


def caller(world: tuple[Moto, Sandbox], tmp_path: Path) -> Caller:
    require_programs()
    moto, sandbox = world
    found = Caller(tmp_path, sandbox, StandIn(moto.endpoint))
    found.init()
    return found


def statements(shown: dict[str, Any], document: str) -> list[dict[str, Any]]:
    """The statements of one policy document in the module, from the plan's configuration."""
    module = shown["configuration"]["root_module"]["module_calls"]["relay"]["module"]
    (found,) = [
        item
        for item in module["resources"]
        if item["type"] == "aws_iam_policy_document" and item["name"] == document
    ]
    return [
        {
            "sid": block["sid"]["constant_value"],
            "actions": block["actions"].get("constant_value", []),
            "resources": block["resources"].get("references", [])
            + block["resources"].get("constant_value", []),
        }
        for block in found["expressions"]["statement"]
        if "sid" in block
    ]


def test_one_private_immutable_repository_per_image_directory(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    made = created(caller(world, tmp_path).plan())
    repositories = {k: v for k, v in made.items() if k.startswith("aws_ecr_repository.image[")}
    assert sorted(repositories) == sorted(f'aws_ecr_repository.image["{n}"]' for n in IMAGES)
    for values in repositories.values():
        assert values["image_tag_mutability"] == "IMMUTABLE"
        assert values["image_scanning_configuration"] == [{"scan_on_push": True}]
    assert len([k for k in made if k.startswith("aws_ecr_lifecycle_policy.image[")]) == len(IMAGES)


def test_a_release_change_starts_an_arm_build_that_fetches_no_source_of_its_own(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    made = created(caller(world, tmp_path).plan())
    (environment,) = made["aws_codebuild_project.images[0]"]["environment"]
    assert environment["type"] == "ARM_CONTAINER"
    assert environment["privileged_mode"] is True
    assert made["aws_codebuild_project.images[0]"]["concurrent_build_limit"] == 1
    (source,) = made["aws_codebuild_project.images[0]"]["source"]
    assert source["type"] == "NO_SOURCE"
    assert "relay-worker images publish" in source["buildspec"]
    pattern = json.loads(made["aws_cloudwatch_event_rule.image_build[0]"]["event_pattern"])
    assert pattern["detail"]["name"] == ["/relay/host/release"]
    assert pattern["source"] == ["aws.ssm"]


def test_the_worker_pulls_and_the_build_pushes_only_on_the_image_repositories(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    shown = caller(world, tmp_path).plan()
    worker = {s["sid"]: s for s in statements(shown, "worker")}
    pull = worker["PullTheImageRepositories"]
    assert pull["resources"] == ["local.image_repository_arns"]
    assert all(a in {"ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage",
                     "ecr:GetDownloadUrlForLayer"} for a in pull["actions"])  # fmt: skip
    assert worker["LogInToEcr"]["actions"] == ["ecr:GetAuthorizationToken"]
    others = [
        a for s in worker.values() if s["sid"] != "PullTheImageRepositories"
        for a in s["actions"] if a.startswith(("ecr:", "codebuild:"))
    ]  # fmt: skip
    assert others == ["ecr:GetAuthorizationToken"]

    build = {s["sid"]: s for s in statements(shown, "image_build")}
    assert build["PushToTheImageRepositories"]["resources"] == ["local.image_repository_arns"]
    assert build["WriteTheDigests"]["resources"] == ["local.image_parameters"]
    assert build["WriteTheDigests"]["actions"] == ["ssm:PutParameter"]
    assert build["ReadTheRelease"]["actions"] == ["ssm:GetParameter"]
    start = statements(shown, "image_build_start")
    assert [s["actions"] for s in start] == [["codebuild:StartBuild"]]


def test_the_worker_reaches_the_registry_through_endpoints_in_the_network_the_module_makes(
    world: tuple[Moto, Sandbox], tmp_path: Path
) -> None:
    moto, _ = world
    ec2 = moto.client("ec2")
    vpc = ec2.create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"]
    subnet = ec2.create_subnet(VpcId=vpc, CidrBlock="10.1.0.0/24")["Subnet"]["SubnetId"]
    group = ec2.create_security_group(GroupName="mine", Description="mine", VpcId=vpc)["GroupId"]
    call = caller(world, tmp_path)

    own = created(call.plan())
    endpoints = {k: v for k, v in own.items() if k.startswith("aws_vpc_endpoint.")}
    assert sorted(endpoints) == [
        'aws_vpc_endpoint.ecr["ecr.api"]',
        'aws_vpc_endpoint.ecr["ecr.dkr"]',
        "aws_vpc_endpoint.image_layers[0]",
    ]
    assert endpoints['aws_vpc_endpoint.ecr["ecr.dkr"]']["private_dns_enabled"] is True
    assert endpoints["aws_vpc_endpoint.image_layers[0]"]["vpc_endpoint_type"] == "Gateway"

    network = {"subnet_id": subnet, "security_group_id": group}
    given = created(call.plan(worker_network=network))
    assert not [k for k in given if k.startswith("aws_vpc_endpoint.")]
    assert "aws_codebuild_project.images[0]" in given


def test_without_a_worker_there_is_no_registry(world: tuple[Moto, Sandbox], tmp_path: Path) -> None:
    made = created(caller(world, tmp_path).plan(worker_enabled=False, worker_release=""))
    assert not [k for k in made if "ecr" in k or "codebuild" in k or "image_build" in k]
