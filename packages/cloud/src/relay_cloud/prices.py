"""The worker machine and what it costs. List prices for us-west-2 from the AWS price list files
(pricing.us-east-1.amazonaws.com/offers/v1.0/aws), which are the data behind these pages:
aws.amazon.com/ec2/pricing/on-demand, aws.amazon.com/ebs/pricing, aws.amazon.com/vpc/pricing
(public IPv4 addresses) and aws.amazon.com/cloudwatch/pricing."""

from dataclasses import dataclass
from decimal import Decimal

REGION = "us-west-2"
DATE = "3 December 2026"
INSTANCE_TYPE = "t4g.large"
INSTANCE_HOURLY = Decimal("0.0672")
PUBLIC_IPV4_HOURLY = Decimal("0.005")
GP3_GB_MONTH = Decimal("0.08")
ALARM_MONTH = Decimal("0.10")
CPU_CREDIT_VCPU_HOUR = Decimal("0.04")
DATA_VOLUME_GB = 64
ROOT_VOLUME_GB = 8
BUDGET_USD = 20
HOURS_PER_MONTH = 730
SIZE = "2 vCPU, 8 GB"


@dataclass(frozen=True)
class Worker:
    """The machine, as the screen describes it and the variables ask for it."""

    release: str
    zone: str
    instance_type: str = INSTANCE_TYPE
    data_volume_gb: int = DATA_VOLUME_GB


def awake_per_hour() -> Decimal:
    return INSTANCE_HOURLY + PUBLIC_IPV4_HOURLY


def stopped_per_month(data_gb: int = DATA_VOLUME_GB) -> Decimal:
    return (data_gb + ROOT_VOLUME_GB) * GP3_GB_MONTH


def money(amount: Decimal) -> str:
    """Two decimals for a dollar or more; below that, up to four, at least two."""
    if amount >= 1:
        return f"${amount.quantize(Decimal('0.01'))}"
    whole, fraction = f"{amount:.4f}".split(".")
    return f"${whole}.{fraction.rstrip('0').ljust(2, '0')}"
