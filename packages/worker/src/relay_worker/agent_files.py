"""Reading what the sandboxed agent wrote, which is never trusted."""

import math
import os
import stat
import unicodedata
from pathlib import Path

from pydantic import ValidationError

from relay_controller.scripted import WorkerCrashError
from relay_domain.breaker import MAX_COMMAND, MAX_DETAIL, MAX_EXPECTED, BreakerReport
from relay_domain.loading import load_json
from relay_domain.options import lifted
from relay_domain.review import ReviewVerdict
from relay_domain.splitting import SplitPlan
from relay_worker.models import Report, SessionFile

MAX_RESULT_BYTES = 1 << 20
MAX_SESSION_BYTES = 1 << 20
MAX_TEXT = 300
MAX_ERRORS = 5
MAX_SESSION_TEXT = 8000
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _unreadable(path: Path, reason: str) -> WorkerCrashError:
    return WorkerCrashError(f"the agent's {path.name} {reason}")


def read_untrusted(path: Path, limit: int) -> bytes:
    """Read a regular file the sandboxed process wrote, never following a link, up to `limit`."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise _unreadable(path, "is missing") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise _unreadable(path, "is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise _unreadable(path, f"is larger than {limit} bytes")
    return data


def clean_text(value: object, cap: int = MAX_TEXT) -> str | None:
    """A short string without control or format characters, or None for anything else."""
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cf"))[:cap]


def _long_text(value: object) -> str:
    """The last `MAX_SESSION_TEXT` characters of a string, with line breaks and tabs kept and
    other control and format characters dropped."""
    if not isinstance(value, str):
        return ""
    kept = "".join(c for c in value if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))
    return kept[-MAX_SESSION_TEXT:]


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _cost(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _session(out: Path) -> SessionFile | None:
    """Named numbers and short strings from session.json; nothing else is kept."""
    try:
        data = load_json(read_untrusted(out / "session.json", MAX_SESSION_BYTES).decode("utf-8"))
    except (WorkerCrashError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    counts = {key: _count(usage.get(key)) for key in USAGE_KEYS} if isinstance(usage, dict) else {}
    errors = data.get("errors")
    return SessionFile(
        subtype=clean_text(data.get("subtype"), 80),
        stop_reason=clean_text(data.get("stop_reason"), 80),
        is_error=_flag(data.get("is_error")),
        api_error_status=_count(data.get("api_error_status")),
        responses=_count(data.get("responses")),
        output_limit_responses=_count(data.get("output_limit_responses")),
        reply_error=clean_text(data.get("reply_error"), 80),
        last_stop=clean_text(data.get("last_stop"), 80),
        text=_long_text(data.get("text")),
        turns=_count(data.get("turns")),
        total_cost_usd=_cost(data.get("total_cost_usd")),
        usage={key: count for key, count in counts.items() if count is not None},
        errors=tuple(
            text
            for item in (errors[:MAX_ERRORS] if isinstance(errors, list) else ())
            if (text := clean_text(item)) is not None
        ),
    )


def _report(out: Path) -> Report:
    data = read_untrusted(out / "result.json", MAX_RESULT_BYTES)
    try:
        report = Report.model_validate(load_json(data.decode("utf-8")))
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's result.json is invalid: {detail}") from error
    return report.model_copy(update={"questions": tuple(lifted(q) for q in report.questions)})


def _plan(out: Path) -> SplitPlan:
    data = read_untrusted(out / "result.json", MAX_RESULT_BYTES)
    try:
        return SplitPlan.model_validate(load_json(data.decode("utf-8")))
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's plan is invalid: {detail}") from error


def _review(out: Path) -> ReviewVerdict:
    data = read_untrusted(out / "result.json", MAX_RESULT_BYTES)
    try:
        return ReviewVerdict.model_validate(load_json(data.decode("utf-8")))
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's verdict is invalid: {detail}") from error


def _breaker(out: Path) -> BreakerReport:
    """The probes the agent reported, with control characters taken out and each text cut to the
    length the record allows, so a long line never costs the probes before it."""
    data = read_untrusted(out / "result.json", MAX_RESULT_BYTES)
    try:
        found = load_json(data.decode("utf-8"))
        if isinstance(found, dict) and isinstance(found.get("probes"), list):
            found["probes"] = [_probe(item) for item in found["probes"]]
        return BreakerReport.model_validate(found)
    except (ValueError, RecursionError) as error:
        detail = str(error).splitlines()[0] if isinstance(error, ValidationError) else str(error)
        raise WorkerCrashError(f"the agent's probes are invalid: {detail}") from error


def _probe(item: object) -> object:
    if not isinstance(item, dict):
        return item
    command = clean_text(item.get("command"), MAX_COMMAND)
    detail = clean_text(item.get("detail"), MAX_DETAIL)
    expected = clean_text(item.get("expected_line"), MAX_EXPECTED)
    return {
        **item,
        **({} if command is None else {"command": command}),
        **({} if detail is None else {"detail": detail}),
        **({} if expected is None else {"expected_line": expected}),
    }
