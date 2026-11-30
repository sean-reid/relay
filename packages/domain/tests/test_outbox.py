from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.outbox import Delivery, DeliveryState, Failed
from relay_domain.schema import PUBLISHED

T0 = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)


def delivery(**changes: Any) -> Delivery:
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "key": "run/0194f5a0-0000-7000-8000-000000000001/merged",
        "kind": "run_finished",
        "first_tried_at": T0,
        "last_tried_at": T0,
        "tries": 1,
        "state": DeliveryState.SENT,
        "sent_at": T0,
        "version": 0,
    }
    return Delivery.model_validate(fields | changes)


def test_a_delivery_is_published_as_a_schema() -> None:
    assert PUBLISHED["delivery"] is Delivery


def test_a_sent_delivery_carries_its_send_time_and_no_error() -> None:
    assert delivery().error is None
    with pytest.raises(ValidationError, match="send time"):
        delivery(sent_at=None)
    with pytest.raises(ValidationError, match="no error"):
        delivery(error="ChannelError")


@pytest.mark.parametrize("state", [DeliveryState.FAILED, DeliveryState.GIVEN_UP])
def test_a_delivery_that_was_not_sent_names_its_error_and_has_no_send_time(
    state: DeliveryState,
) -> None:
    assert delivery(state=state, sent_at=None, error="ChannelError").error == "ChannelError"
    with pytest.raises(ValidationError, match="names its error"):
        delivery(state=state, sent_at=None)
    with pytest.raises(ValidationError, match="send time"):
        delivery(state=state, error="ChannelError")


def test_the_last_try_is_not_before_the_first() -> None:
    with pytest.raises(ValidationError, match="last try"):
        delivery(last_tried_at=T0 - timedelta(seconds=1))


@pytest.mark.parametrize("key", ["", "run", "run/", "Run/abc", "run/a b", "run/a/../b", "run//x"])
def test_a_key_is_a_prefix_and_ids(key: str) -> None:
    with pytest.raises(ValidationError):
        delivery(key=key)


@pytest.mark.parametrize("error", ["", "bad word", "x" * 65, "1Error", "it failed: token abc"])
def test_an_error_is_a_type_name_and_nothing_else(error: str) -> None:
    with pytest.raises(ValidationError):
        delivery(state=DeliveryState.FAILED, sent_at=None, error=error)
    with pytest.raises(ValueError, match="type name"):
        Failed(error)


def test_unknown_fields_and_zero_tries_are_refused() -> None:
    with pytest.raises(ValidationError):
        delivery(extra=1)
    with pytest.raises(ValidationError):
        delivery(tries=0)
