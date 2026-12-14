"""Text from a handoff or a run, made safe to print."""

import unicodedata


def shown(text: str) -> str:
    """Text with the control characters a terminal would act on taken out."""
    return "".join(
        char for char in text if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf")
    )
