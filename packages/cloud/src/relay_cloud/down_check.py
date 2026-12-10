"""The last check of a removal: what is still in the account, read from AWS by the ids the removal
recorded and by the names the install uses. It does not use OpenTofu or the state."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import down_params, existing
from relay_cloud.aws import CERTIFICATE_REGION, Connection
from relay_cloud.errors import CloudError

GONE = {
    "ResourceNotFoundException",
    "NotFoundException",
    "NoSuchEntity",
    "NoSuchDistribution",
    "NoSuchBucket",
    "NotFound",
    "404",
    "InvalidInstanceID.NotFound",
    "InvalidVolume.NotFound",
    "InvalidVpcID.NotFound",
}
SLOW = ("aws_iam_role", "aws_iam_instance_profile", "aws_cloudfront_distribution")
ATTEMPTS = 3
PAUSE = 20.0


@dataclass(frozen=True)
class Result:
    left: list[str] = field(default_factory=list)
    kinds: int = 0

    @property
    def clean(self) -> bool:
        return not self.left


def present(call: Callable[[], Any]) -> bool:
    """False when AWS says the thing is not there. Anything else it says is not an answer."""
    try:
        return bool(call())
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code")) in GONE:
            return False
        raise CloudError(
            f"I couldn't check what is left in the account ({error.response.get('Error', {}).get('Code')}). "
            "Allow the profile to read it and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach AWS to check what is left ({type(error).__name__}). Run me again."
        ) from None


def _live_instance(ec2: Any, ident: str) -> bool:
    found = ec2.describe_instances(InstanceIds=[ident])["Reservations"]
    return any(i["State"]["Name"] != "terminated" for r in found for i in r["Instances"])


def _rule(events: Any, ident: str) -> bool:
    events.describe_rule(Name=ident.rsplit("/", 1)[-1])
    return True


def _log_group(logs: Any, ident: str) -> bool:
    found = logs.describe_log_groups(logGroupNamePrefix=ident)["logGroups"]
    return any(g["logGroupName"] == ident for g in found)


def _alarm(cloudwatch: Any, ident: str) -> bool:
    return bool(cloudwatch.describe_alarms(AlarmNames=[ident])["MetricAlarms"])


def _budget(budgets: Any, account: str, ident: str) -> bool:
    budgets.describe_budget(AccountId=account, BudgetName=ident.split(":", 1)[-1])
    return True


def _checks(connection: Connection, account: str) -> dict[str, tuple[str, Callable[[str], bool]]]:
    c = connection.client
    s3, ec2 = c("s3"), c("ec2")
    certificates = replace(connection, region=CERTIFICATE_REGION).client("acm")
    return {
        "aws_acm_certificate": (
            "the certificate",
            lambda i: bool(certificates.describe_certificate(CertificateArn=i)),
        ),
        "aws_lambda_function": (
            "the function",
            lambda i: bool(c("lambda").get_function(FunctionName=i)),
        ),
        "aws_dynamodb_table": (
            "the table",
            lambda i: bool(c("dynamodb").describe_table(TableName=i)),
        ),
        "aws_s3_bucket": (
            "the bucket",
            lambda i: bool(s3.head_bucket(Bucket=i, ExpectedBucketOwner=account)),
        ),
        "aws_cloudfront_distribution": (
            "the distribution",
            lambda i: bool(c("cloudfront").get_distribution(Id=i)),
        ),
        "aws_cognito_user_pool": (
            "the user pool",
            lambda i: bool(c("cognito-idp").describe_user_pool(UserPoolId=i)),
        ),
        "aws_apigatewayv2_api": (
            "the HTTP API",
            lambda i: bool(c("apigatewayv2").get_api(ApiId=i)),
        ),
        "aws_iam_role": ("the IAM role", lambda i: bool(c("iam").get_role(RoleName=i))),
        "aws_iam_instance_profile": (
            "the instance profile",
            lambda i: bool(c("iam").get_instance_profile(InstanceProfileName=i)),
        ),
        "aws_instance": ("the machine", lambda i: _live_instance(ec2, i)),
        "aws_ebs_volume": (
            "the volume",
            lambda i: bool(ec2.describe_volumes(VolumeIds=[i])["Volumes"]),
        ),
        "aws_vpc": ("the network", lambda i: bool(ec2.describe_vpcs(VpcIds=[i])["Vpcs"])),
        "aws_sns_topic": ("the topic", lambda i: bool(c("sns").get_topic_attributes(TopicArn=i))),
        "aws_cloudwatch_event_rule": ("the schedule", lambda i: _rule(c("events"), i)),
        "aws_cloudwatch_log_group": ("the log group", lambda i: _log_group(c("logs"), i)),
        "aws_cloudwatch_metric_alarm": ("the alarm", lambda i: _alarm(c("cloudwatch"), i)),
        "aws_budgets_budget": ("the budget", lambda i: _budget(c("budgets"), account, i)),
    }


def _snapshots(ec2: Any, ident: str) -> bool:
    found = ec2.describe_snapshots(
        OwnerIds=["self"], Filters=[{"Name": "volume-id", "Values": [ident]}]
    )
    return bool(found["Snapshots"])


def _extra(connection: Connection, things: list[list[str]]) -> list[str]:
    """What an id alone does not show: a snapshot of a recorded volume, which anyone may have
    made."""
    ec2 = connection.client("ec2")
    left: list[str] = []
    for kind, ident in things:
        if kind == "aws_ebs_volume" and present(partial(_snapshots, ec2, ident)):
            left.append(f"a snapshot of the volume {ident}")
    return left


def _aws_things(
    connection: Connection, account: str, things: list[list[str]]
) -> tuple[list[str], int]:
    checks = _checks(connection, account)
    left: list[str] = []
    kinds: set[str] = set()
    for kind, ident in things:
        if kind not in checks or not ident:
            continue
        kinds.add(kind)
        label, exists = checks[kind]
        if present(partial(exists, ident)):
            left.append(f"{label} {ident}")
    return [*left, *_extra(connection, things)], len(kinds)


def look(
    connection: Connection,
    account: str,
    prefix: str,
    things: list[list[str]],
    keep_app_key: bool,
    sleep: Callable[[float], None] = time.sleep,
    leave: frozenset[str] = frozenset(),
) -> Result:
    """Everything recorded, by id; the names the install uses; and every parameter under /relay/
    except the App's pair when it was kept. The IAM and CloudFront kinds are looked at again
    after a pause, because they are slow to disappear."""
    left: list[str] = []
    kinds = 0
    slow = [ident for kind, ident in things if kind in SLOW and ident]
    for attempt in range(ATTEMPTS):
        left, kinds = _aws_things(connection, account, things)
        if not any(ident in text for ident in slow for text in left) or attempt + 1 == ATTEMPTS:
            break
        sleep(PAUSE)
    left += [
        label
        for _, key, label in existing.look(connection, prefix).owned()
        if not any(key in text for text in left)
    ]
    kept = {*(down_params.APP if keep_app_key else ()), *leave}
    left += [
        f"the parameter {n}" for n in down_params.names(connection.client("ssm")) if n not in kept
    ]
    return Result(sorted(set(left)), kinds + 1)
