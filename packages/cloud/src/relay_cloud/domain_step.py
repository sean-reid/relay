"""The dashboard on the owner's own host name: the question, the wait for the certificate and the
two DNS records, which only the owner can add."""

import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import beat, plans, preview, prompts, settings
from relay_cloud.aws import CERTIFICATE_REGION, Connection
from relay_cloud.errors import CloudError
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.settings import Settings

FLAG = "--dashboard-domain"
WAIT_SECONDS = 30 * 60
POLL_SECONDS = 15
REPORT_SECONDS = 60
READ_FAILURE_SECONDS = 5 * 60
WAITING = "PENDING_VALIDATION"
RECORD_KEYS = ("name", "type", "value")
PROBLEM = (
    "a host name of at least two lowercase labels, up to 64 characters, with no scheme and no "
    "trailing dot, and not an IP address"
)


def settle(
    given: str | None, stored: Settings | None, read: Callable[[str], str] = input
) -> tuple[str, bool]:
    """The host name and whether it is live. The flag wins, then what the install stores, then
    the question on a first install at a terminal. An install that has a host name keeps it."""
    kept = stored.dashboard_domain if stored else ""
    if given is None and (stored is not None or not prompts.interactive()):
        wanted = kept
    else:
        wanted = prompts.ask(
            "Host name for the dashboard, empty keeps the CloudFront address",
            FLAG,
            prompts.DOMAIN,
            PROBLEM,
            given=given,
            read=read,
        )
    if kept and wanted != kept:
        raise CloudError(
            f"This install serves its dashboard on {kept}. Changing or removing the host name "
            f"isn't supported yet. I changed nothing. Run me without {FLAG}, or with "
            f"{FLAG} {kept}."
        )
    return wanted, bool(kept and stored and stored.dashboard_domain_live)


def pending(run: Run) -> bool:
    return bool(run.dashboard_domain) and not run.dashboard_domain_live


def _output(outputs: Mapping[str, Any], name: str) -> Any:
    found = outputs.get(name)
    return found.get("value") if isinstance(found, dict) else None


def validation_record(outputs: Mapping[str, Any]) -> dict[str, str]:
    value = _output(outputs, "dashboard_certificate_validation")
    if not isinstance(value, dict) or not all(
        isinstance(value.get(key), str) and value[key] for key in RECORD_KEYS
    ):
        raise CloudError(
            "The platform's outputs have no validation record for the dashboard's certificate. "
            "I changed nothing more. Run me again."
        )
    return {key: str(value[key]) for key in RECORD_KEYS}


def certificate_arn(outputs: Mapping[str, Any]) -> str:
    value = _output(outputs, "dashboard_certificate_arn")
    if not isinstance(value, str) or not value:
        raise CloudError(
            "The platform's state has no dashboard certificate, so it was not made by this "
            "version of `up`. I changed nothing more."
        )
    return value


def record_lines(kind: str, name: str, value: str) -> list[str]:
    return [f"  Type   {kind}", f"  Name   {name}", f"  Value  {value}"]


def say_validation(domain: str, outputs: Mapping[str, Any]) -> None:
    record = validation_record(outputs)
    say("")
    say(f"Add this DNS record at your DNS host, so AWS can issue the certificate for {domain}:")
    for line in record_lines(record["type"], record["name"], record["value"]):
        say(line)
    say(
        "I check every 15 seconds, for up to 30 minutes. The certificate is issued a few "
        "minutes after the record is in DNS. Ctrl-C is safe: when you run me again I pick up "
        "here."
    )


def _status(acm: Any, arn: str) -> str:
    try:
        return str(acm.describe_certificate(CertificateArn=arn)["Certificate"]["Status"])
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code"))
        if code in beat.EXPIRED:
            raise beat.ReadError(
                "Your AWS sign-in has expired. Nothing is undone. Sign in again, for example "
                "with `aws sso login`, and run me again to pick up at the certificate.",
                expired=True,
            ) from None
        raise beat.ReadError(
            f"AWS answered {code} when I read the certificate. I will try again."
        ) from None
    except (BotoCoreError, KeyError):
        raise beat.ReadError("I couldn't read the certificate. I will try again.") from None


