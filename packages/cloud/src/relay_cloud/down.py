"""`down`, in order. Nothing in AWS changes before the owner types the account number, and each
step after it can be run again. When in doubt the command refuses before it has changed anything.

Before the number: the install is read and proved to be the one `up` made, everything its state
records is checked against what this checkout's infra declares, and the removal is planned and the
plan checked. After it, the state is read, proved and planned again and must be what the screen
was made from. Then, each group after a check of who the profile answers as: the marker, the
schedule that wakes the worker and the lifecycle function that starts it, the worker, the buckets,
the two protections, and the destroy through a configuration with no resources. Parameters outside
the state, the state bucket and the files on this computer are not part of this version.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relay_cloud import (
    checkout,
    destroy_plan,
    down_read,
    down_screen,
    emptying,
    halt,
    identity,
    ownership,
    preview,
    prompts,
    protections,
    removal,
    settings,
    signals,
    stub,
    tools,
)
from relay_cloud import install as reading
from relay_cloud import inventory as states
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.layout import Layout, home_directory
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_cloud.target import region_for
from relay_cloud.tofu import Tofu

CHANGED = "The install changed while you were reading. I changed nothing. Run me again."
UP = "Run `uv run relay-cloud up` to put back what the removal had turned off."
CANCELLED = (
    "Cancelled. Nothing was deleted, and the removal is cancelled. The schedule that wakes the "
    f"worker, the lifecycle function, the worker and the deletion protections may still be "
    f"turned off. {UP}"
)
ALREADY = f"The removal is already cancelled. Nothing was deleted. {UP}"


@dataclass(frozen=True)
class DownOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    confirm_account: str | None = None
    cancel: bool = False


@dataclass
class Progress:
    """What this run has done, so that a stop after the first change says so."""

    done: list[str] = field(default_factory=list)

    def sentence(self) -> str:
        if not self.done:
            return "I changed nothing."
        return f"So far I have {', '.join(self.done)}, and I stopped there."


@dataclass(frozen=True)
class Look:
    found: reading.Install
    inventory: Inventory
    marker: removal.Marker | None


def _stop(run: Run, step: str) -> None:
    if run.stand_in is not None:
        run.stand_in.reached(step)


def _look(connection: Connection, prefix: str, root: Path) -> Look:
    """Reads the install and proves it. A removal that was begun may only continue what it began."""
    found = reading.read(connection, prefix)
    inventory = ownership.verify(found)
    ownership.verify_parameters(connection.client("ssm"), inventory)
    ownership.verify_live(connection, inventory, prefix)
    ownership.verify_declared(inventory, root, prefix)
    marker = removal.read(connection.client("s3"), found.bucket.name, found.account)
    if marker is not None:
        removal.require_same_install(marker, found.account, found.region, prefix, found.bucket.name)
        if not marker.cancelled_at:
            removal.require_recorded(marker, inventory)
    return Look(found, inventory, marker)


def _credentials(options: DownOptions, environ: Mapping[str, str]) -> tuple[str | None, bool]:
    named = options.profile or environ.get("AWS_PROFILE")
    return named, named is None and bool(environ.get("AWS_ACCESS_KEY_ID"))


def _facts(look: Look, options: DownOptions, environ: Mapping[str, str]) -> down_screen.Facts:
    found, inventory = look.found, look.inventory
    connection = found.connection
    volume = inventory.one("aws_ebs_volume", "worker_data")
    profile, from_environment = _credentials(options, environ)
    return down_screen.Facts(
        account=found.account,
        region=found.region,
        profile=profile,
        from_environment=from_environment,
        prefix=found.prefix,
        set_up=down_read.set_up_on(connection.client("s3"), found.bucket.name, found.account),
        history=down_read.history(connection, inventory, found.account),
        has_history=bool(inventory.of("aws_dynamodb_table") or inventory.of("aws_s3_bucket")),
        disk_gb=int(volume.attributes.get("size") or 0) if volume else None,
        users=down_read.users(connection.client("cognito-idp"), inventory),
        counts={
            kind: len(inventory.of(kind))
            for kind in (
                "aws_cloudfront_distribution",
                "aws_cognito_user_pool",
                "aws_apigatewayv2_api",
                "aws_cloudwatch_metric_alarm",
                "aws_sns_topic",
                "aws_cloudwatch_event_rule",
                "aws_ssm_parameter",
            )
        },
        worker=inventory.one("aws_instance", "worker") is not None,
        awake=down_read.awake(connection.client("ec2"), inventory),
        resuming=look.marker.started_at if look.marker and not look.marker.cancelled_at else None,
        cancelled_on=look.marker.cancelled_at if look.marker else None,
        state_bucket=found.bucket.name,
    )


def _same_account(connection: Connection, account: str, progress: Progress) -> None:
    """Asks AWS, with a session of its own, who the profile answers as now."""
    again = identity.current_account(connection)
    if again != account:
        raise CloudError(
            f"The profile now answers as account {again}, and you read account {account} "
            f"on the screen. {progress.sentence()} Run me again with the profile you meant."
        )


def _recheck(run: Run, progress: Progress) -> None:
    _same_account(run.connection, run.account, progress)


def _unchanged(run: Run, s3: Any, baseline: Inventory, progress: Progress) -> None:
    """The state is the one the removal was planned on, which only tofu writes."""
    text = settings.state_text(s3, run.bucket, run.account)
    if text is None or states.parse(text).fingerprint() != baseline.fingerprint():
        raise CloudError(
            f"The platform state changed while I was removing it. {progress.sentence()} "
            "Run me again to look at it again."
        )


def _plan(run: Run, inventory: Inventory) -> tuple[Tofu, Path, int]:
    """Plans the removal through the stub and checks the plan. Reads only: the state is locked
    while it plans and not written."""
    directory = run.layout.directory("down")
    stub.write(directory, run.root, inventory, run.account, run.region, run.stand_in)
    runner = run.tofu("down")
    runner.init(preview.backend_file(run, directory))
    out = run.layout.root / "down.tfplan"
    shown = runner.destroy_plan(out, what="planning the removal")
    try:
        deleting = destroy_plan.require_only_recorded_deletions(shown, inventory)
    except CloudError:
        out.unlink(missing_ok=True)
        raise
    return runner, out, deleting


def _destroy(run: Run, inventory: Inventory) -> None:
    runner, out, deleting = _plan(run, inventory)
    try:
        if deleting == 0:
            say("Nothing is left in the platform's state.")
            return
        say(f"Removing {deleting} resources. This takes up to 25 minutes.")
        _stop(run, "plan")
        runner.destroy(out, what="removing the platform")
    finally:
        out.unlink(missing_ok=True)
    run.layout.harden()


def _keep_stopped(run: Run, inventory: Inventory) -> None:
    halt.keep_stopped(run.connection.client("ec2"), run.connection.client("lambda"), inventory, say)


def _empty(run: Run, inventory: Inventory, progress: Progress) -> None:
    for bucket in inventory.of("aws_s3_bucket"):
        if bucket.id:
            say(f"Emptying {bucket.id}.")
            emptying.empty(run.connection.client("s3"), bucket.id, run.account)
            progress.done.append(f"emptied {bucket.id}")


def _lift(run: Run, inventory: Inventory, progress: Progress, deleted: bool) -> None:
    """Both protections come off before anything is deleted, so a refusal here leaves every file
    in place, and the run says so. What was lifted is in the progress as soon as it is lifted."""

    def said(text: str) -> None:
        say(text[:1].upper() + text[1:] + ".")
        progress.done.append(text)

    try:
        protections.lift(
            run.connection.client("dynamodb"),
            run.connection.client("cognito-idp"),
            inventory,
            said,
        )
    except CloudError as error:
        if deleted:
            raise CloudError(f"{error} {progress.sentence()}") from None
        raise CloudError(
            f"{error} No file has been deleted. {progress.sentence()} "
            "`uv run relay-cloud down --cancel` cancels the removal."
        ) from None


class Claims:
    """This run's place in the marker. Each group of changes starts by writing to it, which fails
    if the marker is not the one this run wrote last; of two runs of `down` after deleting began,
    the one whose write lands first at each group goes on, and the other stops there."""

    def __init__(self, run: Run, s3: Any, held: removal.Held, token: str) -> None:
        self.run, self.s3, self.held, self.token = run, s3, held, token

    def next(self, *, deleting: bool = False) -> None:
        run = self.run
        self.held = removal.claim(
            self.s3, run.bucket, run.account, self.held, self.token, deleting=deleting
        )


def _changed(s3: Any, bucket: str, account: str, progress: Progress, token: str) -> CloudError:
    """What the owner is told when the marker is not the one this run wrote."""
    done = progress.sentence()
    back = " Run `uv run relay-cloud up` to put back what was turned off."
    now = removal.peek(s3, bucket, account)
    if now is None:
        return CloudError(
            "The removal marker is gone: another run of down finished the removal, or someone "
            f"deleted it. I stopped. {done}"
        )
    if now.cancelled_at:
        return CloudError(
            f"The removal was cancelled while I was working, so I stopped. {done}{back}"
        )
    if now.token != token:
        return CloudError(
            "Another run of down wrote the removal marker first, so I stopped, and that run goes "
            f"on. {done} Run `uv run relay-cloud down` again to finish whatever it leaves."
        )
    return CloudError(
        f"The removal marker changed while I was working, so I stopped. {done} {removal.way_on(now)}"
    )


def _remove(run: Run, s3: Any, look: Look, progress: Progress) -> None:
    token = removal.new_token()
    try:
        _removing(run, s3, look, progress, token)
        _finish(run, s3, look.found)
    except removal.MarkerChanged:
        raise _changed(s3, run.bucket, run.account, progress, token) from None


def _removing(run: Run, s3: Any, look: Look, progress: Progress, token: str) -> None:
    inventory = look.inventory
    events, lam = run.connection.client("events"), run.connection.client("lambda")
    _recheck(run, progress)
    say("Marking the removal as started.")
    held, wrote = removal.take(
        s3, run.bucket, run.account, run.region, run.prefix, inventory, token
    )
    claims = Claims(run, s3, held, token)
    if wrote:
        say(f"Wrote {run.bucket}/settings/removing.json.")
        progress.done.append("written the removal marker")
    _stop(run, "marker")

    _recheck(run, progress)
    claims.next()
    say("Turning off the schedule that wakes the worker, and holding the function that starts it.")
    halt.disable_schedule(events, inventory)
    refused = halt.hold_lifecycle(lam, inventory)
    if refused:
        say(f"{refused}, so I rely on stopping the worker again before each step that deletes.")
    progress.done.append(
        "turned off the schedule" + ("" if refused else " and held the lifecycle function")
    )
    _stop(run, "rule")

    _recheck(run, progress)
    claims.next()
    say("Stopping the worker.")
    _keep_stopped(run, inventory)
    progress.done.append("stopped the worker")
    _stop(run, "worker")

    _recheck(run, progress)
    claims.next()
    _unchanged(run, s3, inventory, progress)
    _lift(run, inventory, progress, bool(claims.held.marker.deleting_since))
    _stop(run, "protections")

    _recheck(run, progress)
    claims.next(deleting=True)
    _unchanged(run, s3, inventory, progress)
    _keep_stopped(run, inventory)
    progress.done.append("started deleting")
    _empty(run, inventory, progress)
    _stop(run, "emptied")

    _recheck(run, progress)
    claims.next(deleting=True)
    _keep_stopped(run, inventory)
    _destroy(run, inventory)
    _stop(run, "destroyed")


def _cancel(connection: Connection, look: Look) -> int:
    """Marks the removal cancelled and undoes nothing: `up` puts back what it turned off. The
    write is conditional, so it lands only if `down` has not started deleting, and `down` then
    stops at its next group. Running it again says the same and changes nothing."""
    found = look.found
    s3 = connection.client("s3")
    bucket, account = found.bucket.name, found.account
    token = removal.new_token()
    for _ in range(5):
        held = removal.read_held(s3, bucket, account)
        if held is None:
            raise CloudError(
                "No removal of this install has begun, so there is nothing to cancel. I changed "
                "nothing."
            )
        marker = held.marker
        removal.require_same_install(marker, account, found.region, found.prefix, bucket)
        if marker.deleting_since:
            raise CloudError(
                f"Deletion began on {marker.deleting_since[:10]}, so the removal can no longer be "
                "cancelled. Run `uv run relay-cloud down` to finish it. I changed nothing."
            )
        if marker.cancelled_at:
            say(ALREADY)
            return 0
        try:
            removal.cancel(s3, bucket, account, held, token)
        except removal.MarkerChanged:
            continue
        say(CANCELLED)
        return 0
    raise CloudError("The removal marker kept changing, so I stopped. I changed nothing.")


def down(
    options: DownOptions,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    environ = os.environ if environ is None else environ
    previous = os.umask(0o077)
    try:
        with signals.ending_on_hangup():
            return _down(options, stand_in, environ, base or home_directory())
    finally:
        os.umask(previous)


def _finish(run: Run, s3: Any, found: reading.Install) -> None:
    """The marker goes last, and only when the state is empty, so a later `up` works."""
    text = settings.state_text(s3, run.bucket, run.account)
    if text is not None and not states.parse(text).resources:
        removal.finish(s3, run.bucket, run.account)
    say("")
    say(
        f"Removed the platform from account {found.account}. I did not check that nothing is "
        f"left. Still there: the state bucket {found.bucket.name}, the keys under /relay/secrets/ "
        "in Parameter Store, and the files under ~/.relay."
    )


def _down(
    options: DownOptions, stand_in: StandIn | None, environ: Mapping[str, str], base: Path
) -> int:
    refuse_endpoint_variables(environ)
    plain = without_aws(environ)
    tools.require(plain, ("tofu",))
    root = checkout.find()
    tools.check_tofu(root, plain)
    prefix = prompts.ask(
        "Name prefix",
        "--name-prefix",
        prompts.PREFIX,
        "3 to 12 lowercase letters, digits or hyphens, starting with a letter, "
        "without aws, amazon or cognito in it",
        given=options.name_prefix,
    )
    connection = Connection(
        options.profile, region_for(options.profile, options.region, environ), stand_in, True
    )
    look = _look(connection, prefix, root)
    if options.cancel:
        return _cancel(connection, look)
    found = look.found
    s3 = connection.client("s3")
    if not look.inventory.resources:
        if look.marker is not None:
            try:
                removal.finish(s3, found.bucket.name, found.account)
            except removal.MarkerChanged:
                raise _changed(s3, found.bucket.name, found.account, Progress(), "") from None
        say("Nothing is left in the platform's state.")
        return 0
    layout = Layout.for_target(base, found.account, found.region, prefix)
    layout.create()
    stored = found.settings
    assert stored is not None
    run = Run(
        root,
        base,
        connection,
        found.identity,
        layout,
        environ,
        prefix,
        stored.owner_email,
        stored.month_limit_usd,
        found.bucket.name,
    )
    say("Checking what the removal would delete. This changes nothing.")
    _, checked, planned = _plan(run, look.inventory)
    checked.unlink(missing_ok=True)
    say(down_screen.render(_facts(look, options, environ)))
    if not prompts.confirm_account(found.account, options.confirm_account):
        say("That wasn't the account number, so I changed nothing.")
        return 1
    progress = Progress()
    _recheck(run, progress)
    again = _look(connection, prefix, root)
    _, checked, replanned = _plan(run, again.inventory)
    checked.unlink(missing_ok=True)
    if again.inventory.fingerprint() != look.inventory.fingerprint() or replanned != planned:
        raise CloudError(CHANGED)
    _remove(run, s3, again, progress)
    _finish(run, s3, found)
    return 0
