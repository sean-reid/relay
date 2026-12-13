"""What the install tests share: the arguments, the state they read, and the install they start from."""

import dataclasses
import json
import subprocess
from pathlib import Path

from aws_sandbox import REGION, Sandbox
from relay_cloud import bucket
from stand_in_world import ACCOUNT, Moto, Result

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
SUBSCRIPTION = "aws_sns_topic_subscription.owner_email"


@dataclasses.dataclass
class Installed:
    moto: Moto
    sandbox: Sandbox
    first: Result


def head() -> str:
    root = Path(__file__).resolve().parents[4]
    done = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def cloud_dir(sandbox: Sandbox) -> Path:
    return sandbox.home / ".relay" / "cloud" / f"{ACCOUNT}-{REGION}-relay"


def platform_state(moto: Moto) -> str:
    body = moto.client("s3").get_object(Bucket=STATE_BUCKET, Key="platform/terraform.tfstate")
    return str(body["Body"].read().decode())


def set_taint(moto: Moto, address: str, on: bool) -> None:
    document = json.loads(platform_state(moto))
    kind, name = address.split(".", 1)
    for resource in document["resources"]:
        if resource["type"] == kind and resource["name"] == name:
            for instance in resource["instances"]:
                if on:
                    instance["status"] = "tainted"
                else:
                    instance.pop("status", None)
    moto.client("s3").put_object(
        Bucket=STATE_BUCKET, Key="platform/terraform.tfstate", Body=json.dumps(document).encode()
    )


def subscription_arns(moto: Moto) -> list[str]:
    sns = moto.client("sns")
    topic = sns.list_topics()["Topics"][0]["TopicArn"]
    found = sns.list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
    return [s["SubscriptionArn"] for s in found]


def finish_line(output: str) -> str:
    marks = ("Finish:", "Kept as it is:")
    return next(line for line in output.splitlines() if line.strip().startswith(marks))


LOGIN_COMMAND = (
    "`uv run agentctl login` in this folder so this computer can submit work. "
    "It opens your browser."
)
LOGIN_LINE = f"Run {LOGIN_COMMAND}"
FIRST_RUN_CLOSING = (
    "First, sign in at the dashboard and set your password.\n"
    f"Then run {LOGIN_COMMAND}\n"
    "Then run /handoff in a project."
)
