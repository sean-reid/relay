"""An install made by `up` from the files before infra/relay, whose addresses have yet to move."""

import contextlib
import dataclasses
import json
from typing import Any

import pytest
from plan_base import base_commit, unpack

from aws_sandbox import REGION, Sandbox, make_sandbox
from relay_cloud import bucket
from relay_cloud.checkout import find
from stand_in_world import ACCOUNT, Moto, objects, require_programs, run_with_yes

ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]
STATE_BUCKET = bucket.name_for(ACCOUNT, REGION, "relay")
STATE_KEY = "platform/terraform.tfstate"
NOTICE = "Updating the addresses in the state. Nothing in AWS changes."
UP_SCREEN = "Addresses: "
UPDATE_SCREEN = "  Addresses           "
ANSWER_LINK_KEY = "/relay/secrets/answer-link-key"
ANSWER_LINK = {
    'aws_apigatewayv2_route.answer_link["GET /a/{token}"]',
    'aws_apigatewayv2_route.answer_link["POST /a/{token}/choose"]',
    "aws_iam_role_policy.api_answer_link",
    "aws_iam_role_policy.worker_answer_link[0]",
    "aws_ssm_parameter.answer_link_key",
    "random_id.answer_link_key",
}
IMAGES = (
    "generic",
    "go",
    "lean",
    "lean-core",
    "node",
    "node-browser",
    "ops",
    "python",
    "rust",
    "tofu",
)
IMAGE_BUILD = "relay-images"
IMAGE_REGISTRY = {
    "aws_cloudwatch_event_rule.image_build[0]",
    "aws_cloudwatch_event_target.image_build[0]",
    "aws_cloudwatch_log_group.image_build[0]",
    "aws_cloudwatch_metric_alarm.image_build_failed[0]",
    "aws_codebuild_project.images[0]",
    "aws_iam_role.image_build[0]",
    "aws_iam_role.image_build_start[0]",
    "aws_iam_role_policy.image_build[0]",
    "aws_iam_role_policy.image_build_guardrails[0]",
    "aws_iam_role_policy.image_build_start[0]",
    "aws_ssm_parameter.image_build_failed[0]",
    "aws_vpc_endpoint.image_layers[0]",
    *(f'aws_ecr_repository.image["{name}"]' for name in IMAGES),
    *(f'aws_ecr_lifecycle_policy.image["{name}"]' for name in IMAGES),
    *(f'aws_ssm_parameter.image["{name}"]' for name in IMAGES),
}
HOST_ALARMS = {
    "aws_cloudwatch_metric_alarm.worker_data_full[0]",
    "aws_cloudwatch_metric_alarm.worker_memory_low[0]",
}
NEW_RESOURCES = ANSWER_LINK | IMAGE_REGISTRY | HOST_ALARMS
ROWS_SHOWN = 8
WRITTEN = {STATE_KEY, f"{STATE_KEY}.tflock"}


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    ids: dict[str, Any]
    objects: dict[str, list[tuple[str, str]]]
    state: str


def infrastructure_rows(screen: str) -> dict[str, str]:
    """The resources the update screen's Infrastructure rows name, each with the attributes it
    says change, empty for a create."""
    lines = screen.split("\n")
    at = next(i for i, line in enumerate(lines) if line.startswith("  Infrastructure"))
    found = {}
    for line in lines[at + 1 :]:
        if not line.startswith(" " * 22):
            break
        address, _, changed = line.strip().partition(" (")
        found[address] = changed.removesuffix(")")
    return found


def created_rows(created: set[str]) -> dict[str, str]:
    """The Infrastructure rows the update screen shows for these creates: the first ROWS_SHOWN
    addresses in order, then a row counting the rest."""
    ordered = sorted(created)
    rows = dict.fromkeys(ordered[:ROWS_SHOWN], "")
    if len(ordered) > ROWS_SHOWN:
        rows[f"and {len(ordered) - ROWS_SHOWN} more"] = ""
    return rows


def updated_rows(updates: dict[str, str]) -> dict[str, str]:
    """The same for the changes, each with its attributes."""
    ordered = sorted(updates)
    rows = {address: updates[address] for address in ordered[:ROWS_SHOWN]}
    if len(ordered) > ROWS_SHOWN:
        rows[f"and {len(ordered) - ROWS_SHOWN} more"] = ""
    return rows


def routes(moto: Moto) -> dict[str, list[str]]:
    gateway = moto.client("apigatewayv2")
    return {
        api["ApiId"]: sorted(r["RouteKey"] for r in gateway.get_routes(ApiId=api["ApiId"])["Items"])
        for api in gateway.get_apis()["Items"]
    }


def role_policies(moto: Moto) -> dict[str, list[str]]:
    iam = moto.client("iam")
    return {
        role["RoleName"]: sorted(iam.list_role_policies(RoleName=role["RoleName"])["PolicyNames"])
        for role in iam.list_roles()["Roles"]
    }


