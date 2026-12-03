"""The gross ceiling above which a run needs its owner's approval, and the one comparison."""

from decimal import Decimal

RUN_APPROVAL_USD = Decimal("25")


def over_line(ceiling: Decimal) -> bool:
    return ceiling > RUN_APPROVAL_USD
