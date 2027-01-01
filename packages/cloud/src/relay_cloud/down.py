"""`down`, in order. Nothing in AWS changes before the owner types the account number, and each
step after it can be run again. When in doubt the command refuses before it has changed anything.

Before the number: the install is read and proved to be the one `up` made, everything its state
records is checked against what the source's infra declares, and the removal is planned and the
plan checked. After it, the state is read, proved and planned again and must be what the screen
was made from. Then, each group after a check of who the profile answers as: the marker, the
schedule that wakes the worker and the lifecycle function that starts it, the worker, the buckets,
the two protections, and the destroy through a configuration with no resources. Then, in
`down_rest`, the parameters outside the state, this install's files on the computer, a check of
what is left in AWS, and the state bucket last.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from relay_cloud import (
    bucket,
    commits,
    destroy_plan,
    down_app,
    down_check,
    down_params,
    down_read,
    down_rest,
    down_screen,
    down_stack,
    emptying,
    envfile,
    existing,
    finish_outputs,
    github_step,
    halt,
    identity,
    module_record,
    ownership,
    preview,
    prompts,
    protections,
    removal,
    settings,
    signals,
    sources,
    stack_owner,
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
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.target import region_for
from relay_cloud.tofu import Tofu
from relay_domain.commandline import from_checkout, relay_command

CHANGED = "The install changed while you were reading. I changed nothing. Run me again."
UP = f"Run `{from_checkout('cloud up')}` to put back what the removal had turned off."
CANCELLED = (
    "Cancelled. Nothing was deleted, and the removal is cancelled. The schedule that wakes the "
    f"worker, the lifecycle function, the worker and the deletion protections may still be "
    f"turned off. {UP}"
)
ALREADY = f"The removal is already cancelled. Nothing was deleted. {UP}"
IN_A_STACK = "Your stack's next apply puts back what the removal turned off."
CANCELLED_IN_A_STACK = (
    "Cancelled. Nothing was deleted, and the removal is cancelled. The schedule that wakes the "
    "worker, the lifecycle function, the worker and the deletion protections may still be "
    f"turned off. {IN_A_STACK} If the plan still shows a change after that apply, apply once "
    "more."
)
ALREADY_IN_A_STACK = f"The removal is already cancelled. Nothing was deleted. {IN_A_STACK}"


@dataclass(frozen=True)
class DownOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    confirm_account: str | None = None
    cancel: bool = False
    keep_github_app: bool = False
    outputs: str | None = None


@dataclass
class Progress:
    """What this run has done, so that a stop after the first change says so."""

    done: list[str] = field(default_factory=list)
    off: bool = False
    stack: bool = False

    @property
    def touched(self) -> bool:
        return bool(self.done) or self.off

    def sentence(self) -> str:
        if not self.done:
            if self.off:
                return "Some settings may be turned off, and I stopped there."
            return "I changed nothing."
        more = " Some settings may be turned off." if self.off else ""
        return f"So far I have {', '.join(self.done)}, and I stopped there.{more}"


@dataclass(frozen=True)
class Look:
    found: reading.Install
    inventory: Inventory
    held: removal.Held | None

    @property
    def marker(self) -> removal.Marker | None:
        return self.held.marker if self.held else None


def _stop(run: Run, step: str) -> None:
    if run.stand_in is not None:
        run.stand_in.reached(step)


def _look(connection: Connection, prefix: str, source: Source) -> Look:
    """Reads the install and proves it. A removal that was begun may only continue what it began."""
    found = reading.read(connection, prefix)
    held = removal.read_held(connection.client("s3"), found.bucket.name, found.account)
    marker = held.marker if held else None
    deleting = marker is not None and bool(marker.deleting_since) and not marker.cancelled_at
    listed = frozenset((k, i) for k, i in marker.things) if marker and deleting else frozenset()
    inventory = ownership.verify(found, listed)
    ownership.verify_parameters(connection.client("ssm"), inventory)
    ownership.verify_live(connection, inventory, prefix)
    ownership.verify_declared(inventory, source, prefix)
    if marker is not None:
        removal.require_same_install(marker, found.account, found.region, prefix, found.bucket.name)
        if not marker.cancelled_at:
            removal.require_recorded(marker, inventory)
    return Look(found, inventory, held)


def _cli_env(look: Look) -> str:
    return (look.marker.cli_env if look.marker else "") or str(
        look.inventory.output("cli_env") or ""
    )


def _tag(found: reading.Install) -> str:
    return f"{found.account}-{found.region}-{found.prefix}"


def _credentials(options: DownOptions, environ: Mapping[str, str]) -> tuple[str | None, bool]:
    named = options.profile or environ.get("AWS_PROFILE")
    return named, named is None and bool(environ.get("AWS_ACCESS_KEY_ID"))


def _facts(
    look: Look,
    options: DownOptions,
    environ: Mapping[str, str],
    app: down_app.Choice,
    base: Path,
) -> down_screen.Facts:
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
                "aws_acm_certificate",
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
        app=app,
        stored_keys=tuple(down_params.names(connection.client("ssm"))),
        env_changed=bool(envfile.differing(_cli_env(look), base, _tag(found))),
        dashboard_domain=inventory.attribute("aws_acm_certificate", "dashboard", "domain_name")
        or "",
    )


def _same_account(connection: Connection, account: str, progress: Progress) -> None:
    """Asks AWS, with a session of its own, who the profile answers as now."""
    try:
        again = identity.current_account(connection)
    except CloudError as error:
        raise CloudError(str(error).replace("I changed nothing.", progress.sentence())) from None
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
    stub.write(directory, run.source, inventory, run.account, run.region, run.stand_in)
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


def _keep_stopped(run: Run, inventory: Inventory, claims: "Claims | None" = None) -> None:
    halt.keep_stopped(
        run.connection.client("ec2"),
        run.connection.client("lambda"),
        inventory,
        say,
        guard=claims.check if claims else lambda: None,
    )


def _empty(run: Run, inventory: Inventory, progress: Progress) -> None:
    for found in inventory.of("aws_s3_bucket"):
        if found.id:
            say(f"Emptying {found.id}.")
            emptying.empty(run.connection.client("s3"), found.id, run.account)
            progress.done.append(f"emptied {found.id}")


def _lift(
    run: Run, inventory: Inventory, progress: Progress, deleted: bool, claims: "Claims"
) -> None:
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
            claims.check,
            protections.Remembered(
                dict(claims.held.marker.authenticator), claims.keep_authenticator
            ),
        )
    except removal.MarkerChanged:
        raise
    except CloudError as error:
        if deleted:
            raise CloudError(f"{error} {progress.sentence()}") from None
        raise CloudError(
            f"{error} No file has been deleted. {progress.sentence()} "
            f"`{from_checkout('cloud down')} --cancel` cancels the removal."
        ) from None


class Claims:
    """This run's place in the marker. Each group of changes starts by writing to it, which fails
    if the marker is not the one this run wrote last; of two runs of `down` after deleting began,
    the one whose write lands first at each group goes on, and the other stops there."""

    def __init__(
        self, run: Run, s3: Any, held: removal.Held, token: str, progress: "Progress"
    ) -> None:
        self.run, self.s3, self.held, self.token, self.progress = run, s3, held, token, progress

    def check(self) -> None:
        """Read right before each call that turns something off, so that a run that stalled after
        its claim, and a cancel and an `up` that finished meanwhile, leave a gap of one call.
        Nothing is deleted without a claim of its own just before, which also marks deleting."""
        run = self.run
        now = removal.read_held(self.s3, run.bucket, run.account)
        if now is None or now.etag != self.held.etag:
            raise removal.MarkerChanged("The marker is not the one this run wrote.")
        self.progress.off = True

    def keep_authenticator(self, pool_id: str, settings: dict[str, Any]) -> None:
        """Writes a pool's authenticator app into the marker, before the pool is updated."""
        marker = self.held.marker
        self.held = removal.write(
            self.s3,
            self.run.bucket,
            self.run.account,
            self.held,
            replace(
                marker,
                authenticator={**marker.authenticator, pool_id: settings},
                token=self.token,
                step=marker.step + 1,
                settings_off=True,
            ),
        )

    def next(self, *, deleting: bool = False) -> None:
        run = self.run
        self.held = removal.claim(
            self.s3, run.bucket, run.account, self.held, self.token, deleting=deleting
        )


