"""The screen the owner reads before typing the account number."""

from dataclasses import dataclass, field
from datetime import datetime

from relay_cloud import ntfy_params
from relay_cloud.down_app import Choice
from relay_cloud.down_read import Count, History
from relay_domain import installed
from relay_domain.commandline import from_checkout, relay_command

PROVIDER = "/relay/secrets/provider-api-key"
ROUTING = "/relay/secrets/typesafe-api-key"
PUSHOVER = ("/relay/secrets/pushover-api-token", "/relay/secrets/pushover-user-key")
STACK_NOTE = (
    "Your own stack owns the platform, so I empty the data and turn off what starts the worker, "
    "and you take the block out and apply. `up` can't put the settings back for a stack's "
    "install. Until the data is emptied `--cancel` stops this, and your next apply puts the "
    "settings back."
)
LOGOUT = from_checkout("logout")


@dataclass(frozen=True)
class Facts:
    account: str
    region: str
    profile: str | None
    from_environment: bool
    prefix: str
    set_up: datetime | None
    history: History
    has_history: bool
    disk_gb: int | None
    users: int | None
    counts: dict[str, int]
    worker: bool
    awake: bool | None
    resuming: str | None
    cancelled_on: str | None
    state_bucket: str
    app: Choice = field(default_factory=Choice)
    stored_keys: tuple[str, ...] = ()
    env_changed: bool = False
    stack: bool = False
    dashboard_domain: str = ""


def size(number: int) -> str:
    if number < 1000:
        return f"{number} bytes"
    for unit, step in (("KB", 1e3), ("MB", 1e6), ("GB", 1e9), ("TB", 1e12)):
        if number < step * 1000 or unit == "TB":
            value = number / step
            return f"{value:.0f} {unit}" if value >= 10 else f"{value:.1f} {unit}"
    raise AssertionError


def _n(count: Count, noun: str) -> str:
    text = f"{count.number:,} {noun}{'' if count.number == 1 else 's'}"
    return f"more than {text}" if count.more else text


def _history(found: History) -> str:
    if found.runs is None or found.files is None or found.size is None:
        return "Your history: I couldn't count it, and all of it goes."
    files = _n(found.files, "file")
    shown = f"{'more than ' if found.size.more else ''}{size(found.size.number)}"
    return (
        f"Your history: {_n(found.runs, 'run')}, and {files} ({shown}) in the evidence, "
        "inputs and reports buckets, and every earlier version of those files."
    )


def _list(items: list[str], comma: bool = False) -> str:
    if len(items) < 3:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}{',' if comma else ''} and {items[-1]}"


def _first(text: str) -> str:
    return text[:1].upper() + text[1:]


def _who(facts: Facts) -> str:
    if facts.profile:
        return f"Profile: {facts.profile}. "
    if facts.from_environment:
        return "Credentials: from the environment. "
    return ""


def _keys(facts: Facts) -> str:
    stored = set(facts.stored_keys)
    names = [
        text
        for text, found in (
            ("the model provider key", PROVIDER in stored),
            ("the routing key", ROUTING in stored),
            ("the Pushover keys", bool(stored & set(PUSHOVER))),
            ("the ntfy settings", bool(stored & set(ntfy_params.ALL))),
            ("the GitHub App's key", facts.app.stored and not facts.app.keep),
        )
        if found
    ]
    return _list(names)


def _github(app: Choice) -> str:
    if not app.stored:
        return "The GitHub App on GitHub, if you made one. relay can't delete it."
    name = f" '{app.name}'" if app.name else ""
    where = f" Its settings: {app.url}" if app.url else ""
    return f"The GitHub App{name} on GitHub. relay can't delete it.{where}"


def _deploy_files() -> list[str]:
    if not installed.from_wheel():
        return []
    return [
        "  The deploy files under ~/.relay/cloud/source, which hold nothing about this install."
    ]


