"""The EC2, SSM, and SNS calls a tick makes: short timeouts, two attempts, and the tick's deadline."""

import re
from dataclasses import dataclass
from typing import Any, NamedTuple

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from relay_lifecycle.deadline import bound_attempt, refuse_late_call
from relay_lifecycle.decide import Instance, State

CONFIG = Config(connect_timeout=1, read_timeout=3, retries={"total_max_attempts": 2})
GONE = {"InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"}
WRONG_STATE = "IncorrectInstanceState"


class Started(NamedTuple):
    """What a start call came to. `error` is None when EC2 accepted it. `settles` says the next
    tick will find out what happened: the machine was already moving, or the answer never came."""

    error: str | None
    settles: bool = False


@dataclass(frozen=True)
class Aws:
    ec2: Any
    ssm: Any
    sns: Any

    def parameter(self, name: str) -> str | None:
        """The parameter's value, None when there is none."""
        try:
            return str(self.ssm.get_parameter(Name=name)["Parameter"]["Value"])
        except ClientError as error:
            if error.response["Error"]["Code"] == "ParameterNotFound":
                return None
            raise

    def instance(self, instance_id: str | None) -> Instance:
        if not instance_id:
            return Instance(State.NONE)
        try:
            found = self.ec2.describe_instances(InstanceIds=[instance_id])
        except ClientError as error:
            if error.response["Error"]["Code"] in GONE:
                return Instance(State.NONE)
            raise
        instances = [item for part in found["Reservations"] for item in part["Instances"]]
        if not instances:
            return Instance(State.NONE)
        return Instance(State(instances[0]["State"]["Name"]), instances[0].get("LaunchTime"))

    def start(self, instance_id: str) -> Started:
        try:
            self.ec2.start_instances(InstanceIds=[instance_id])
        except ClientError as error:
            code = _code(error.response["Error"]["Code"])
            return Started(code, code == WRONG_STATE)
        except BotoCoreError as error:
            return Started(_code(type(error).__name__), True)
        return Started(None)

    def notify(self, topic_arn: str, text: str) -> None:
        self.sns.publish(TopicArn=topic_arn, Message=text)


def _code(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", text)[:60] or "unknown"


def bounded(client: Any) -> Any:
    """`client` with each call held to the tick's deadline."""
    client.meta.events.register("before-call.*.*", refuse_late_call)
    client.meta.events.register("before-send.*.*", bound_attempt)
    return client


def clients() -> Aws:
    session = boto3.session.Session()
    return Aws(*(bounded(session.client(name, config=CONFIG)) for name in ("ec2", "ssm", "sns")))