def _put_back(stack: bool) -> str:
    if stack:
        return "Your stack's next apply puts back what was turned off."
    return f"Run `{from_checkout('cloud up')}` to put back what was turned off."


def _changed(s3: Any, bucket: str, account: str, progress: Progress, token: str) -> CloudError:
    """What the owner is told when the marker is not the one this run wrote."""
    done = progress.sentence()
    again = (
        ""
        if progress.touched
        else f" Run `{from_checkout('cloud down')}` again to see what it shows now."
    )
    back = f" {_put_back(progress.stack)}" if progress.touched else ""
    now = removal.peek(s3, bucket, account)
    if now is None:
        gone = (
            "The removal marker is gone: another run of down finished the removal, or a cancel "
            "and `up` did. I stopped."
        )
        if not progress.touched:
            return CloudError(f"{gone} {done}{again}")
        return CloudError(f"{gone} {done} {_put_back(progress.stack)}")
    if now.cancelled_at:
        return CloudError(
            f"The removal was cancelled while I was working, so I stopped. {done}{back}{again}"
        )
    if now.token != token:
        return CloudError(
            "Another run of down wrote the removal marker first, so I stopped, and that run goes "
            f"on. {done} Run `{from_checkout('cloud down')}` again to finish whatever it leaves."
        )
    return CloudError(
        f"The removal marker changed while I was working, so I stopped. {done} {removal.way_on(now, progress.stack)}{again}"
    )


