"""What the screen says about the worker machine, the model provider key, and what they cost."""

from dataclasses import dataclass
from decimal import Decimal

from relay_cloud import prices, sentences
from relay_cloud.beat import WAIT_SECONDS
from relay_cloud.plans import Plan
from relay_cloud.provider_key import PARAMETER
from relay_cloud.release import REPOSITORY
from relay_domain.commandline import from_checkout

ALARM = "aws_cloudwatch_metric_alarm"
BUDGET = "aws_budgets_budget"
MACHINE_TYPES = ("aws_instance", "aws_ebs_volume", ALARM)
KEY_STORE, KEY_KEEP, KEY_REPLACE = "store", "keep", "replace"


@dataclass(frozen=True)
class WorkerFacts:
    worker: prices.Worker
    kept: bool
    head: str
    key: str
    vcpu_quota: Decimal | None = None
    vcpus_in_use: int = 0
    vcpus_needed: int = 2


def _machine(facts: WorkerFacts) -> list[str]:
    worker = facts.worker
    shape = prices.size(worker.instance_type)
    size = worker.instance_type + (f" ({shape})" if shape else "")
    where = f"in {worker.zone}, with a {worker.data_volume_gb} GB data volume"
    if facts.kept:
        return [
            f"  Worker machine: already there, a {size} {where}. I leave it, its disks and the "
            f"release it runs ({worker.release[:12]}) alone. {sentences.here(start=True)} is at "
            f"{facts.head[:12]}; to move the worker to it, run `{from_checkout('cloud update')}`.",
        ]
    lines = [
        f"  Worker machine: a {size} {where}, installing release {worker.release[:12]} of "
        f"github.com/{REPOSITORY} main, which is {sentences.here()}'s commit.",
    ]
    if facts.vcpu_quota is not None:
        lines.append(
            f"    Quota: this account allows {facts.vcpu_quota.normalize():f} vCPUs of standard instances here, "
            f"{facts.vcpus_in_use} in use, and the machine needs {facts.vcpus_needed}."
        )
    return lines


def _key(facts: WorkerFacts) -> str:
    where = f"{PARAMETER} in Parameter Store, encrypted with the account's default key"
    if facts.key == KEY_KEEP:
        return f"  Provider key: the one already at {PARAMETER} stays. I never read it."
    verb = "replace the one at" if facts.key == KEY_REPLACE else "store it at"
    text = (
        f"  Provider key: after you type yes I {verb} {where}. It goes nowhere else: not a "
        "variable, a file, the state or a log."
    )
    if facts.key == KEY_REPLACE:
        text += " A worker that is running keeps the old key until it next starts."
    return text


def lines(facts: WorkerFacts, *, by_up: bool = True) -> list[str]:
    """`by_up` is False when the owner applies the machine from their own stack, so this command
    makes nothing and waits for nothing."""
    out = [*_machine(facts), _key(facts)]
    out.append(
        "  When it runs: it starts when a run needs it, from a check every 5 minutes and when "
        "you submit work, and it powers itself off after about 10 minutes with nothing to do."
    )
    if not facts.kept:
        out.append(
            (
                "  It starts right away, as soon as it is made, to set itself up; that first start "
                "bills like any other."
            )
            if by_up
            else (
                "  When you apply the block it starts right away, as soon as it is made, to set "
                "itself up; that first start bills like any other."
            )
        )
        if by_up:
            out.append(
                f"  After the apply I wait for its first beat, for up to {WAIT_SECONDS // 60} "
                "minutes. Ctrl-C then is safe; run me again to look again."
            )
    return out


def cost(facts: WorkerFacts, plan: Plan, region: str) -> list[str]:
    alarms = sum(1 for t in plan.types.values() if t == ALARM)
    worker = facts.worker
    awake = prices.awake_per_hour(worker.instance_type)
    machine = prices.hourly(worker.instance_type)
    out = [
        (
            f"Worker, while awake: {prices.money(awake)} an hour ({prices.money(machine)} for the "
            f"{worker.instance_type}, {prices.money(prices.PUBLIC_IPV4_HOURLY)} for its public "
            f"IPv4 address), or {prices.money(awake * prices.HOURS_PER_MONTH)} for a month it "
            "never slept."
            if awake is not None and machine is not None
            else f"Worker, while awake: price not known for {worker.instance_type}."
        ),
        f"Worker, while stopped: {prices.money(prices.stopped_per_month(worker.data_volume_gb))} a month for the "
        f"disks ({worker.data_volume_gb} GB data and {prices.ROOT_VOLUME_GB} GB root, gp3 at "
        f"{prices.money(prices.GP3_GB_MONTH)} a GB-month). They bill every day, awake or not.",
    ]
    if worker.instance_type.startswith("t4g."):
        out.append(
            "CPU credits: a t4g runs in unlimited mode, so use above its baseline for long "
            f"enough is billed at {prices.money(prices.CPU_CREDIT_VCPU_HOUR)} per vCPU-hour "
            "on top of the hourly price."
        )
    if alarms:
        total = prices.money(prices.ALARM_MONTH * alarms)
        out.append(
            f"CloudWatch alarms: {alarms} at {prices.money(prices.ALARM_MONTH)} a month, {total}."
        )
    if any(a.startswith(f"{ALARM}.worker_memory_low") for a in plan.types):
        metrics = prices.CUSTOM_METRIC_MONTH * prices.HOST_METRICS
        puts = prices.PUT_REQUEST * prices.PUTS_PER_HOUR * prices.HOURS_PER_MONTH
        out.append(
            f"Host metrics: {prices.HOST_METRICS} at {prices.money(prices.CUSTOM_METRIC_MONTH)} a "
            f"month, {prices.money(metrics)}, and up to {prices.money(puts)} a month for one "
            "call a minute while awake."
        )
    note = f"These are AWS list prices for {prices.REGION}, as of {prices.DATE}."
    if region != prices.REGION:
        note += (
            f" This install is in {region}, where they can differ; these are for {prices.REGION}."
        )
    return [*out, note]


def limit_command(prefix: str) -> str:
    named = "" if prefix == "relay" else f" --name-prefix {prefix}"
    return f"{from_checkout('cloud limit')} --month-usd USD{named}"


def limits(email: str, month_limit: str, plan: Plan, *, kept: bool, prefix: str) -> list[str]:
    out = [
        f"Limit on model spend: ${month_limit} a month. The worker counts what the models cost "
        "through its own gateway, reserving the most a request can cost before it is sent, and "
        "holds every run when the month cannot fund the next one.",
    ]
    if kept:
        out[0] = (
            f"Limit on model spend: The API reports ${month_limit}; the worker keeps the limit "
            "in its Parameter Store setting /relay/config/month_limit_usd, which `up` sets once "
            f"and `{limit_command(prefix)}` changes. The worker counts what the models cost through "
            "its own gateway and holds every run when the month cannot fund the next one."
        )
    out += [
        "That limit does not cover anything else that uses the same provider key, the "
        "provider's own billing, or AWS charges. Set a limit with the provider too.",
    ]
    if any(t == BUDGET for t in plan.types.values()):
        out.append(
            f"AWS budget: ${prices.BUDGET_USD} a month for the whole account, not only relay. "
            f"It emails {email} at 80 percent of actual spend and 100 percent of forecast "
            "spend. It stops nothing."
        )
    return out
