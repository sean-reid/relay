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
from relay_cloud.errors import AliasInUseError, CloudError
from relay_cloud.inventory import parse
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.settings import Settings
from relay_cloud.supervise import HALF_MADE
from relay_domain.commandline import from_checkout

FLAG = "--dashboard-domain"
WAIT_SECONDS = 30 * 60
POLL_SECONDS = 15
REPORT_SECONDS = 60
READ_FAILURE_SECONDS = 5 * 60
WAITING = "PENDING_VALIDATION"
ISSUED = "ISSUED"
GIVEN_UP = ("VALIDATION_TIMED_OUT", "FAILED", "EXPIRED")
RECORD_KEYS = ("name", "type", "value")
PROBLEM = (
    "a host name of at least two lowercase labels, up to 64 characters, with no scheme and no "
    "trailing dot, and not an IP address"
)


def applied_live(state: str | None) -> bool:
    """Whether the platform state holds the certificate validation, which only an apply with the
    host name live makes. It is how a run finds out that an apply finished before the settings
    could say so."""
    if state is None:
        return False
    try:
        found = parse(state)
    except CloudError:
        return False
    return found.one("aws_acm_certificate_validation", "dashboard") is not None


def is_live(stored: Settings | None, state: str | None) -> bool:
    """Whether the dashboard is served on its host name: the settings say so, or the platform
    state shows an apply that made it so."""
    return bool(
        stored and stored.dashboard_domain and (stored.dashboard_domain_live or applied_live(state))
    )


def settle(
    given: str | None,
    stored: Settings | None,
    state: str | None = None,
    read: Callable[[str], str] = input,
) -> tuple[str, bool]:
    """The host name and whether it is live. The flag wins, then what the install stores, then
    the question on a first install at a terminal. Until the name is live it can be changed or
    removed, since nothing serves it."""
    kept = stored.dashboard_domain if stored else ""
    live = is_live(stored, state)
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
    if live and wanted != kept:
        raise CloudError(
            f"This install serves its dashboard on {kept}. Changing or removing the host name "
            f"once it is live isn't supported yet. I changed nothing. Run me without {FLAG}, "
            f"or with {FLAG} {kept}."
        )
    return wanted, live and wanted == kept


def replaceable(run: Run) -> frozenset[str]:
    """The resource types a plan may replace: until the host name is live, nothing serves its
    certificate, so a new name or a certificate ACM gave up on is replaced."""
    return frozenset() if run.dashboard_domain_live else frozenset({"aws_acm_certificate"})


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
    say("ACM issues the certificate a few minutes after the record is in DNS.")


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
        if status == ISSUED:
            say(f"The certificate for {domain} is issued.")
            return
        if status != WAITING:
            raise CloudError(_gave_up(domain, status))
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


def _gave_up(domain: str, status: str) -> str:
    if status in GIVEN_UP:
        return (
            f"ACM says the certificate for {domain} is {status}. Nothing is undone. Run me again "
            "and I'll replace it with a new one."
        )
    return (
        f"ACM says the certificate for {domain} is {status}, which I don't replace. Nothing is "
        f"undone. Look at the certificate in the ACM console in {CERTIFICATE_REGION}."
    )


def read_status(connection: Connection, arn: str) -> str:
    """The certificate's status in ACM, once."""
    acm = replace(connection, region=CERTIFICATE_REGION).client("acm")
    try:
        return _status(acm, arn)
    except beat.ReadError as error:
        raise CloudError(str(error).replace(" I will try again.", " Run me again.")) from None


def stale_certificate(run: Run, state: str | None) -> tuple[str, str | None] | None:
    """The certificate the state records, with its status when ACM has given up on it, or None
    for its status when it can't be read. The AWS provider drops a certificate ACM gave up on from
    the state on the next plan, which leaves it in the account, whether the plan makes another or
    the host name is removed. A certificate that is serving is not one."""
    if state is None or applied_live(state):
        return None
    try:
        arn = parse(state).output("dashboard_certificate_arn")
    except CloudError:
        return None
    if not isinstance(arn, str) or not arn:
        return None
    try:
        status = read_status(run.connection, arn)
    except CloudError:
        return arn, None
    return (arn, status) if status in GIVEN_UP else None


def drop_stale(run: Run, stale: tuple[str, str | None] | None, outputs: Mapping[str, Any]) -> None:
    """Deletes the certificate ACM gave up on once the outputs name another or none."""
    if stale is None or _output(outputs, "dashboard_certificate_arn") == stale[0]:
        return
    arn, status = stale
    if status is None:
        say(
            f"I couldn't read the status of the old certificate {arn}, so if it is still in ACM "
            f"in {CERTIFICATE_REGION} I left it. It costs nothing."
        )
        return
    acm = replace(run.connection, region=CERTIFICATE_REGION).client("acm")
    try:
        acm.delete_certificate(CertificateArn=arn)
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code"))
        if code != "ResourceNotFoundException":
            say(
                f"I couldn't delete the old certificate {arn} ({code}), so I left it. It costs nothing."
            )
        return
    except BotoCoreError:
        say(f"I couldn't delete the old certificate {arn}, so I left it. It costs nothing.")
        return
    say(f"Deleted the old certificate {arn}, which ACM gave up on.")


