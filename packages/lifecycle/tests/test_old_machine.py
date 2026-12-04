"""A machine release from before the recovery loads every lifecycle record the function writes for
one, and never sees the item the function keeps its steps in."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal

import pytest
from hung_fixture import LOST, MIN, add, boot, running
from pydantic import Field

from relay_domain.base import Contract
from relay_domain.events import UtcDatetime
from relay_domain.lifecycle import KEY_PATTERN, Beat, LifecycleRecord, Sleep
from relay_domain.recoveries import Action
from relay_store.dynamo_items import s
from relay_store.dynamo_lifecycle import PARTITION, SORT_KEY
from rig_fixture import Rig


class OldKind(StrEnum):
    """The alert kinds of the first machine release that read this record."""

    NO_HEARTBEAT = "no_heartbeat"
    START_FAILED = "start_failed"
    UPDATE_FAILED = "update_failed"


class OldAlert(Contract):
    kind: OldKind
    at: UtcDatetime
    key: str = Field(pattern=KEY_PATTERN)


class OldRecord(Contract):
    schema_version: Literal["1.0"]
    version: int = Field(ge=0)
    sleep: Sleep | None = None
    beat: Beat | None = None
    alert: OldAlert | None = None
    written_at: UtcDatetime


def stored(rig: Rig, sort_key: str) -> str | None:
    records = rig.store.records
    found = records.client.get_item(  # type: ignore[attr-defined]
        TableName=records.table_name,  # type: ignore[attr-defined]
        Key={"pk": s(PARTITION), "sk": s(sort_key)},
        ConsistentRead=True,
    ).get("Item")
    return None if found is None else str(found["record"]["S"])


def loads(rig: Rig) -> OldRecord:
    text = stored(rig, SORT_KEY)
    assert text is not None
    return OldRecord.model_validate_json(text)


def hang(rig: Rig) -> tuple[datetime, datetime]:
    hung = rig.now
    launched = hung - timedelta(hours=2)
    boot(rig, launched, (hung,))
    return hung, launched


def test_the_stopped_notice_loads(rig: Rig) -> None:
    hung, launched = hang(rig)
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    held = loads(rig).alert
    assert held is not None
    assert held.kind is OldKind.NO_HEARTBEAT
    assert held.key.endswith(":stopped")


def test_the_failed_notice_loads(rig: Rig) -> None:
    hung, launched = hang(rig)
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    running(rig, hung + 41 * MIN, launched, state="stopping", stop=True)
    running(rig, hung + 57 * MIN, launched, state="stopping", message=True)
    held = loads(rig).alert
    assert held is not None
    assert held.key.endswith(":failed")


def test_the_gave_up_notice_loads(rig: Rig) -> None:
    hung, launched = hang(rig)
    for hours in (9, 4):
        add(rig, hung - timedelta(hours=hours + 1), hung - timedelta(hours=hours))
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), message=True)
    held = loads(rig).alert
    assert held is not None
    assert held.key.endswith(":gaveup")


def test_the_machine_waking_keeps_the_record_loadable(rig: Rig) -> None:
    hung, launched = hang(rig)
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    rig.store.lifecycle.woke(hung + 40 * MIN)
    assert loads(rig).alert is not None


def test_the_steps_are_kept_where_the_machine_does_not_read(rig: Rig) -> None:
    hung, launched = hang(rig)
    running(rig, hung + 25 * MIN, launched, ping=(LOST, hung + MIN), stop=False, message=True)
    steps = stored(rig, "RECOVERY")
    assert steps is not None
    assert '"stop"' in steps
    assert SORT_KEY != "RECOVERY"
    read = rig.store.lifecycle.read()
    assert read is not None
    assert read.model_dump_json() == stored(rig, SORT_KEY)
    with pytest.raises(ValueError, match="kind"):
        OldAlert(kind="dropped_notices", at=hung, key="k")
    add(rig, launched, hung + 26 * MIN, Action.FORCE)
    assert LifecycleRecord.model_validate_json(stored(rig, SORT_KEY) or "") == read
