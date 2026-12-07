"""What the budget and the report take from one evidence object, small enough to keep."""

import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from relay_domain.evidence import Evidence
from relay_store.evidence import PROVISIONAL_DETAIL

EVIDENCE_COUNTS = ("turns", "requests", "input_tokens", "output_tokens")
EVIDENCE_TEXT = ("model", "effort")
USD = re.compile(r"\d{1,15}\.\d{2,12}")
MAX_TEXT = 128
Text = Annotated[str, Field(max_length=MAX_TEXT)]
Count = Annotated[StrictInt, Field(ge=0, lt=2**63)]


def fields_of(data: dict[str, Any]) -> dict[str, Any]:
    """What the report shows of an attempt's evidence: a field of the wrong type is None."""
    fields: dict[str, Any] = {}
    for name in EVIDENCE_TEXT:
        value = data.get(name)
        fields[name] = value if isinstance(value, str) else None
    for name in EVIDENCE_COUNTS:
        value = data.get(name)
        counted = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        fields[name] = value if counted else None
    replaced = data.get("subject_replaced")
    fields["subject_replaced"] = replaced if isinstance(replaced, bool) else None
    cost = data.get("ledger_usd")
    fields["ledger_usd"] = cost if isinstance(cost, str) and USD.fullmatch(cost) else None
    return fields


def nanos_of(value: object) -> int | None:
    """`value` when it is a non-negative integer, as the controller reads spend, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class Shown(BaseModel):
    """`fields_of`, in its order."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    model: Text | None
    effort: Text | None
    turns: Count | None
    requests: Count | None
    input_tokens: Count | None
    output_tokens: Count | None
    subject_replaced: StrictBool | None
    ledger_usd: Annotated[str, Field(pattern=USD.pattern)] | None


class Meter(BaseModel):
    """One evidence object as the budget and the report read it. `ok` is whether `Evidence`
    accepts it; `ledger` and `held` are None when absent or not a non-negative integer, except
    that an absent `held` is 0."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ok: bool
    month: Annotated[str, Field(max_length=16)] | None
    ledger: Count | None
    held: Count | None
    provisional: bool
    shown: Shown

    @property
    def spent(self) -> int | None:
        """What the attempt's final evidence says it cost, as the controller reads it; None when
        it is provisional or its figures are missing or wrong."""
        if self.provisional or self.ledger is None or self.held is None:
            return None
        return self.ledger + self.held

    def counts_toward(self, month: str, *, unstamped: bool) -> bool:
        return self.month == month or (self.month is None and unstamped)


def meter_of(data: dict[str, Any]) -> Meter | None:
    """The meter of an evidence object, None when a figure or text in it is too large to keep."""
    try:
        item = Evidence.model_validate(data)
    except ValidationError:
        item = None
    held = data.get("held_nanos", 0)
    try:
        return Meter(
            ok=item is not None,
            month=None if item is None else item.month,
            ledger=nanos_of(data.get("ledger_nanos")),
            held=nanos_of(held),
            provisional=data.get("detail") == PROVISIONAL_DETAIL,
            shown=Shown.model_validate(fields_of(data)),
        )
    except ValidationError:
        return None
