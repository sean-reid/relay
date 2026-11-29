import pytest

from relay_publish.requested import _problem, _wait_in_words
from relay_publish.transport import ApiError


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (0, "1 second"),
        (1, "1 second"),
        (45, "45 seconds"),
        (60, "1 minute"),
        (90, "about 2 minutes"),
        (3600, "1 hour"),
        (5400, "about 2 hours"),
        (86400, "about 24 hours"),
        (86401, "about a day"),
        (10**9, "about a day"),
    ],
)
def test_a_wait_is_said_in_plain_words(seconds: float, words: str) -> None:
    assert _wait_in_words(seconds) == words


def test_the_sentence_is_capped_but_the_error_keeps_the_exact_wait() -> None:
    error = ApiError("GitHub refused POST /x with 429: slow", 429, True, 200_000.0)
    assert _problem(error, ()) == (
        "GitHub is limiting how often relay can publish; try again in about a day."
    )
    assert error.retry_after == 200_000.0