def _remove(run: Run, s3: Any, look: Look, progress: Progress, choice: removal.AppChoice) -> bool:
    """Runs the groups, proves the platform removed, and then removes what is outside it."""
    token = removal.new_token()
    try:
        held = _removing(run, s3, look, progress, token, choice)
        if not _finish(run, s3):
            return False
        return down_rest.finish(_target(run), held, lambda step: _stop(run, step))
    except removal.MarkerChanged:
        raise _changed(s3, run.bucket, run.account, progress, token) from None


def _removing(
    run: Run,
    s3: Any,
    look: Look,
    progress: Progress,
    token: str,
    choice: removal.AppChoice,
    stack: bool = False,
) -> removal.Held:
    inventory = look.inventory
    events, lam = run.connection.client("events"), run.connection.client("lambda")
    _recheck(run, progress)
    say("Marking the removal as started.")
    held, wrote = removal.take(
        s3, run.bucket, run.account, run.region, run.prefix, inventory, token, look.held, choice
    )
    progress.off = progress.off or held.marker.settings_off
    claims = Claims(run, s3, held, token, progress)
    if wrote:
        say(f"Wrote {run.bucket}/settings/removing.json.")
        progress.done.append("written the removal marker")
    _stop(run, "marker")

    _recheck(run, progress)
    claims.next()
    say("Turning off the schedule that wakes the worker, and holding the function that starts it.")
    halt.disable_schedule(events, inventory, claims.check)
    refused = halt.hold_lifecycle(lam, inventory, claims.check)
    if refused:
        say(f"{refused}, so I rely on stopping the worker again before each step that deletes.")
    progress.done.append(
        "turned off the schedule" + ("" if refused else " and held the lifecycle function")
    )
    _stop(run, "rule")

    _recheck(run, progress)
    claims.next()
    say("Stopping the worker.")
    _keep_stopped(run, inventory, claims)
    progress.done.append("stopped the worker")
    _stop(run, "worker")

    _recheck(run, progress)
    claims.next()
    if not stack:
        _unchanged(run, s3, inventory, progress)
    _lift(run, inventory, progress, bool(claims.held.marker.deleting_since), claims)
    _stop(run, "protections")

    _recheck(run, progress)
    claims.next(deleting=True)
    if not stack:
        _unchanged(run, s3, inventory, progress)
    _keep_stopped(run, inventory, claims)
    progress.done.append("started deleting")
    _empty(run, inventory, progress)
    _stop(run, "emptied")
    if stack:
        return claims.held

    _recheck(run, progress)
    claims.next(deleting=True)
    _keep_stopped(run, inventory, claims)
    _destroy(run, inventory)
    _stop(run, "destroyed")
    return claims.held


