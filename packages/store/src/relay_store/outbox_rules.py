"""What both stores decide the same way about a delivery."""

from datetime import datetime, timedelta

from relay_domain.outbox import Delivery, DeliveryState, Failed, Outcome
from relay_store.outbox import Recorded

GIVE_UP_AFTER = timedelta(hours=24)


def decide(key: str, kind: str, held: Delivery | None, outcome: Outcome, at: datetime) -> Recorded:
    """The delivery after `outcome` is recorded at `at`, given the delivery `held`.

    A sent or given up delivery is final. Otherwise the try is counted, and a failure more than
    a day after the first try gives up. A sent outcome wins over a day of failures.
    """
    if held is not None and held.state is not DeliveryState.FAILED:
        return Recorded(held, False)
    first = at if held is None else held.first_tried_at
    state: DeliveryState = DeliveryState.SENT
    error: str | None = None
    sent_at: datetime | None = at
    if isinstance(outcome, Failed):
        given_up = at - first > GIVE_UP_AFTER
        state = DeliveryState.GIVEN_UP if given_up else DeliveryState.FAILED
        error, sent_at = outcome.error, None
    return Recorded(
        Delivery(
            schema_version="1.0",
            key=key,
            kind=kind if held is None else held.kind,
            first_tried_at=first,
            last_tried_at=at if held is None else max(at, held.last_tried_at),
            tries=1 if held is None else held.tries + 1,
            state=state,
            error=error,
            sent_at=sent_at,
            version=0 if held is None else held.version + 1,
        ),
        True,
    )
