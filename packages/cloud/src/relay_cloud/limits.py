"""What the account lets the worker use, read before the owner is asked to say yes: a zone that
offers the instance type, and vCPU quota for it. Read-only."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

STANDARD_QUOTA = "L-1216C47A"
STANDARD_FAMILIES = "acdhimrtz"
NO_QUOTA = {"NoSuchResourceException"}


@dataclass(frozen=True)
class Placement:
    zone: str
    vcpus: int
    quota: Decimal | None
    in_use: int


def _denied(what: str, error: Exception) -> CloudError:
    code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
    return CloudError(
        f"I couldn't check {what}, because AWS answered {code or type(error).__name__}. I changed "
        "nothing. Allow the profile to read it and run me again; I won't go on without looking."
    )


def _zones(ec2: Any, instance_type: str) -> list[str]:
    """The zones that offer the type, among those open to every account, in name order."""
    open_zones = ec2.describe_availability_zones(
        Filters=[
            {"Name": "state", "Values": ["available"]},
            {"Name": "opt-in-status", "Values": ["opt-in-not-required"]},
        ]
    )["AvailabilityZones"]
    offered: set[str] = set()
    pages = ec2.get_paginator("describe_instance_type_offerings").paginate(
        LocationType="availability-zone",
        Filters=[{"Name": "instance-type", "Values": [instance_type]}],
    )
    for page in pages:
        offered |= {o["Location"] for o in page["InstanceTypeOfferings"]}
    return sorted(z["ZoneName"] for z in open_zones if z["ZoneName"] in offered)


def _described(ec2: Any, types: list[str]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for start in range(0, len(types), 100):
        found += ec2.describe_instance_types(InstanceTypes=types[start : start + 100])[
            "InstanceTypes"
        ]
    return found


def _vcpus(ec2: Any, types: list[str]) -> dict[str, int]:
    return {
        item["InstanceType"]: int(item["VCpuInfo"]["DefaultVCpus"])
        for item in _described(ec2, types)
    }


def _running(ec2: Any, sizes: dict[str, int]) -> int:
    """vCPUs of the standard-family instances that are running or starting."""
    types: list[str] = []
    pages = ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["pending", "running"]}]
    )
    for page in pages:
        types += [i["InstanceType"] for r in page["Reservations"] for i in r["Instances"]]
    standard = [t for t in types if t[0] in STANDARD_FAMILIES]
    known = {**sizes, **_vcpus(ec2, sorted(set(standard) - set(sizes)))}
    return sum(known[t] for t in standard)


def _quota(connection: Connection) -> Decimal | None:
    quotas = connection.client("service-quotas")
    try:
        try:
            got = quotas.get_service_quota(ServiceCode="ec2", QuotaCode=STANDARD_QUOTA)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") not in NO_QUOTA:
                raise
            got = quotas.get_aws_default_service_quota(ServiceCode="ec2", QuotaCode=STANDARD_QUOTA)
    except (ClientError, BotoCoreError) as error:
        raise _denied("the vCPU quota", error) from None
    return Decimal(str(got["Quota"]["Value"]))


def check(connection: Connection, instance_type: str, kept_zone: str | None = None) -> Placement:
    """The zone to use, and whether the account's quota has room for the machine."""
    if instance_type[0] not in STANDARD_FAMILIES:
        raise CloudError(f"I don't know which vCPU quota {instance_type} counts against.")
    ec2 = connection.client("ec2")
    try:
        zones = _zones(ec2, instance_type)
        [described] = _described(ec2, [instance_type])
        sizes = {instance_type: int(described["VCpuInfo"]["DefaultVCpus"])}
        used = _running(ec2, sizes)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "InvalidInstanceType":
            raise CloudError(
                f"{instance_type} is not an instance type in {connection.region}. I changed "
                "nothing. Pick one that is, such as t4g.large or r7g.large."
            ) from None
        raise _denied("which zones offer the machine", error) from None
    except BotoCoreError as error:
        raise _denied("which zones offer the machine", error) from None
    if described["ProcessorInfo"]["SupportedArchitectures"] != ["arm64"]:
        raise CloudError(
            f"{instance_type} does not run arm64, which the worker needs. I changed nothing. "
            "Pick a Graviton type, such as t4g.large or r7g.large."
        )
    where = kept_zone or (zones[0] if zones else None)
    if kept_zone and kept_zone not in zones:
        raise CloudError(
            f"The worker's subnet or data volume is already in {kept_zone}, which does not offer "
            f"{instance_type} in {connection.region}, and a volume cannot move to another zone. "
            "I changed nothing. Whether a zone has capacity right now is not something I can "
            "read: if the apply fails for lack of it, run me again later."
        )
    if where is None or where not in zones:
        raise CloudError(
            f"{'The zone ' + where if where else 'No zone'} in {connection.region} offers "
            f"{instance_type}. I changed nothing. Use another region with --region."
        )
    needed, quota = sizes[instance_type], _quota(connection)
    if quota is not None and quota - used < needed:
        raise CloudError(
            f"This account's quota for running standard instances is {quota} vCPUs in "
            f"{connection.region}, with {used} in use, and {instance_type} needs {needed}. "
            "A new account often starts low. I changed nothing. Ask for more under Service "
            "Quotas (Amazon EC2, Running On-Demand Standard instances), which can take a day, "
            "and run me again."
        )
    return Placement(where, needed, quota, used)