def _stacks(s3: Any, name: str, account: str) -> bool:
    return stack_owner.owner_of(s3, name, account) == stack_owner.MODULE


def _proof(connection: Connection, prefix: str) -> tuple[Any, str, str]:
    """What a cancel needs and no more: the derived state bucket is this account's and region's, it
    holds the settings this command wrote, and so (checked by the caller) the marker is this
    install's. Not the platform state, not OpenTofu, not the checkout."""
    who = identity.resolve(connection)
    s3 = connection.client("s3")
    name = bucket.name_for(who.account, connection.region, prefix)
    state = bucket.inspect(s3, name, who.account)
    stored = settings.read(s3, name, who.account) if state.exists and not state.problems else None
    if (
        not state.exists
        or state.problems
        or bucket.location(s3, name, who.account) != connection.region
        or not (
            existing.made_here(stored, who.account, connection.region, prefix)
            or _stacks(s3, name, who.account)
        )
    ):
        raise CloudError(
            f"Nothing here was set up by {relay_command('cloud up')}: there is no state bucket {name} of its "
            f"own for account {who.account}, region {connection.region}, prefix {prefix}. "
            "I changed nothing."
        )
    return s3, name, who.account


def _put_back_authenticator(connection: Connection, marker: removal.Marker) -> None:
    """Sets the authenticator app of each pool to what the removal saved of it."""
    cognito = connection.client("cognito-idp")
    for kind, ident in marker.things:
        if kind == "aws_cognito_user_pool":
            protections.restore(cognito, ident, marker.authenticator.get(ident))


def _cancel(connection: Connection, prefix: str) -> int:
    """Marks the removal cancelled and undoes nothing: `up` puts back what it turned off. The
    write is conditional, so it lands only if `down` has not started deleting, and `down` then
    stops at its next group. Running it again says the same and changes nothing."""
    s3, bucket_name, account = _proof(connection, prefix)
    stack = _stacks(s3, bucket_name, account)
    token = removal.new_token()
    for _ in range(5):
        held = removal.read_held(s3, bucket_name, account)
        if held is None:
            raise CloudError(
                "No removal of this install has begun, so there is nothing to cancel. I changed "
                "nothing."
            )
        marker = held.marker
        removal.require_same_install(marker, account, connection.region, prefix, bucket_name)
        if marker.deleting_since:
            raise CloudError(
                f"Deletion began on {marker.deleting_since[:10]}, so the removal can no longer be "
                f"cancelled. Run `{from_checkout('cloud down')}` to finish it. I changed nothing."
            )
        if marker.cancelled_at:
            _put_back_authenticator(connection, marker)
            if stack:
                removal.remove(s3, bucket_name, account, held)
            say(ALREADY_IN_A_STACK if stack else ALREADY)
            return 0
        try:
            cancelled = removal.cancel(s3, bucket_name, account, held, token)
        except removal.MarkerChanged:
            continue
        _put_back_authenticator(connection, marker)
        try:
            if stack:
                removal.remove(s3, bucket_name, account, cancelled)
        except removal.MarkerChanged:
            continue
        say(CANCELLED_IN_A_STACK if stack else CANCELLED)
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


