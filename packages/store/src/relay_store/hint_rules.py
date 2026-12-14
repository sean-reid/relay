"""What both stores decide the same way about hints: the id a hint may have, and delivery."""

import re
from datetime import datetime

from relay_domain.hints import HINT_ID_PATTERN, Hint
from relay_store.errors import UnknownHintError

HINT_ID = re.compile(HINT_ID_PATTERN)


def delivered(held: Hint | None, hint_id: str, attempt_id: str, at: datetime) -> Hint | None:
    """`held` marked as delivered to `attempt_id`, or None if it was delivered already."""
    if held is None:
        raise UnknownHintError(f"no hint {hint_id}")
    if held.delivered:
        return None
    return Hint.model_validate(
        {
            **held.model_dump(),
            "delivered_to": attempt_id,
            "delivered_at": at,
            "version": held.version + 1,
        }
    )