def wait_for_certificate(
    connection: Connection,
    arn: str,
    domain: str,
    *,
    seconds: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    tolerate: float = READ_FAILURE_SECONDS,
    sleep: Callable[[float], Any] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Returns once ACM says the certificate is issued. Raises CloudError when it says it never
    will, when `seconds` pass, or when reads keep failing; a Ctrl-C passes through."""
    acm = replace(connection, region=CERTIFICATE_REGION).client("acm")
    started = clock()
    reported, failing = started, None
    while True:
        try:
            status = _status(acm, arn)
            failing = None
        except beat.ReadError as error:
            if error.expired:
                raise
            failing = failing if failing is not None else clock()
            if clock() - failing >= tolerate:
                raise CloudError(
                    f"{error} It kept failing for {int(tolerate // 60)} minutes, so I stopped. "
                    "Nothing is undone. Run me again and I'll pick up where I stopped."
                ) from None
            sleep(min(poll, 5))
            continue
        if status == "ISSUED":
            say(f"The certificate for {domain} is issued.")
            return
        if status != WAITING:
            raise CloudError(
                f"ACM says the certificate for {domain} is {status}, which it won't recover "
                "from. Nothing is undone. Check the certificate in the ACM console in "
                f"{CERTIFICATE_REGION}. Changing the host name isn't supported yet."
            )
        waited = clock() - started
        if waited >= seconds:
            raise CloudError(
                f"I don't see the validation record for {domain} yet, so ACM has not issued the "
                f"certificate after {int(seconds // 60)} minutes. Nothing is undone. Check that "
                "the record is in DNS, then run me again and I'll pick up where I stopped."
            )
        if clock() - reported >= REPORT_SECONDS:
            reported = clock()
            say(
                f"  waiting for the certificate; ACM hasn't seen the record yet ({int(waited // 60)} minutes)"
            )
        sleep(min(poll, max(seconds - waited, 0.1)))


def go_live(run: Run, s3: Any, packages: tuple[Path, Path]) -> dict[str, Any]:
    """Stores that the host name is live, then applies the platform with it. The settings come
    first: a run that stops between the two finds them and applies the change itself."""
    stored = settings.read(s3, run.bucket, run.account)
    if stored is None:
        raise CloudError(f"The settings in {run.bucket} are gone. I changed nothing more.")
    settings.write(s3, run.bucket, replace(stored, dashboard_domain_live=True))
    live = replace(run, dashboard_domain_live=True)
    runner = preview.prepare_platform(live, real=True)
    package, broker = packages
    variables = live.write_json(
        "platform.tfvars.json",
        live.platform_variables({"filename": str(package)}, {"filename": str(broker)}),
    )
    out = live.layout.root / "platform.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the switch to your host name")
    found = plans.summarize(shown)
    plans.refuse_removals(found)
    plans.refuse_unpublished(found)
    say(f"Applying the plan that serves the dashboard on {run.dashboard_domain}.")
    runner.apply(out, what="applying the plan")
    live.layout.harden()
    return runner.outputs()


def say_cname(domain: str, outputs: Mapping[str, Any]) -> None:
    target = _output(outputs, "dashboard_cname_target")
    if not isinstance(target, str) or not target:
        raise CloudError("The platform's outputs have no CloudFront address. Run me again.")
    say("")
    say(f"The dashboard is set up for {domain}. Add this second DNS record at your DNS host:")
    for line in record_lines("CNAME", domain, target):
        say(line)
    say(
        f"Until it is in DNS, {domain} doesn't reach the dashboard, and signing in on the "
        f"CloudFront address stops working, because the login now returns to {domain}."
    )