def _finish(run: Run, s3: Any) -> bool:
    """True only when the state, read again, is readable and holds nothing. The marker stays
    until the state bucket goes with it."""
    try:
        text = settings.state_text(s3, run.bucket, run.account)
        left = None if text is None else len(states.parse(text).resources)
    except CloudError:
        left = None
    if left is None:
        say("")
        say(
            "I could not read the platform's state to check that it is empty, so I can't say it "
            f"is removed. Run `{from_checkout('cloud down')}` again."
        )
        return False
    if left:
        say("")
        say(
            f"The platform is not removed: its state still records {left} "
            f"resource{'' if left == 1 else 's'}. Run `{from_checkout('cloud down')}` again to plan "
            "what is left."
        )
        return False
    return True


def _target(run: Run) -> down_rest.Target:
    return down_rest.Target(run.connection, run.account, run.prefix, run.bucket, run.base)


def _after_the_platform(look: Look, connection: Connection, base: Path) -> int:
    """The state is readable and holds nothing. A removal that is deleting goes on from there;
    otherwise there is nothing for it to do."""
    found, marker = look.found, look.marker
    if look.held is None or marker is None or marker.cancelled_at or not marker.deleting_since:
        if marker is not None and not marker.cancelled_at:
            s3 = connection.client("s3")
            try:
                removal.finish(s3, found.bucket.name, found.account)
            except removal.MarkerChanged:
                raise _changed(s3, found.bucket.name, found.account, Progress(), "") from None
        say("Nothing is left in the platform's state.")
        return 0
    return _carry_on(connection, found.account, found.prefix, found.bucket.name, base, look.held)


def _carry_on(
    connection: Connection,
    account: str,
    prefix: str,
    bucket_name: str,
    base: Path,
    held: removal.Held,
) -> int:
    say(
        f"A removal of this install began on {held.marker.started_at[:10]} and the platform is "
        "gone. This run removes what is left."
    )
    target = down_rest.Target(connection, account, prefix, bucket_name, base)
    return 0 if down_rest.finish(target, held, _hook(connection)) else 1


def _hook(connection: Connection) -> Callable[[str], None]:
    def stop(step: str) -> None:
        if connection.stand_in is not None:
            connection.stand_in.reached(step)

    return stop


def _gone_from_the_state(
    connection: Connection, prefix: str, base: Path, given: str | None
) -> int | None:
    """What is left once the platform's state is deleted, which is the end of the state bucket:
    the marker, the bucket itself, and this install's files. None when the platform's state is
    there, or when nothing here is proved to be this install's."""
    who = identity.resolve(connection)
    s3 = connection.client("s3")
    name = bucket.name_for(who.account, connection.region, prefix)
    state = bucket.inspect(s3, name, who.account)
    target = down_rest.Target(connection, who.account, prefix, name, base)
    if not state.exists:
        if target.root.exists():
            say(down_rest.describe_rest(target, bucket_exists=False))
            if not prompts.confirm_account(who.account, given):
                say("That wasn't the account number, so I changed nothing.")
                return 1
            return 0 if down_rest.delete_folder(target) else 1
        return None
    if (
        state.problems
        or bucket.location(s3, name, who.account) != connection.region
        or settings.state_text(s3, name, who.account) is not None
    ):
        return None
    held = removal.read_held(s3, name, who.account)
    if held is None:
        if settings.read(s3, name, who.account) is None and down_rest.is_empty(
            s3, name, who.account
        ):
            say(down_rest.describe_rest(target, bucket_exists=True))
            if not prompts.confirm_account(who.account, given):
                say("That wasn't the account number, so I changed nothing.")
                return 1
            return 0 if down_rest.delete_empty_bucket(target) else 1
        return None
    marker = held.marker
    removal.require_same_install(marker, who.account, connection.region, prefix, name)
    stored = settings.read(s3, name, who.account)
    if marker.cancelled_at or not marker.deleting_since:
        return None
    if stored is not None and not existing.made_here(
        stored, who.account, connection.region, prefix
    ):
        return None
    return _carry_on(connection, who.account, prefix, name, base, held)


