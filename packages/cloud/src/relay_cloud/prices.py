"""The worker machine and what it costs. List prices for us-west-2 from the AWS price list files
(pricing.us-east-1.amazonaws.com/offers/v1.0/aws), which are the data behind these pages:
aws.amazon.com/ec2/pricing/on-demand, aws.amazon.com/ebs/pricing, aws.amazon.com/vpc/pricing
(public IPv4 addresses) and aws.amazon.com/cloudwatch/pricing. The instance table is the Linux,
shared-tenancy, on-demand rows of the AmazonEC2 file for us-west-2, version 20261210100456."""

from dataclasses import dataclass
from decimal import Decimal

MACHINES = {
    "c7g.2xlarge": (8, 16, "0.29"),
    "c7g.4xlarge": (16, 32, "0.58"),
    "c7g.large": (2, 4, "0.0725"),
    "c7g.xlarge": (4, 8, "0.145"),
    "c8g.2xlarge": (8, 16, "0.31904"),
    "c8g.4xlarge": (16, 32, "0.63808"),
    "c8g.large": (2, 4, "0.07976"),
    "c8g.xlarge": (4, 8, "0.15952"),
    "m7g.2xlarge": (8, 32, "0.3264"),
    "m7g.4xlarge": (16, 64, "0.6528"),
    "m7g.large": (2, 8, "0.0816"),
    "m7g.xlarge": (4, 16, "0.1632"),
    "m8g.2xlarge": (8, 32, "0.35904"),
    "m8g.4xlarge": (16, 64, "0.71808"),
    "m8g.large": (2, 8, "0.08976"),
    "m8g.xlarge": (4, 16, "0.17952"),
    "r7g.2xlarge": (8, 64, "0.4284"),
    "r7g.4xlarge": (16, 128, "0.8568"),
    "r7g.large": (2, 16, "0.1071"),
    "r7g.xlarge": (4, 32, "0.2142"),
    "r8g.2xlarge": (8, 64, "0.47128"),
    "r8g.4xlarge": (16, 128, "0.94256"),
    "r8g.large": (2, 16, "0.11782"),
    "r8g.xlarge": (4, 32, "0.23564"),
    "t4g.2xlarge": (8, 32, "0.2688"),
    "t4g.large": (2, 8, "0.0672"),
    "t4g.medium": (2, 4, "0.0336"),
    "t4g.xlarge": (4, 16, "0.1344"),
}
REGION = "us-west-2"
DATE = "3 December 2026"
INSTANCE_TYPE = "t4g.large"
INSTANCE_HOURLY = Decimal(MACHINES[INSTANCE_TYPE][2])
PUBLIC_IPV4_HOURLY = Decimal("0.005")
GP3_GB_MONTH = Decimal("0.08")
ALARM_MONTH = Decimal("0.10")
CUSTOM_METRIC_MONTH = Decimal("0.30")
HOST_METRICS = 6
PUT_REQUEST = Decimal("0.00001")
PUTS_PER_HOUR = 60
CPU_CREDIT_VCPU_HOUR = Decimal("0.04")
DATA_VOLUME_GB = 64
ROOT_VOLUME_GB = 8
BUDGET_USD = 20
HOURS_PER_MONTH = 730


@dataclass(frozen=True)
class Worker:
    """The machine, as the screen describes it and the variables ask for it."""

    release: str
    zone: str
    instance_type: str = INSTANCE_TYPE
    data_volume_gb: int = DATA_VOLUME_GB


def hourly(instance_type: str) -> Decimal | None:
    """The on-demand price an hour, None for a type this table does not hold."""
    found = MACHINES.get(instance_type)
    return Decimal(found[2]) if found else None


def size(instance_type: str) -> str | None:
    found = MACHINES.get(instance_type)
    return f"{found[0]} vCPU, {found[1]} GB" if found else None


def awake_per_hour(instance_type: str = INSTANCE_TYPE) -> Decimal | None:
    price = hourly(instance_type)
    return None if price is None else price + PUBLIC_IPV4_HOURLY


def stopped_per_month(data_gb: int = DATA_VOLUME_GB) -> Decimal:
    return (data_gb + ROOT_VOLUME_GB) * GP3_GB_MONTH


def money(amount: Decimal) -> str:
    """Two decimals for a dollar or more; below that, up to four, at least two."""
    if amount >= 1:
        return f"${amount.quantize(Decimal('0.01'))}"
    whole, fraction = f"{amount:.4f}".split(".")
    return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"
