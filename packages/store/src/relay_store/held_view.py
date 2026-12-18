"""What the owner may see of the held-out checks an attempt failed, kept beside its bundle.

The text is for the owner alone: no record, question, or answer carries it, so nothing the
next attempt is told can."""

import json
from collections.abc import Mapping, Sequence

from relay_store.bundles import Bundles
from relay_store.errors import StoreError, UnknownQuestionError
from relay_store.records import Records

LINES_PER_CHECK = 10
MAX_CHARS = 1500
LINE_CHARS = 200


def summarised(found: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """The lines to show for each check: at most ten each and `MAX_CHARS` in all, the rest
    counted in an "and N more" line."""
    shown: dict[str, list[str]] = {}
    spent = 0
    for check_id, lines in found.items():
        kept: list[str] = []
        for line in lines[:LINES_PER_CHECK]:
            text = line[:LINE_CHARS]
            if spent + len(text) > MAX_CHARS:
                break
            kept.append(text)
            spent += len(text)
        if len(lines) > len(kept):
            kept.append(f"and {len(lines) - len(kept)} more")
        shown[check_id] = kept
    return shown


def encoded(shown: Mapping[str, Sequence[str]]) -> bytes:
    return json.dumps(shown, sort_keys=True).encode()


def decoded(data: bytes | None) -> dict[str, list[str]]:
    """The stored lines by check, or nothing when the bytes are not in the stored shape."""
    try:
        found = json.loads(data or b"{}")
    except ValueError:
        return {}
    if not isinstance(found, dict):
        return {}
    return {
        str(check): lines
        for check, lines in found.items()
        if isinstance(lines, list) and all(isinstance(line, str) for line in lines)
    }


def of_question(
    records: Records, bundles: Bundles | None, run_id: str, question_id: str
) -> dict[str, list[str]]:
    """The held-out lines stored for the attempt a question is about, by check. Nothing when the
    question has no attempt or none were kept. Raises UnknownQuestionError for no such question."""
    found = records.question(run_id, question_id)
    if found is None:
        raise UnknownQuestionError(f"run {run_id} has no question {question_id}")
    if found.attempt_id is None or bundles is None:
        return {}
    try:
        return decoded(bundles.fetch_held(run_id, found.attempt_id))
    except (StoreError, OSError):
        return {}