def _outputs(
    options: DownOptions, connection: Connection, name: str, record: Any
) -> tuple[list[list[str]], str]:
    assert options.outputs is not None
    known = commits.load(connection, name, record.account)
    return down_stack.things_of(
        connection, finish_outputs.read_source(options.outputs), record, known
    )


def _how_to_get(options: DownOptions, prefix: str) -> str:
    return "\n" + finish_outputs.how_to_get_them(
        profile=options.profile, region=options.region, prefix=prefix, subcommand="down"
    )


def _stack(
    options: DownOptions,
    connection: Connection,
    who: identity.Identity,
    name: str,
    prefix: str,
    environ: Mapping[str, str],
    base: Path,
) -> int:
    """An install the owner's own stack looks after: the groups that turn off, lift and empty, and
    then the owner's stack removes the platform. A rerun checks that it is gone and goes into the
    end that every removal has."""
    s3, account = connection.client("s3"), who.account
    record = module_record.read(s3, name, (account, connection.region, prefix))
    if record is None:
        raise CloudError(
            f"The prefix {prefix} in account {account} is claimed by `module`, which has not "
            f"recorded its answers. Run `{from_checkout('cloud module')}` again. I changed nothing."
        )
    if options.cancel:
        return _cancel(connection, prefix)
    bucket.require_safe(bucket.inspect(s3, name, account))
    held = removal.read_held(s3, name, account)
    marker = held.marker if held else None
    if marker is not None:
        removal.require_same_install(marker, account, connection.region, prefix, name)
    active = marker is not None and not marker.cancelled_at
    recorded: tuple[list[list[str]], str] | None = None
    if marker is not None and active:
        things, cli_env = marker.things, marker.cli_env
        rerun = False
        gone = None

        def check() -> down_check.Result:
            return down_check.look(
                connection,
                account,
                prefix,
                things,
                marker.keep_app_key,
                leave=frozenset(down_params.removable(marker.keep_app_key)),
            )

        if marker.deleting_since and things:
            gone = check()
            if gone.clean:
                assert held is not None
                return _carry_on(connection, account, prefix, name, base, held)
        if options.outputs is not None:
            try:
                new, shown = _outputs(options, connection, name, record)
            except CloudError as error:
                if not things:
                    raise
                raise CloudError(
                    f"{error} The removal already holds this install's ids, so run `uv run "
                    f"{relay_command('cloud down')}` without --outputs."
                ) from None
            added = [thing for thing in new if thing not in things]
            if added:
                recorded = ([*things, *added], cli_env or shown)
                things, cli_env = recorded
                say(
                    f"The outputs name {len(added)} things this removal did not know. I add them "
                    "after the account number."
                )
                rerun = True
        elif not things and not down_stack.nothing_in_aws(connection, prefix):
            raise CloudError(down_stack.APPLIED_SINCE + _how_to_get(options, prefix))
        if marker.deleting_since and not rerun:
            gone = gone or check()
            if gone.clean:
                assert held is not None
                return _carry_on(connection, account, prefix, name, base, held)
            back = down_stack.put_back(
                connection, down_stack.inventory_of(things, prefix, account, cli_env)
            )
            if not back:
                say(f"Not gone yet: {'; '.join(gone.left)}.")
                say(
                    "Your stack's apply has not happened, or it did not finish. I changed "
                    "nothing. Take the module block out of your stack, apply it, and run "
                    f"`{from_checkout('cloud down')}` again."
                )
                return 1
            say(
                f"An apply that left the block in your stack put back {', '.join(back)}. "
                "I turn them off again, after the account number."
            )
    elif options.outputs is not None:
        things, cli_env = _outputs(options, connection, name, record)
    elif down_stack.nothing_in_aws(connection, prefix):
        things, cli_env = [], ""
        say(down_stack.NEVER_APPLIED)
    else:
        raise CloudError(down_stack.NO_OUTPUTS + _how_to_get(options, prefix))
    inventory = down_stack.inventory_of(things, prefix, account, cli_env)
    found = reading.read(connection, prefix)
    look = Look(found, inventory, held)
    app = down_app.decide(
        connection.client("ssm"),
        github_step.host_for(connection.stand_in),
        options.keep_github_app,
        look.marker,
    )
    choice = removal.AppChoice(app.keep, app.name, app.url)
    run = Run(
        sources.find(base),
        base,
        connection,
        found.identity,
        Layout.for_target(base, account, found.region, prefix),
        environ,
        prefix,
        record.owner_email,
        record.month_limit_usd,
        name,
    )
    facts = _facts(look, options, environ, app, base)
    say(down_screen.render(replace(facts, stack=bool(things))))
    if not prompts.confirm_account(account, options.confirm_account):
        say("That wasn't the account number, so I changed nothing.")
        return 1
    progress = Progress(stack=True)
    _recheck(run, progress)
    if recorded is not None and held is not None:
        held = removal.record(s3, name, account, held, *recorded)
        look = replace(look, held=held)
    token = removal.new_token()
    try:
        done = _removing(run, s3, look, progress, token, choice, stack=True)
    except removal.MarkerChanged:
        raise _changed(s3, name, account, progress, token) from None
    if not things:
        return _carry_on(connection, account, prefix, name, base, done)
    say("")
    say(down_stack.NEXT_STEP)
    return 3