def inventory(moto: Moto) -> dict[str, Any]:
    """What the install made, by name and id."""
    lam = moto.client("lambda")
    return {
        "buckets": sorted(b["Name"] for b in moto.client("s3").list_buckets()["Buckets"]),
        "functions": {
            f["FunctionName"]: (f["FunctionArn"], f["CodeSha256"])
            for f in lam.list_functions()["Functions"]
        },
        "pools": [
            p["Id"] for p in moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
        ],
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
        "distributions": sorted(
            d["Id"]
            for d in moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]
        ),
        "topics": sorted(t["TopicArn"] for t in moto.client("sns").list_topics()["Topics"]),
        "instances": sorted(
            i["InstanceId"]
            for r in moto.client("ec2").describe_instances()["Reservations"]
            for i in r["Instances"]
        ),
        "volumes": sorted(v["VolumeId"] for v in moto.client("ec2").describe_volumes()["Volumes"]),
        "roles": sorted(r["RoleName"] for r in moto.client("iam").list_roles()["Roles"]),
        "routes": routes(moto),
        "role_policies": role_policies(moto),
        "parameters": sorted(
            p["Name"] for p in moto.client("ssm").describe_parameters()["Parameters"]
        ),
    }


def modules(moto: Moto) -> set[str | None]:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    return {r.get("module") for r in json.loads(body)["resources"] if r["mode"] == "managed"}


def bring_forward_in_place(moto: Moto) -> None:
    """Make AWS hold what the module's in-place changes since the move would make of it, so the
    install's plan against this checkout is the move of its addresses and nothing else."""
    iam = moto.client("iam")
    for role, name in (("relay-worker", "worker"), ("relay-controller", "controller")):
        document = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
        statements = document["Statement"]
        for sid, action, after in (
            ("WriteRunBundles", "s3:PutObject", "ReadWriteRunEvidence"),
            ("ReadRunBundles", "s3:GetObject", "WriteRunBundles"),
        ):
            if any(item.get("Sid") == sid for item in statements):
                continue
            at = next(i for i, item in enumerate(statements) if item.get("Sid") == after)
            resource = statements[at]["Resource"]
            resource = resource if isinstance(resource, str) else resource[0]
            bucket_arn = resource.split("/runs/")[0].split("/bundles/")[0]
            statements.insert(
                at + 1,
                {
                    "Sid": sid,
                    "Effect": "Allow",
                    "Action": action,
                    "Resource": f"{bucket_arn}/bundles/*",
                },
            )
        iam.put_role_policy(RoleName=role, PolicyName=name, PolicyDocument=json.dumps(document))
    s3 = moto.client("s3")
    evidence = next(
        b["Name"] for b in s3.list_buckets()["Buckets"] if b["Name"].startswith("relay-evidence-")
    )
    rules = s3.get_bucket_lifecycle_configuration(Bucket=evidence)["Rules"]
    if not any(rule["ID"] == "expire-commit-bundles" for rule in rules):
        at = next(i for i, rule in enumerate(rules) if rule["ID"] == "expire-after-a-year")
        rules.insert(
            at,
            {
                "ID": "expire-commit-bundles",
                "Status": "Enabled",
                "Filter": {"Prefix": "bundles/"},
                "Expiration": {"Days": 60},
            },
        )
        s3.put_bucket_lifecycle_configuration(
            Bucket=evidence, LifecycleConfiguration={"Rules": rules}
        )


def install_before_the_module(
    stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory
) -> Installed:
    """An install made by `up` from the files before infra/relay."""
    require_programs()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    sandbox = make_sandbox(tmp_path_factory.mktemp("moves") / "home", stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    released = unpack(find().root, tmp_path_factory.mktemp("before"), base_commit(find().root))
    old = run_with_yes(sandbox, ARGS, released=released)
    assert old.code == 0, old.output[-4000:]
    assert modules(stand_in_server) == {None}
    bring_forward_in_place(stand_in_server)
    state = stand_in_server.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)
    return Installed(
        stand_in_server,
        sandbox,
        inventory(stand_in_server),
        objects(stand_in_server),
        state["Body"].read().decode(),
    )


