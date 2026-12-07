"""The screen the owner reads before typing yes."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from relay_cloud.plans import Plan
from relay_cloud.prices import cost_lines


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
    dashboard_files: int | None
    user_missing: bool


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
            lines.append(f"  {title}: {description} ({counts[title]} resources)")
    for type_, count in sorted(other.items()):
        lines.append(f"  Other: {type_} ({count})")
    return lines


def _changes(plan: Plan) -> list[str]:
    creates, updates = plan.of("create"), plan.of("update")
    lines = [f"  {len(creates)} to create, {len(updates)} to update in place, 0 to delete."]
    if updates:
        lines.append(
            "  Updated in place: " + ", ".join(updates[:6]) + (", ..." if len(updates) > 6 else "")
        )
    return lines


def render(facts: Facts) -> str:
    who = facts.profile or "the default credentials"
    lines = [
        "",
        f"Account {facts.account}, region {facts.region}, using {who} ({facts.caller}).",
        "",
        "I will make these changes:",
    ]
    if facts.bucket_plan is not None and not facts.bucket_plan.empty:
        lines.append(
            f"  State bucket: {facts.state_bucket}, versioned, encrypted and private "
            f"({len(facts.bucket_plan.changes)} resources)"
        )
    if facts.plan.empty:
        lines.append("  Nothing in the platform changes.")
    else:
        lines += _groups(facts.plan)
        lines += _changes(facts.plan)
    if facts.dashboard_files:
        lines.append(f"  Dashboard: upload {facts.dashboard_files} files.")
    if facts.user_missing:
        lines.append(f"  Login: create the user {facts.email}.")
    lines += ["", "Cost:"]
    lines += [
        f"  {line}"
        for line in cost_lines([p for p in (facts.bucket_plan, facts.plan) if p], facts.region)
    ]
    lines += [
        "",
        f"Month limit on model spend: ${facts.month_limit}. The worker is off, so nothing spends "
        "yet, and the API only reports this figure; nothing enforces it.",
        "",
        f"Emails to {facts.email}: a temporary password from Cognito, and an SNS "
        "subscription to confirm.",
        "",
        "Nothing has been changed so far.",
    ]
    return "\n".join(lines)