def _dns(facts: Facts) -> list[str]:
    if not facts.counts.get("aws_acm_certificate"):
        return []
    host = facts.dashboard_domain or "the dashboard's host name"
    return [
        f"  The two DNS records you added for {host} at your DNS host, the certificate's "
        "validation record and the CNAME to CloudFront. relay can't reach them, so remove them "
        "there once this is done."
    ]


def render(facts: Facts) -> str:
    made = (
        f" Set up by {relay_command('cloud up')} on {facts.set_up:%Y-%m-%d}."
        if facts.set_up
        else ""
    )
    out = [
        f"Remove relay from AWS account {facts.account} ({facts.region})",
        f"{_who(facts)}Name prefix: {facts.prefix}.{made}",
        "",
    ]
    if facts.cancelled_on:
        out += [
            f"A removal of this install was cancelled on {facts.cancelled_on[:10]}. This run "
            "starts a new one.",
            "",
        ]
    if facts.resuming:
        out += [
            f"A removal of this install began on {facts.resuming[:10]} and stopped. "
            "This run finishes it.",
            "",
        ]
    count = facts.counts
    users = (
        "its users"
        if facts.users is None
        else f"{facts.users} user{'' if facts.users == 1 else 's'}"
    )
    serving = [
        text
        for kind, text in (
            ("aws_cloudfront_distribution", "the dashboard"),
            (
                "aws_acm_certificate",
                f"the certificate for {facts.dashboard_domain or 'its host name'}",
            ),
            ("aws_cognito_user_pool", f"the login ({users})"),
            ("aws_apigatewayv2_api", "the control API"),
        )
        if count.get(kind)
    ]
    watching = [
        text
        for kind, text in (
            ("aws_cloudwatch_metric_alarm", "the alarms"),
            ("aws_sns_topic", "the email notices"),
            ("aws_cloudwatch_event_rule", "the schedule that wakes the worker"),
            ("aws_ssm_parameter", f"{count.get('aws_ssm_parameter', 0)} settings"),
        )
        if count.get(kind)
    ]
    lines = []
    platform = []
    if facts.has_history:
        lines.append(_history(facts.history))
    if facts.worker:
        disk = f" and its {facts.disk_gb} GB disk" if facts.disk_gb else ""
        platform.append(f"The worker machine{disk}.")
    if serving:
        platform.append(f"{_first(_list(serving))}.")
    if watching:
        platform.append(f"{_first(_list(watching, comma=True))}.")
    if not facts.stack:
        lines += platform
    keys = _keys(facts)
    if keys:
        lines.append(f"The keys relay uses in Parameter Store: {keys}.")
    files = "The files of this install under ~/.relay on this computer."
    if facts.env_changed:
        files += " A settings file you changed is left alone."
    lines += [files, f"The state bucket {facts.state_bucket}, last."]
    out += ["This will delete, for good:", *(f"  {line}" for line in lines)]
    out.append("")
    if facts.stack:
        out += [
            "Your stack deletes this when you take the module block out of it and apply, "
            "which I can't do for you:",
            *(f"  {line}" for line in platform),
            "",
            STACK_NOTE,
            "",
        ]
    if facts.app.stored and facts.app.keep:
        out += ["The GitHub App's key stays in AWS, as you asked.", ""]
    if facts.awake:
        out += ["The worker is awake. It may be in the middle of a run, and that run is lost.", ""]
    elif facts.awake is None:
        out += [
            "I couldn't tell whether the worker is awake. If it is, a run in progress is lost.",
            "",
        ]
    out += [
        "Not removed:",
        f"  {_github(facts.app)}",
        "  Parameter Store's own key, which AWS keeps for free.",
        *_dns(facts),
        f"  Your sign-in on this computer. Run `{LOGOUT}`.",
        "  The plugin cache under ~/.relay/cloud/plugins, which every install here shares.",
        *_deploy_files(),
        "",
        "This can't be undone.",
        "You can run it again if it stops."
        if facts.stack
        else "It takes up to 25 minutes, and you can run it again if it stops.",
        "",
    ]
    return "\n".join(out)