def _down(
    options: DownOptions, stand_in: StandIn | None, environ: Mapping[str, str], base: Path
) -> int:
    refuse_endpoint_variables(environ)
    plain = without_aws(environ)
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
    who = identity.resolve(connection)
    owner_s3 = connection.client("s3")
    owner_bucket = bucket.name_for(who.account, connection.region, prefix)
    if (
        bucket.inspect(owner_s3, owner_bucket, who.account).exists
        and stack_owner.owner_of(owner_s3, owner_bucket, who.account) == stack_owner.MODULE
    ):
        return _stack(options, connection, who, owner_bucket, prefix, environ, base)
    if options.cancel:
        return _cancel(connection, prefix)
    resumed = _gone_from_the_state(connection, prefix, base, options.confirm_account)
    if resumed is not None:
        return resumed
    source = sources.find(base)
    source.require(plain, ("tofu",))
    tools.check_tofu(source, plain)
    look = _look(connection, prefix, source)
    found = look.found
    s3 = connection.client("s3")
    if not look.inventory.resources:
        return _after_the_platform(look, connection, base)
    app = down_app.decide(
        connection.client("ssm"),
        github_step.host_for(connection.stand_in),
        options.keep_github_app,
        look.marker,
    )
    choice = removal.AppChoice(app.keep, app.name, app.url)
    layout = Layout.for_target(base, found.account, found.region, prefix)
    layout.create()
    stored = found.settings
    assert stored is not None
    run = Run(
        source,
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
    say(down_screen.render(_facts(look, options, environ, app, base)))
    if not prompts.confirm_account(found.account, options.confirm_account):
        say("That wasn't the account number, so I changed nothing.")
        return 1
    progress = Progress()
    _recheck(run, progress)
    again = _look(connection, prefix, source)
    _, checked, replanned = _plan(run, again.inventory)
    checked.unlink(missing_ok=True)
    if again.inventory.fingerprint() != look.inventory.fingerprint() or replanned != planned:
        raise CloudError(CHANGED)
    return 0 if _remove(run, s3, look, progress, choice) else 1
