"""The screen the owner reads before typing yes."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from relay_cloud.costs import cost_lines
from relay_cloud.plans import Plan


def _dashboard(type_: str, address: str) -> bool:
    return type_.startswith(("aws_cloudfront_", "aws_acm_")) or (
        type_.startswith("aws_s3_bucket") and address.endswith(".dashboard")
    )


GROUPS: tuple[tuple[str, str, Callable[[str, str], bool]], ...] = (
    ("Dashboard", "a CloudFront site and the bucket behind it", _dashboard),
    (
        "Sign-in",
        "a Cognito user pool, its login pages and two app clients",
        lambda t, a: t.startswith("aws_cognito_"),
    ),
    (
        "API",
        "a Lambda function behind an HTTP API, with its log groups",
        lambda t, a: t.startswith(("aws_lambda_", "aws_apigatewayv2_", "aws_cloudwatch_")),
    ),
    (
        "Data",
        "a DynamoDB table and the S3 buckets for reports, inputs and evidence",
        lambda t, a: t.startswith(("aws_dynamodb_", "aws_s3_")),
    ),
    (
        "Access",
        "IAM roles and policies for the API, the controller and the lifecycle function",
        lambda t, a: t.startswith("aws_iam_"),
    ),
    ("Notices", "an SNS topic that emails you", lambda t, a: t.startswith("aws_sns_")),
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
    store_settings: bool = False
    invalidate: bool = False
    env_line: str | None = None
    finish: list[str] = field(default_factory=list)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _groups(plan: Plan) -> list[str]:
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


def _emails(facts: Facts) -> list[str]:
    parts = []
    if facts.user_missing:
        parts.append("a temporary password from Cognito")
    creates = facts.plan.of("create")
    if any(facts.plan.types[a] == "aws_sns_topic_subscription" for a in creates):
        parts.append("an SNS subscription to confirm")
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
    finishing = [a for a in facts.finish if a in changing]
    kept = [a for a in facts.finish if a not in changing]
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
    if facts.plan.empty:
        lines.append("  Nothing in the platform changes.")
    else:
        lines += _groups(facts.plan)
        lines.append(f"  Platform: {_changes(facts.plan)}.")
        lines += _updated(facts.plan)
    if facts.package_bytes:
        size = f"{facts.package_bytes / 1048576:.1f} MB"
        lines.append(f"  API package: upload it ({size}) to the state bucket, in parts.")
    if facts.store_settings:
        lines.append("  Settings: store your answers, with no secret, in the state bucket.")
    if facts.dashboard_files:
        lines.append(f"  Dashboard: upload {_count(facts.dashboard_files, 'file')}.")
    if facts.invalidate:
        lines.append("  Dashboard cache: clear it, since the last upload was not followed by one.")
    if facts.user_missing:
        lines.append(f"  Login: create the user {facts.email}.")
    if facts.env_line:
        lines.append(f"  {facts.env_line}")
    lines += ["", "Cost:"]
    lines += [f"  {line}" for line in cost_lines([p for p in (facts.bucket_plan, facts.plan) if p])]
    lines += [
        "",
        f"Month limit on model spend: ${facts.month_limit}. The worker is off, so nothing spends "
        "yet, and the API only reports this figure; nothing enforces it.",
        *_emails(facts),
        "",
        "Nothing has been changed in AWS so far, apart from the free managed key described above "
        "if your account had none.",
    ]
    return "\n".join(lines)
