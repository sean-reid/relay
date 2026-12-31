"""The screen the owner reads before typing yes."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from relay_cloud import advice, hourly_limit, plans, worker_screen
from relay_cloud.advice import UNSET, Scope
from relay_cloud.costs import cost_lines
from relay_cloud.plans import Plan
from relay_cloud.worker_screen import WorkerFacts

WORKER_TYPES = (
    "aws_instance",
    "aws_ebs_volume",
    "aws_volume_attachment",
    "aws_vpc",
    "aws_subnet",
    "aws_internet_gateway",
    "aws_route_table",
    "aws_route_table_association",
    "aws_security_group",
    "aws_default_security_group",
)


def _dashboard(type_: str, address: str) -> bool:
    return type_.startswith(("aws_cloudfront_", "aws_acm_")) or (
        type_.startswith("aws_s3_bucket") and address.endswith(".dashboard")
    )


GROUPS: tuple[tuple[str, str, Callable[[str, str], bool]], ...] = (
    (
        "Worker",
        "the machine, its data volume and a network with no inbound access",
        lambda t, a: t in WORKER_TYPES,
    ),
    (
        "Images",
        "a private registry for the sandbox images and the build project that fills it",
        lambda t, a: t.startswith(("aws_ecr_", "aws_codebuild_")),
    ),
    ("Dashboard", "a CloudFront site and the bucket behind it", _dashboard),
    (
        "Sign-in",
        "a Cognito user pool, its login pages and two app clients",
        lambda t, a: t.startswith("aws_cognito_"),
    ),
    (
        "API",
        "Lambda functions behind an HTTP API, with their log groups and alarms",
        lambda t, a: t.startswith(("aws_lambda_", "aws_apigatewayv2_", "aws_cloudwatch_")),
    ),
    (
        "Data",
        "a DynamoDB table and the S3 buckets for reports, inputs and evidence",
        lambda t, a: t.startswith(("aws_dynamodb_", "aws_s3_")),
    ),
    (
        "Access",
        "IAM roles and policies for the API, the controller, the worker and the other functions",
        lambda t, a: t.startswith("aws_iam_"),
    ),
    ("Notices", "SNS topics that email you", lambda t, a: t.startswith("aws_sns_")),
    (
        "Settings",
        "Parameter Store entries the worker reads when it starts",
        lambda t, a: t == "aws_ssm_parameter",
    ),
    ("Budget", "an AWS budget that emails you", lambda t, a: t == "aws_budgets_budget"),
    ("Names", "a random suffix for globally unique names", lambda t, a: t.startswith("random_")),
)


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    profile: str | None
    caller: str
    prefix: str
    email: str
    month_limit: str
    state_bucket: str
    bucket_plan: Plan | None
    plan: Plan
    dashboard_files: int
    user_missing: bool
    package_bytes: int | None = None
    broker_bytes: int | None = None
    store_settings: bool = False
    invalidate: bool = False
    env_line: str | None = None
    finish: list[str] = field(default_factory=list)
    worker: WorkerFacts | None = None
    republish: bool = False
    dashboard_domain: str = ""
    dashboard_domain_live: bool = False
    advice: tuple[str, ...] = ()
    advice_was: tuple[str, ...] = ()
    advice_scope: Scope = UNSET
    advice_scope_was: Scope = UNSET
    token_limit: int = hourly_limit.DEFAULT
    token_limit_was: int = hourly_limit.DEFAULT
    app_lines: list[str] = field(default_factory=list)


def _domain_line(domain: str) -> str:
    return (
        f"  Dashboard host name: {domain}, with a free certificate for it in us-east-1. The "
        f"dashboard is served on {domain} only after you add two DNS records at your DNS host: "
        "one that lets AWS issue the certificate, which I print and then wait for, and one that "
        f"points {domain} at CloudFront, which I print at the end, after a second apply that "
        "switches the dashboard over. Until then it stays on its CloudFront address."
    )


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def groups(plan: Plan) -> list[str]:
    counts: Counter[str] = Counter()
    other: Counter[str] = Counter()
    for address, type_ in plan.types.items():
        for title, _, matches in GROUPS:
            if matches(type_, address):
                counts[title] += 1
                break
        else:
            other[type_] += 1
    lines = []
    for title, description, _ in GROUPS:
        if counts[title]:
            lines.append(f"  {title}: {description} ({_count(counts[title], 'resource')})")
    for type_, count in sorted(other.items()):
        lines.append(f"  Other: {type_} ({count})")
    return lines


def _changes(plan: Plan) -> str:
    creates, updates = plan.of("create"), plan.of("update")
    replaced = [a for a, actions in plan.changes.items() if set(actions) == {"create", "delete"}]
    deleted = plan.of("delete")
    if replaced or deleted:
        return (
            f"{len(creates)} to create, {len(updates)} to update in place, "
            f"{len(replaced)} to replace, {len(deleted)} to delete"
        )
    return f"{len(creates)} to create, {len(updates)} to update in place, 0 to delete"


def _updated(plan: Plan) -> list[str]:
    updates = plan.of("update")
    if not updates:
        return []
    lines = ["  Updated in place:"]
    for address in updates[:6]:
        attributes = ", ".join(plan.changed.get(address, [])[:6])
        lines.append(f"    {address}" + (f" ({attributes})" if attributes else ""))
    if len(updates) > 6:
        lines.append(f"    and {len(updates) - 6} more")
    return lines


RESTORED = {
    ("aws_cloudwatch_event_rule", "state"): "the schedule that wakes the worker is turned off, "
    "and goes back on",
    ("aws_lambda_function", "reserved_concurrent_executions"): "the lifecycle function is held at "
    "zero, and goes back to unreserved",
    ("aws_dynamodb_table", "deletion_protection_enabled"): "the table's deletion protection is "
    "off, and goes back on",
    ("aws_cognito_user_pool", "deletion_protection"): "the login's deletion protection is off, "
    "and goes back on",
    ("aws_cognito_user_pool", "admin_create_user_config"): "the login's sign-up setting is put "
    "back as it was",
    ("aws_cognito_user_pool", "mfa_configuration"): "the login's multi-factor setting is put "
    "back as it was",
    ("aws_cognito_user_pool", "software_token_mfa_configuration"): "the login's authenticator app "
    "is put back as it was",
    ("aws_cognito_user_pool", "password_policy"): "the login's password policy is put back as "
    "it was",
}


def _restored(plan: Plan) -> list[str]:
    """In words, what an update of this kind undoes, for a removal that was cancelled."""
    said = []
    for address in plan.of("update"):
        for attribute in plan.changed.get(address, []):
            text = RESTORED.get((plan.types[address], attribute))
            if text and text not in said:
                said.append(text)
    if not said:
        return []
    return ["  That puts back what a cancelled removal turned off:", *(f"    {t}" for t in said)]


def _emails(facts: Facts) -> list[str]:
    parts = []
    if facts.user_missing:
        parts.append("a temporary password from Cognito")
    emails = facts.plan.emails()
    if emails:
        parts.append(
            "an SNS subscription to confirm"
            if len(emails) == 1
            else f"{len(emails)} SNS subscriptions to confirm"
        )
    if not parts:
        return []
    return ["", f"Emails to {facts.email}: " + " and ".join(parts) + "."]


def render(facts: Facts) -> str:
    who = facts.profile or "the default credentials"
    lines = [
        "",
        f"Account {facts.account}, region {facts.region}, using {who} ({facts.caller}).",
        "",
        "I will make these changes:",
    ]
    changing = set(facts.plan.changes) | set(facts.bucket_plan.changes if facts.bucket_plan else ())
    finishing = [plans.bare(a) for a in facts.finish if plans.bare(a) in changing]
    kept = [plans.bare(a) for a in facts.finish if plans.bare(a) not in changing]
    if finishing:
        lines.append(f"  Finish: {', '.join(finishing)}, which an earlier run left half made.")
    if kept:
        lines.append(
            f"  Kept as it is: {', '.join(kept)}, which an earlier run left half made. Nothing "
            "is done to it in AWS; only the mark that it was left half made is cleared."
        )
    if facts.bucket_plan is not None and not facts.bucket_plan.empty:
        lines.append(
            f"  State bucket: {facts.state_bucket}, versioned, encrypted and private "
            f"({_changes(facts.bucket_plan)})"
        )
        lines += _updated(facts.bucket_plan)
    if facts.plan.moved:
        lines.append(f"  {plans.moves_line(facts.plan.moved)}")
    if facts.plan.empty:
        lines.append("  Nothing in the platform changes.")
    else:
        lines += groups(facts.plan)
        lines.append(f"  Platform: {_changes(facts.plan)}.")
        lines += _updated(facts.plan)
        lines += _restored(facts.plan)
    if facts.worker is not None:
        lines += worker_screen.lines(facts.worker)
    if facts.package_bytes:
        size = f"{facts.package_bytes / 1048576:.1f} MB"
        lines.append(f"  API package: upload it ({size}) to the state bucket, in parts.")
    if facts.broker_bytes:
        size = f"{facts.broker_bytes / 1048576:.1f} MB"
        lines.append(f"  Token function package: upload it ({size}) the same way.")
    if facts.store_settings:
        lines.append("  Settings: store your answers, with no secret, in the state bucket.")
    if facts.dashboard_files:
        lines.append(f"  Dashboard: upload {_count(facts.dashboard_files, 'file')}.")
    if facts.dashboard_domain and not facts.dashboard_domain_live:
        lines.append(_domain_line(facts.dashboard_domain))
    if facts.advice or facts.advice_was:
        lines.append(
            f"  Advice repositories: {advice.text(facts.advice)}"
            + (
                f", from {advice.text(facts.advice_was)}"
                if facts.advice_was and facts.advice != facts.advice_was
                else ""
            )
            + "."
        )
    lines += [f"  {line}" for line in advice.lines(facts.advice_scope, facts.advice_scope_was)]
    if facts.token_limit != facts.token_limit_was:
        lines.append(f"  Token limit: {facts.token_limit} an hour, from {facts.token_limit_was}.")
    if any(
        facts.plan.types[a] == "aws_acm_certificate" and "delete" in actions
        for a, actions in facts.plan.changes.items()
    ):
        lines.append(
            "  Certificate: the one that is there is replaced or removed. Nothing serves it yet."
        )
    if facts.invalidate:
        lines.append("  Dashboard cache: clear it, since the last upload was not followed by one.")
    if facts.republish:
        lines.append(
            "  API settings: the API's environment changes, so I publish its function again and "
            "move the live alias to it, with a health check and a rollback."
        )
    if facts.user_missing:
        lines.append(f"  Login: create the user {facts.email}.")
    if facts.env_line:
        lines.append(f"  {facts.env_line}")
    lines += facts.app_lines
    lines += ["", "Cost:"]
    lines += [
        f"  {line}"
        for line in cost_lines(
            [p for p in (facts.bucket_plan, facts.plan) if p],
            frozenset(worker_screen.MACHINE_TYPES) if facts.worker else frozenset(),
        )
    ]
    if facts.worker is not None:
        lines += [
            f"  {line}" for line in worker_screen.cost(facts.worker, facts.plan, facts.region)
        ]
        lines += [
            "",
            *worker_screen.limits(
                facts.email,
                facts.month_limit,
                facts.plan,
                kept=facts.worker.kept,
                prefix=facts.prefix,
            ),
        ]
    else:
        lines += ["", f"Month limit on model spend: ${facts.month_limit}."]
    lines += [
        *_emails(facts),
        "",
        "Nothing has been changed in AWS so far, apart from the free managed key described above "
        "if your account had none.",
    ]
    return "\n".join(lines)
