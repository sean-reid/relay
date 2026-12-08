"""Keeping the worker down while it is removed. The schedule is turned off, the lifecycle function
that starts the machine is held at zero concurrency, and the machine is stopped, then checked
again before the buckets are emptied and before the destroy, since the API can start it too."""

import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory

STOP_SECONDS = 600
STOP_POLL_SECONDS = 5
DEFAULT_TIMEOUT_SECONDS = 900
AWAKE = ("pending", "running")
GONE = {"ResourceNotFoundException", "ResourceNotFound"}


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
            if _code(error) not in GONE:
                raise CloudError(
                    f"EventBridge would not turn off the rule {name} ({_code(error)}). Allow "
                    "events:DisableRule and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach EventBridge to turn off {name} ({type(error).__name__}). "
                "Run me again."
            ) from None


def lifecycle_name(inventory: Inventory) -> str | None:
    found = inventory.one("aws_lambda_function", "lifecycle")
    return str(found.attributes.get("function_name") or "") or None if found else None


REFUSED = {"InvalidParameterValueException", "LimitExceededException"}


def hold_lifecycle(lam: Any, inventory: Inventory) -> str | None:
    """Sets the lifecycle function's reserved concurrency to zero, so no call of it can start the
    machine again, and returns None. A new account has a Lambda limit of 10 in all, which can
    refuse that; then the reason comes back, and the repeated stop checks carry the run."""
    name = lifecycle_name(inventory)
    if name is None:
        return None
    try:
        lam.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=0)
    except ClientError as error:
        if _code(error) in GONE:
            return None
        if _code(error) in REFUSED:
            return f"Lambda would not hold the function {name} ({_code(error)})"
        raise CloudError(
            f"Lambda would not hold the function {name} ({_code(error)}). Allow "
            "lambda:PutFunctionConcurrency and run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Lambda to hold {name} ({type(error).__name__}). Run me again."
        ) from None
    return None


def release_lifecycle(lam: Any, inventory: Inventory) -> None:
    """Takes the hold off again, for a removal that is cancelled."""
    name = lifecycle_name(inventory)
    if name is None:
        return
    try:
        lam.delete_function_concurrency(FunctionName=name)
    except ClientError as error:
        if _code(error) not in GONE:
            raise CloudError(
                f"Lambda would not give the function {name} its concurrency back "
                f"({_code(error)}). Allow lambda:DeleteFunctionConcurrency and run me again."
            ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Lambda to release {name} ({type(error).__name__}). Run me again."
        ) from None


def enable_schedule(events: Any, inventory: Inventory) -> None:
    for rule in inventory.of("aws_cloudwatch_event_rule"):
        name = str(rule.attributes.get("name") or "")
        if not name:
            continue
        try:
            events.enable_rule(Name=name)
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"EventBridge would not turn on the rule {name} ({_code(error)}). Allow "
                    "events:EnableRule and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach EventBridge to turn on {name} ({type(error).__name__}). "
                "Run me again."
            ) from None


def state_of(ec2: Any, inventory: Inventory) -> str | None:
    """The machine's state, None when there is no machine or EC2 does not know it."""
    machine = inventory.one("aws_instance", "worker")
    if machine is None or not machine.id:
        return None
    try:
        found = ec2.describe_instances(InstanceIds=[machine.id])
        return str(found["Reservations"][0]["Instances"][0]["State"]["Name"])
    except ClientError as error:
        if _code(error) == "InvalidInstanceID.NotFound":
            return None
        raise CloudError(
            f"EC2 would not tell me the state of the worker {machine.id} ({_code(error)}). "
            "Run me again once that is fixed."
        ) from None
    except (BotoCoreError, IndexError, KeyError) as error:
        raise CloudError(
            f"I couldn't read the state of the worker {machine.id} ({type(error).__name__}). "
            "Run me again."
        ) from None


def stop_worker(ec2: Any, inventory: Inventory, *, poll: float = STOP_POLL_SECONDS) -> bool:
    """Stops the machine the state records and waits for it, at most STOP_SECONDS. True when it
    was awake."""
    machine = inventory.one("aws_instance", "worker")
    state = state_of(ec2, inventory)
    if machine is None or state is None or state in ("stopped", "terminated", "shutting-down"):
        return False
    try:
        if state == "pending":
            ec2.get_waiter("instance_running").wait(
                InstanceIds=[machine.id],
                WaiterConfig={"Delay": poll, "MaxAttempts": max(int(STOP_SECONDS // poll), 1)},
            )
            state = "running"
        if state == "running":
            ec2.stop_instances(InstanceIds=[machine.id])
        ec2.get_waiter("instance_stopped").wait(
            InstanceIds=[machine.id],
            WaiterConfig={"Delay": poll, "MaxAttempts": max(int(STOP_SECONDS // poll), 1)},
        )
    except WaiterError:
        raise CloudError(
            f"The worker {machine.id} was still not stopped after {STOP_SECONDS // 60} minutes. "
            "Run me again."
        ) from None
    except ClientError as error:
        if _code(error) == "InvalidInstanceID.NotFound":
            return False
        raise CloudError(
            f"EC2 would not stop the worker {machine.id} ({_code(error)}). Run me again once "
            "that is fixed."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't stop the worker {machine.id} ({type(error).__name__}). It may still be "
            "running. Run me again."
        ) from None
    return True


def _timeout(lam: Any, inventory: Inventory) -> int:
    name = lifecycle_name(inventory)
    try:
        return int(lam.get_function_configuration(FunctionName=name)["Timeout"]) if name else 0
    except (ClientError, BotoCoreError, KeyError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS


def keep_stopped(
    ec2: Any,
    lam: Any,
    inventory: Inventory,
    say: Callable[[str], None],
    *,
    poll: float = STOP_POLL_SECONDS,
    sleep: Callable[[float], Any] = time.sleep,
) -> None:
    """Stops the machine and makes sure it stays stopped. A machine that is awake again after
    the stop was started by a call already under way, so the function's own timeout is waited
    out, once, and the machine is stopped again."""
    stop_worker(ec2, inventory, poll=poll)
    if state_of(ec2, inventory) not in AWAKE:
        return
    seconds = _timeout(lam, inventory)
    say(
        f"The worker started again while I was stopping it. I'm waiting {seconds} seconds, the "
        "time a call of the lifecycle function can take, and then I stop it again."
    )
    sleep(seconds)
    stop_worker(ec2, inventory, poll=poll)
    again = state_of(ec2, inventory)
    if again in AWAKE:
        raise CloudError(
            f"The worker is {again} again after I stopped it twice, so something is still "
            "starting it. Whatever was done before this stays done. Find what starts it and run "
            "me again."
        )
