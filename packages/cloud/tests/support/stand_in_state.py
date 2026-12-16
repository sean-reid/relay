"""Putting a stand-in and a home directory back to a finished install, in well under a second."""

import dataclasses
import json
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

from aws_sandbox import Sandbox
from relay_cloud import build, checkout
from relay_cloud.aws import without_aws
from stand_in_world import ACCOUNT, Moto, Result, objects

CONTROL_FILES = (
    "hold-",
    "holdonly-",
    "held-",
    "drop-",
    "abandon-",
    "deny-",
    "confirmed-",
    "quota",
    "answer-",
    "unreadable",
    "dropparts",
    "unissued",
    "certificate-status",
)
STANDARD = "installed"
_beaten: dict[str, set[tuple[str, str]]] = {}
_built = False


def _call(moto: Moto, action: str, name: str) -> str:
    request = urllib.request.Request(
        f"{moto.endpoint}/relay-stand-in/{action}?name={name}", method="POST"
    )
    try:
        return str(urllib.request.urlopen(request, timeout=120).read().decode())
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{action} {name}: {error.read().decode()}") from None


def snapshot(moto: Moto, home: Path, name: str, keep: Path) -> None:
    """Keeps the server's state under `name` and copies `home` to `keep`."""
    _call(moto, "snapshot", name)
    _beaten[name] = set(moto._beaten)
    shutil.copytree(home, keep, symlinks=True)


def restore(moto: Moto, home: Path, name: str, keep: Path) -> None:
    """Puts the server and `home` back as snapshot left them. The home keeps its path, since what
    OpenTofu wrote there names it. Holds go first, and a moment passes, so that a call a test left
    held has answered before the state goes back."""
    moto.beats = False
    for path in moto.control.glob("hold*"):
        path.unlink()
    time.sleep(0.3)
    shutil.rmtree(home)
    shutil.copytree(keep, home, symlinks=True)
    for path in moto.control.iterdir():
        if path.name.startswith(CONTROL_FILES):
            path.unlink()
    moto.forget_calls()
    _call(moto, "restore", name)
    moto._beaten.clear()
    moto._beaten.update(_beaten[name])
    moto.beats = True


@dataclasses.dataclass
class Standard:
    """The one complete install a test session makes, kept so that a test can start from it.

    Restoring puts the stand-in and the home directory back exactly as the install left them, so
    a test never sees what another test did to them."""

    moto: Moto
    sandbox: Sandbox
    first: Result
    screen: str
    keep: Path
    digest: str
    records: Path

    def restore(self) -> None:
        restore(self.moto, self.sandbox.home, STANDARD, self.keep)


def without_key(sandbox: Sandbox) -> Sandbox:
    """The environment of someone who has not named a variable, so the command must ask."""
    env = {k: v for k, v in sandbox.env.items() if not k.startswith("RELAY_TEST_KEY")}
    env.pop("RELAY_TEST_PROVIDER_KEY")
    return dataclasses.replace(sandbox, env=env)


def build_once() -> None:
    """The API package, the token function's package and the dashboard, made once in a test
    session and reused by every run of the command in it."""
    global _built
    if _built:
        return
    root, env = checkout.find(), without_aws(os.environ)
    build.package_api(root, env, reuse=True)
    build.package_broker(root, env, reuse=True)
    build.build_dashboard(root, env, reuse=True)
    _built = True


def _names(call: object, field: str, key: str) -> list[str]:
    return sorted(str(item[key]) for item in call()[field])  # type: ignore[operator]


def digest(moto: Moto) -> str:
    """What a finished install holds, as names and ids from every service it touches, to compare
    before and after a restore."""
    ec2, iam, sns = moto.client("ec2"), moto.client("iam"), moto.client("sns")
    logs, lam, events = moto.client("logs"), moto.client("lambda"), moto.client("events")
    found = {
        "objects": objects(moto),
        "instances": sorted(
            (i["InstanceId"], i["State"]["Name"], str(i["LaunchTime"]))
            for r in ec2.describe_instances()["Reservations"]
            for i in r["Instances"]
        ),
        "vpcs": _names(ec2.describe_vpcs, "Vpcs", "VpcId"),
        "subnets": _names(ec2.describe_subnets, "Subnets", "SubnetId"),
        "groups": _names(ec2.describe_security_groups, "SecurityGroups", "GroupId"),
        "volumes": _names(ec2.describe_volumes, "Volumes", "VolumeId"),
        "route tables": _names(ec2.describe_route_tables, "RouteTables", "RouteTableId"),
        "gateways": _names(ec2.describe_internet_gateways, "InternetGateways", "InternetGatewayId"),
        "roles": {
            r["RoleName"]: sorted(iam.list_role_policies(RoleName=r["RoleName"])["PolicyNames"])
            for r in iam.list_roles()["Roles"]
        },
        "profiles": _names(iam.list_instance_profiles, "InstanceProfiles", "InstanceProfileName"),
        "topics": _names(sns.list_topics, "Topics", "TopicArn"),
        "subscriptions": _names(sns.list_subscriptions, "Subscriptions", "SubscriptionArn"),
        "budgets": sorted(
            b["BudgetName"]
            for b in moto.client("budgets").describe_budgets(AccountId=ACCOUNT)["Budgets"]
        ),
        "log groups": _names(logs.describe_log_groups, "logGroups", "logGroupName"),
        "metric filters": _names(logs.describe_metric_filters, "metricFilters", "filterName"),
        "functions": sorted(
            (f["FunctionName"], f["CodeSha256"]) for f in lam.list_functions()["Functions"]
        ),
        "rules": _names(events.list_rules, "Rules", "Name"),
        "alarms": _names(moto.client("cloudwatch").describe_alarms, "MetricAlarms", "AlarmName"),
        "parameters": _names(moto.client("ssm").describe_parameters, "Parameters", "Name"),
        "tables": moto.client("dynamodb").list_tables()["TableNames"],
        "pools": sorted(
            p["Id"] for p in moto.client("cognito-idp").list_user_pools(MaxResults=10)["UserPools"]
        ),
        "distributions": sorted(
            d["Id"]
            for d in moto.client("cloudfront").list_distributions()["DistributionList"]["Items"]
        ),
        "apis": _names(moto.client("apigatewayv2").get_apis, "Items", "ApiId"),
    }
    return json.dumps(found, sort_keys=True, default=str)


def make_shims(folder: Path, records: Path) -> Path:
    """Stand-ins for the programs `up` starts, which write their arguments and environment to a
    file and then run the real program."""
    folder.mkdir()
    records.mkdir()
    for name in ("git", "tofu", "node", "npm", "uv", "zip"):
        real = shutil.which(name)
        assert real
        shim = folder / name
        shim.write_text(
            f'#!/bin/bash\n{{ echo "ARGS: $*"; env; }} >"{records}/{name}.$$"\nexec "{real}" "$@"\n'
        )
        shim.chmod(0o755)
    return folder
