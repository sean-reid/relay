"""`down`, in order. Nothing in AWS changes before the owner types the account number, and each
step after it can be run again.

The steps are: the marker, the schedule that wakes the worker, the worker, the two protections,
the buckets, then the destroy through a configuration with no resources. Parameters outside the
state, the state bucket and the files on this computer are not part of this version.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

from relay_cloud import (
    checkout,
    destroy_plan,
    down_read,
    down_screen,
    emptying,
    identity,
    ownership,
    preview,
    prompts,
    protections,
    removal,
    signals,
    stub,
    tools,
)
from relay_cloud import install as reading
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.layout import Layout, home_directory
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_cloud.target import region_for
from relay_cloud.tofu import Tofu

STOP_SECONDS = 600
STOP_POLL_SECONDS = 5


@dataclass(frozen=True)
class DownOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    confirm_account: str | None = None


def _stop(run: Run, step: str) -> None:
    if run.stand_in is not None:
        run.stand_in.reached(step)


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "an error")


def disable_schedule(events: Any, inventory: Inventory) -> None:
    """Turns off the rule that wakes the worker every few minutes, by the name the state records."""
    for rule in inventory.of("aws_cloudwatch_event_rule"):
        name = str(rule.attributes.get("name") or "")
        if not name:
            continue
        try:
            events.disable_rule(Name=name)
        except ClientError as error:
            if _code(error) != "ResourceNotFoundException":
                raise CloudError(
                    f"EventBridge would not turn off the rule {name} ({_code(error)}). Nothing "
                    "was deleted. Allow events:DisableRule and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach EventBridge to turn off {name} ({type(error).__name__}). "
                "Run me again."
            ) from None


def stop_worker(ec2: Any, inventory: Inventory, *, poll: float = STOP_POLL_SECONDS) -> bool:
    """Stops the machine the state records and waits for it, at most STOP_SECONDS. True when it
    was awake."""
    machine = inventory.one("aws_instance", "worker")
    if machine is None or not machine.id:
        return False
    try:
        state = ec2.describe_instances(InstanceIds=[machine.id])["Reservations"][0]["Instances"][0][
            "State"
        ]["Name"]
        if state in ("pending", "running"):
            ec2.stop_instances(InstanceIds=[machine.id])
        if state in ("stopped", "terminated", "shutting-down"):
            return False
        ec2.get_waiter("instance_stopped").wait(
            InstanceIds=[machine.id],
            WaiterConfig={"Delay": poll, "MaxAttempts": max(int(STOP_SECONDS // poll), 1)},
        )
    except WaiterError:
        raise CloudError(
            f"The worker {machine.id} was still not stopped after {STOP_SECONDS // 60} minutes. "
            "Nothing was deleted. Run me again."
        ) from None
    except ClientError as error:
        if _code(error) == "InvalidInstanceID.NotFound":
            return False
        raise CloudError(
            f"EC2 would not stop the worker {machine.id} ({_code(error)}). Nothing was deleted. "
            "Run me again once that is fixed."
        ) from None
    except (BotoCoreError, IndexError, KeyError) as error:
        raise CloudError(
            f"I couldn't stop the worker {machine.id} ({type(error).__name__}). It may still be "
            "running. Nothing was deleted. Run me again."
        ) from None
    return True


def _facts(
    found: reading.Install, inventory: Inventory, options: DownOptions, environ: Mapping[str, str]
) -> down_screen.Facts:
    connection = found.connection
    marker = removal.read(connection.client("s3"), found.bucket.name, found.account)
    volume = inventory.one("aws_ebs_volume", "worker_data")
    return down_screen.Facts(
        account=found.account,
        region=found.region,
        profile=options.profile or environ.get("AWS_PROFILE"),
        prefix=found.prefix,
        set_up=down_read.set_up_on(connection.client("s3"), found.bucket.name, found.account),
        history=down_read.history(connection, inventory, found.account),
        disk_gb=int(volume.attributes.get("size") or 0) if volume else None,
        users=down_read.users(connection.client("cognito-idp"), inventory),
        settings=len(inventory.of("aws_ssm_parameter")),
        worker=inventory.one("aws_instance", "worker") is not None,
        awake=down_read.awake(connection.client("ec2"), inventory),
        resuming=marker.started_at if marker else None,
        state_bucket=found.bucket.name,
    )


def _recheck(run: Run) -> None:
    again = identity.current_account(run.connection)
    if again != run.account:
        raise CloudError(
            f"The profile now answers as account {again}, and you read account {run.account} "
            "on the screen. I changed nothing. Run me again."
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


def _remove(run: Run, s3: Any, inventory: Inventory) -> None:
    say("Marking the removal as started.")
    if removal.begin(s3, run.bucket, run.account, run.region, run.prefix, inventory):
        say(f"Wrote {run.bucket}/settings/removing.json.")
    _stop(run, "marker")
    say("Turning off the schedule that wakes the worker.")
    disable_schedule(run.connection.client("events"), inventory)
    _stop(run, "rule")
    say("Stopping the worker.")
    stop_worker(run.connection.client("ec2"), inventory)
    _stop(run, "worker")
    lifted = protections.lift(
        run.connection.client("dynamodb"), run.connection.client("cognito-idp"), inventory
    )
    if lifted:
        say(f"Lifted the deletion protection on {' and '.join(lifted)}.")
    _stop(run, "protections")
    for bucket in inventory.of("aws_s3_bucket"):
        if bucket.id:
            say(f"Emptying {bucket.id}.")
            emptying.empty(run.connection.client("s3"), bucket.id, run.account)
    _stop(run, "emptied")
    _recheck(run)
    _destroy(run, inventory)
    _stop(run, "destroyed")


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
        options.profile, region_for(options.profile, options.region, environ), stand_in
    )
    found = reading.read(connection, prefix)
    inventory = ownership.verify(found)
    ownership.verify_parameters(connection.client("ssm"), inventory)
    ownership.verify_live(connection, inventory, prefix)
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
    _, checked, _ = _plan(run, inventory)
    checked.unlink(missing_ok=True)
    say(down_screen.render(_facts(found, inventory, options, environ)))
    if not prompts.confirm_account(found.account, options.confirm_account):
        say("That wasn't the account number, so I changed nothing.")
        return 1
    _recheck(run)
    _remove(run, connection.client("s3"), inventory)
    say("")
    say(
        f"Removed the platform from account {found.account}. I did not check that nothing is "
        f"left. Still there: the state bucket {found.bucket.name}, the keys under /relay/secrets/ "
        "in Parameter Store, and the files under ~/.relay."
    )
    return 0
