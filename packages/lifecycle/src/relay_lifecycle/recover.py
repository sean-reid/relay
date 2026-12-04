"""The step of a tick that stops a hung machine: read what shows it hung, ask EC2, remember it.

Nothing here may fail a tick over a permission: a call the role refuses is one line in the log
and the tick goes on as it did before this step existed.
"""

import logging
from dataclasses import dataclass
from datetime import datetime

from botocore.exceptions import BotoCoreError, ClientError

from relay_domain.lifecycle import LifecycleRecord
from relay_domain.recoveries import Recovery
from relay_lifecycle.aws import Aws, Halted, Ping
from relay_lifecycle.connection import Store
from relay_lifecycle.deadline import TickDeadlineError
from relay_lifecycle.decide import Instance, Raise, State
from relay_lifecycle.hung import Plan, plan, silence
from relay_store.errors import StoreError

LOG = logging.getLogger("relay_lifecycle")
UNREACHABLE = (ClientError, BotoCoreError, TickDeadlineError)


@dataclass(frozen=True)
class Recovered:
    """What the step did. `notice` is what to tell the owner; `hold` says the machine is still
    quiet and an alert about it is held, so the tick must not clear it."""

    notice: Raise | None = None
    hold: bool = False
    step: str | None = None


def recover(
    aws: Aws,
    store: Store,
    instance_id: str,
    instance: Instance,
    record: LifecycleRecord | None,
    now: datetime,
    problems: list[Exception],
) -> Recovered:
    launched = instance.launched_at
    if launched is None or instance.state not in (State.RUNNING, State.STOPPING):
        return Recovered()
    quiet = silence(launched, record, now)
    if quiet is None:
        return Recovered()
    held = None if record is None else record.alert
    hold = held is not None and held.key.startswith(
        f"no_heartbeat:{launched.strftime('%Y%m%dT%H%M%SZ')}:"
    )
    try:
        history = store.recoveries.read()
    except StoreError as error:
        LOG.error("recovery cannot read its record: %s", type(error).__name__)
        problems.append(error)
        return Recovered(hold=hold)
    ping: Ping | None = None
    if instance.state is State.RUNNING and not (history and history.of(launched)):
        try:
            ping = aws.ping(instance_id)
        except UNREACHABLE as error:
            _refused("DescribeInstanceInformation", error)
            return Recovered(hold=hold)
        if ping is None:
            LOG.warning("recovery: Systems Manager does not list the machine; it is only alerted")
    step = plan(instance.state, launched, quiet, ping, history, now)
    if step.stop and not _stopped(aws, instance_id, step):
        return Recovered(hold=hold)
    if step.record is not None:
        try:
            store.recoveries.add(Recovery(launched_at=launched, at=now, action=step.record))
        except StoreError as error:
            LOG.error("recovery did not record %s: %s", step.record.value, type(error).__name__)
            problems.append(error)
    name = None if step.record is None else step.record.value
    return Recovered(step.notice, hold or step.notice is not None, name)


def _stopped(aws: Aws, instance_id: str, step: Plan) -> bool:
    try:
        halted = aws.stop(instance_id, step.force)
    except TickDeadlineError as error:
        halted = Halted(type(error).__name__)
    if halted.error is not None:
        LOG.warning(
            "recovery: EC2 refused StopInstances with %s; a hung machine is only alerted",
            halted.error,
        )
    return halted.error is None


def _refused(call: str, error: Exception) -> None:
    code = (
        error.response["Error"]["Code"] if isinstance(error, ClientError) else type(error).__name__
    )
    LOG.warning("recovery: %s failed with %s; a hung machine is only alerted", call, code)
