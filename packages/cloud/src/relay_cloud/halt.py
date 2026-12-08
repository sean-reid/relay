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


def release_lifecycle(lam: Any, inventory: Inventory, before: int | None = None) -> None:
    """Gives the function the reserved concurrency it had: none, or the number recorded."""
    name = lifecycle_name(inventory)
    if name is None:
        return
    try:
        if before is None:
            lam.delete_function_concurrency(FunctionName=name)
        else:
            lam.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=before)
    except ClientError as error:
        if _code(error) not in GONE:
            raise CloudError(
                f"Lambda would not give the function {name} its concurrency back "
                f"({_code(error)}). Allow lambda:DeleteFunctionConcurrency and "
                "lambda:PutFunctionConcurrency and run me again."
            ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach Lambda to release {name} ({type(error).__name__}). Run me again."
        ) from None


def snapshot(events: Any, lam: Any, inventory: Inventory) -> dict[str, Any]:
    """The schedule's state and the function's reserved concurrency as they are, for the marker."""
    rules: dict[str, str] = {}
    for rule in inventory.of("aws_cloudwatch_event_rule"):
        name = str(rule.attributes.get("name") or "")
        try:
            if name:
                rules[name] = str(events.describe_rule(Name=name)["State"])
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"EventBridge would not describe the rule {name} ({_code(error)}). Allow "
                    "events:DescribeRule and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach EventBridge to read {name} ({type(error).__name__})."
            ) from None
    concurrency: dict[str, int | None] = {}
    function = lifecycle_name(inventory)
    if function:
        try:
            held = lam.get_function_concurrency(FunctionName=function)
            concurrency[function] = held.get("ReservedConcurrentExecutions")
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"Lambda would not tell me the concurrency of {function} ({_code(error)}). "
                    "Allow lambda:GetFunctionConcurrency and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach Lambda to read {function} ({type(error).__name__})."
            ) from None
    return {"rules": rules, "concurrency": concurrency}


def restore_schedule(events: Any, inventory: Inventory, rules: dict[str, str]) -> None:
    """Puts each rule back in the state the marker recorded; one with none recorded goes on."""
    for rule in inventory.of("aws_cloudwatch_event_rule"):
        name = str(rule.attributes.get("name") or "")
        if not name:
            continue
        try:
            if rules.get(name, "ENABLED") == "ENABLED":
                events.enable_rule(Name=name)
            else:
                events.disable_rule(Name=name)
        except ClientError as error:
            if _code(error) not in GONE:
                raise CloudError(
                    f"EventBridge would not change the rule {name} ({_code(error)}). Allow "
                    "events:EnableRule and events:DisableRule and run me again."
                ) from None
        except BotoCoreError as error:
            raise CloudError(
                f"I couldn't reach EventBridge to change {name} ({type(error).__name__}). "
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


def _state_or_unknown(ec2: Any, inventory: Inventory) -> str:
    try:
        return state_of(ec2, inventory) or "not there"
    except CloudError:
        return "in a state I couldn't read"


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
    except WaiterError as error:
        if "Max attempts exceeded" in str(error):
            raise CloudError(
                f"The worker {machine.id} was still not stopped after {STOP_SECONDS // 60} "
                "minutes. Run me again."
            ) from None
        now = _state_or_unknown(ec2, inventory)
        raise CloudError(
            f"EC2 would not let me wait for the worker {machine.id} to stop: it is {now}, "
            f"which is not a state that ends in stopped ({str(error)[:200]}). Run me again once "
            "that is cleared."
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