def image_registry(moto: Moto) -> dict[str, list[str]]:
    """The registry, build project and the things around them that exist in the account."""
    iam, events = moto.client("iam"), moto.client("events")
    endpoints = moto.client("ec2").describe_vpc_endpoints()["VpcEndpoints"]
    return {
        "repositories": sorted(
            r["repositoryName"] for r in moto.client("ecr").describe_repositories()["repositories"]
        ),
        "parameters": sorted(
            p["Name"]
            for page in moto.client("ssm").get_paginator("describe_parameters").paginate()
            for p in page["Parameters"]
            if p["Name"].startswith("/relay/images/")
        ),
        "projects": moto.client("codebuild").list_projects()["projects"],
        "rules": sorted(
            r["Name"] for r in events.list_rules()["Rules"] if r["Name"] == IMAGE_BUILD
        ),
        "roles": sorted(
            r["RoleName"]
            for r in iam.list_roles()["Roles"]
            if r["RoleName"].startswith(IMAGE_BUILD)
        ),
        "groups": [
            g["logGroupName"]
            for page in moto.client("logs").get_paginator("describe_log_groups").paginate()
            for g in page["logGroups"]
            if g["logGroupName"].endswith(IMAGE_BUILD)
        ],
        "alarms": [
            a["AlarmName"]
            for page in moto.client("cloudwatch").get_paginator("describe_alarms").paginate()
            for a in page["MetricAlarms"]
            if a["AlarmName"].startswith(IMAGE_BUILD)
        ],
        "endpoints": [
            e["VpcEndpointId"]
            for e in endpoints
            if e["State"].lower() != "deleted"
            and {"Key": "Name", "Value": "relay-image-layers"} in e.get("Tags", [])
        ],
    }


def remove_image_registry(moto: Moto) -> None:
    """What an update has made for the image registry, so the next run creates it again."""
    events, iam = moto.client("events"), moto.client("iam")
    ecr, ssm = moto.client("ecr"), moto.client("ssm")
    for found in image_registry(moto)["repositories"]:
        ecr.delete_repository(repositoryName=found, force=True)
    names = image_registry(moto)["parameters"]
    for start in range(0, len(names), 10):
        ssm.delete_parameters(Names=names[start : start + 10])
    for name in image_registry(moto)["projects"]:
        moto.client("codebuild").delete_project(name=name)
    for rule in image_registry(moto)["rules"]:
        targets = [t["Id"] for t in events.list_targets_by_rule(Rule=rule)["Targets"]]
        if targets:
            events.remove_targets(Rule=rule, Ids=targets)
        events.delete_rule(Name=rule)
    for role in image_registry(moto)["roles"]:
        for policy in iam.list_role_policies(RoleName=role)["PolicyNames"]:
            iam.delete_role_policy(RoleName=role, PolicyName=policy)
        iam.delete_role(RoleName=role)
    for group in image_registry(moto)["groups"]:
        moto.client("logs").delete_log_group(logGroupName=group)
    alarms = image_registry(moto)["alarms"]
    if alarms:
        moto.client("cloudwatch").delete_alarms(AlarmNames=alarms)
    endpoints = image_registry(moto)["endpoints"]
    if endpoints:
        moto.client("ec2").delete_vpc_endpoints(VpcEndpointIds=endpoints)
    assert not any(image_registry(moto).values())


def restore(installed: Installed) -> None:
    """The state as the earlier layout left it, with no lock, so a run moves it again, and without
    the answer link key, routes and role policies an update since then has made."""
    s3 = installed.moto.client("s3")
    s3.put_object(Bucket=STATE_BUCKET, Key=STATE_KEY, Body=installed.state.encode())
    s3.delete_object(Bucket=STATE_BUCKET, Key=f"{STATE_KEY}.tflock")
    assert modules(installed.moto) == {None}
    ssm = installed.moto.client("ssm")
    with contextlib.suppress(ssm.exceptions.ParameterNotFound):
        ssm.delete_parameter(Name=ANSWER_LINK_KEY)
    remove_image_registry(installed.moto)
    gateway, iam = installed.moto.client("apigatewayv2"), installed.moto.client("iam")
    for api, kept in installed.ids["routes"].items():
        for route in gateway.get_routes(ApiId=api)["Items"]:
            if route["RouteKey"] not in kept:
                gateway.delete_route(ApiId=api, RouteId=route["RouteId"])
    for role, kept in installed.ids["role_policies"].items():
        for name in iam.list_role_policies(RoleName=role)["PolicyNames"]:
            if name not in kept:
                iam.delete_role_policy(RoleName=role, PolicyName=name)
    assert routes(installed.moto) == installed.ids["routes"]
    assert role_policies(installed.moto) == installed.ids["role_policies"]


def only_state_written(installed: Installed) -> None:
    after = objects(installed.moto)
    assert set(after) == set(installed.objects)
    for name, before in installed.objects.items():
        assert set(before) <= set(after[name]), name
        new = {key for key, _ in set(after[name]) - set(before)}
        assert new <= (WRITTEN if name == STATE_BUCKET else set()), (name, new)
    assert inventory(installed.moto) == installed.ids


def resources_in_state(moto: Moto) -> int:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key=STATE_KEY)["Body"].read()
    return sum(len(r["instances"]) for r in json.loads(body)["resources"] if r["mode"] == "managed")
