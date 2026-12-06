"""A reason that quotes a failure, and the same reason without the quote."""

QUOTE_INTRO = " The failure: "


def without_quote(reason: str) -> str:
    """The reason up to its quote. The quote is for the report, not for a message to a phone."""
    return reason.split(QUOTE_INTRO, 1)[0]