def certificate_address(state: str | None) -> str:
    found = parse(state).one("aws_acm_certificate", "dashboard") if state else None
    if found is None:
        raise CloudError("The platform state has no dashboard certificate. I changed nothing more.")
    return found.address


def _apply(
    run: Run,
    packages: tuple[Path, Path],
    what: str,
    replacing: tuple[str, ...] = (),
) -> dict[str, Any]:
    runner = preview.prepare_platform(run, real=True)
    package, broker = packages
    variables = run.write_json(
        "platform.tfvars.json",
        run.platform_variables({"filename": str(package)}, {"filename": str(broker)}),
    )
    out = run.layout.root / "platform.tfplan"
    shown = runner.plan(variables, out, lock=True, what=f"planning {what}", replace=replacing)
    found = plans.summarize(shown)
    plans.refuse_removals(found, replaceable(run))
    plans.refuse_unpublished(found)
    say(f"Applying the plan that {what}.")
    apply_naming_the_host(run, runner, out)
    run.layout.harden()
    return runner.outputs()


def apply_naming_the_host(
    run: Run, runner: Any, plan: Path, rerun: str = from_checkout("cloud up")
) -> None:
    """Applies the plan. When CloudFront refuses the host name because its DNS record points at
    another distribution, says which record to change."""
    try:
        runner.apply(plan, what="applying the plan")
    except AliasInUseError as error:
        domain = run.dashboard_domain
        if not domain:
            raise
        try:
            target = _output(runner.outputs(), "dashboard_cname_target")
        except CloudError:
            target = None
        where = (
            f"the dashboard's CloudFront address, {target}" if target else "the dashboard's address"
        )
        raise AliasInUseError(
            f"CloudFront won't serve the dashboard on {domain} yet, because the DNS record for it "
            f"still points at another CloudFront distribution. That is expected when {domain} "
            f"served an earlier install. Change the CNAME for {domain} to {where}, then run `{rerun}` "
            f"again. Whatever it already created stays. {HALF_MADE}"
        ) from error


def prepare_certificate(
    run: Run, s3: Any, packages: tuple[Path, Path], outputs: Mapping[str, Any]
) -> dict[str, Any]:
    """Reads the certificate in ACM and prints the validation record when the owner still has to
    add it. A certificate ACM gave up on is replaced by a new one first."""
    domain = run.dashboard_domain
    status = read_status(run.connection, certificate_arn(outputs))
    found = dict(outputs)
    if status in GIVEN_UP:
        say("")
        say(f"ACM says the certificate for {domain} is {status}, so I replace it with a new one.")
        address = certificate_address(settings.state_text(s3, run.bucket, run.account))
        found = _apply(run, packages, "makes a new certificate", (address,))
        status = WAITING
    if status == WAITING:
        say_validation(domain, found)
    elif status != ISSUED:
        raise CloudError(_gave_up(domain, status))
    return found


def go_live(run: Run, s3: Any, packages: tuple[Path, Path]) -> dict[str, Any]:
    """Applies the platform with the host name live, then stores that it is. The settings come
    after the apply, so they never say live for a platform that is not."""
    live = replace(run, dashboard_domain_live=True)
    outputs = _apply(live, packages, f"serves the dashboard on {run.dashboard_domain}")
    stored = settings.read(s3, run.bucket, run.account)
    if stored is None:
        raise CloudError(f"The settings in {run.bucket} are gone. I changed nothing more.")
    settings.write(s3, run.bucket, replace(stored, dashboard_domain_live=True))
    return outputs


def say_cname(domain: str, outputs: Mapping[str, Any]) -> None:
    target = _output(outputs, "dashboard_cname_target")
    if not isinstance(target, str) or not target:
        raise CloudError("The platform's outputs have no CloudFront address. Run me again.")
    say("")
    say(
        f"The dashboard is set up for {domain}. It is served there once this DNS record is in place:"
    )
    for line in record_lines("CNAME", domain, target):
        say(line)
    say(
        f"Until it is in DNS, {domain} doesn't reach the dashboard, and signing in on the "
        f"CloudFront address stops working, because the login now returns to {domain}."
    )


def say_worker(run: Run, outputs: Mapping[str, Any]) -> None:
    """The worker reads the dashboard's address from Parameter Store when its machine starts, so
    a machine that is up keeps the address it started with."""
    instance = _output(outputs, "worker_instance_id")
    table = _output(outputs, "table_name")
    if not instance or not table:
        return
    try:
        state = beat.look(run.connection, table, instance).state
    except CloudError:
        state = "unknown"
    if state in ("stopped", "stopping", "terminated"):
        return
    say(
        "The worker machine reads the dashboard's address when it starts, and it is up now, so "
        f"links it sends use the old address until it next starts. After that they use {run.dashboard_domain}."
    )
