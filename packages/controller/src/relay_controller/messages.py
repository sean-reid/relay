"""What the owner's phone is told, built from ids, counts, and names alone.

Every title and body is a fixed sentence per kind. `compose` takes no free text: its strings are
`Ident` and `Key`, which refuse anything but ids at construction, and the rest are an enum, an
int, and dates. The question text, a blocker, a rationale, an attempt's detail, a publish
problem, an exception's text, and a path are not parameters, so none can reach a message.

The one piece of worker-written text sent to the phone is a question's option labels, at most 80
characters each. They travel beside the message and are never part of its title or body.
"""

import ipaddress
import re
import string
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Self
from urllib.parse import urlsplit

from relay_domain.commandline import in_checkout, relay_command
from relay_domain.outbox import ABOUT_RUN_SUFFIX, KEY_PATTERN
from relay_domain.states import RunState

MAX_TITLE = 90
MAX_BODY = 240
SHORT_RUN = 8
SHORT_ID = 40
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")
_KEY = re.compile(KEY_PATTERN)


class Kind(StrEnum):
    QUESTION = "question"
    QUESTION_DEFAULTED = "question_defaulted"
    READY_TO_PUBLISH = "ready_to_publish"
    RUN_FINISHED = "run_finished"
    RUN_FAILED = "run_failed"
    PUBLISH_STUCK = "publish_stuck"
    PUBLISH_LATE = "publish_late"
    TASK_INFRASTRUCTURE = "task_infrastructure"
    MONTH_LIMIT = "month_limit"
    DISK_SHORT = "disk_short"
    LOOP_TROUBLE = "loop_trouble"
    LOOP_STOPPED = "loop_stopped"


class Ident(str):
    """A project, run, task, attempt, or question id. A sentence or a secret does not pass."""

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        if _IDENT.fullmatch(value) is None:
            raise ValueError("an id is letters, digits, and hyphens")
        return super().__new__(cls, value)


class Key(str):
    """The name a message is sent under once: a prefix and ids. Built by the functions below."""

    __slots__ = ()

    def __new__(cls, value: str) -> Self:
        if _KEY.fullmatch(value) is None or len(value) > 300:
            raise ValueError("a key is a prefix and ids")
        return super().__new__(cls, value)


def question_key(run_id: Ident, attempt_id: Ident) -> Key:
    return Key(f"question/{run_id}/{attempt_id}")


def defaulted_key(run_id: Ident, question_id: Ident) -> Key:
    return Key(f"defaulted/{run_id}/{question_id}")


def publishing_key(run_id: Ident, version: int) -> Key:
    return Key(f"publishing/{run_id}/{_count(version)}")


def run_key(run_id: Ident, state: RunState) -> Key:
    return Key(f"run/{run_id}/{state.value.replace('_', '-')}")


def publish_key(run_id: Ident, requested_at: datetime) -> Key:
    return Key(f"publish/{run_id}/{_seconds(requested_at)}")


def late_key(run_id: Ident, attempted_at: datetime) -> Key:
    return Key(f"late/{run_id}/{_seconds(attempted_at)}")


def task_key(run_id: Ident, task_id: Ident, threshold: int) -> Key:
    return Key(f"task/{run_id}/{task_id}/{_count(threshold)}")


def month_key(month: date) -> Key:
    return Key(f"month/{month:%Y-%m}")


def disk_key(began: datetime) -> Key:
    return Key(f"disk/{_seconds(began)}")


def step_key(run_id: Ident, count: int) -> Key:
    return Key(f"step/{run_id}/{_count(count)}")


def damaged_key(run_id: Ident) -> Key:
    return Key(f"damaged/{run_id}")


def parked_key(prefix: str, run_id: Ident, version: int | None) -> Key:
    return Key(f"{prefix}/{run_id}/{'unread' if version is None else _count(version)}")


def loop_key(heartbeat: datetime) -> Key:
    return Key(f"loop/{_seconds(heartbeat)}")


def question_link(run_id: Ident, question_id: Ident) -> str:
    return f"/questions#question-{run_id}-{question_id}"


def run_link(run_id: Ident) -> str:
    return f"/runs/{run_id}"


BUDGET_LINK = "/budget"
LOOP_LINK = "/"


def join_link(base: str, link: str) -> str:
    """`link`, a path from this module, on the dashboard at `base`. Only https, or http on this machine."""
    if any(ord(char) < 33 or ord(char) == 127 for char in base):
        raise ValueError(_BASE)
    try:
        parts = urlsplit(base)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError(_BASE) from None
    secure = parts.scheme == "https" or (parts.scheme == "http" and _local(host))
    plain = not (parts.username or parts.password or parts.query or parts.fragment)
    if host is None or not secure or not plain or port == 0:
        raise ValueError(_BASE)
    if not link.startswith("/"):
        raise ValueError("a link is a path")
    return f"{base.rstrip('/')}{link}"


def _local(host: str | None) -> bool:
    if host is None:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


_BASE = "the dashboard address is https, or http on this machine"


@dataclass(frozen=True)
class Form:
    """One sentence pair and the key prefix it is sent under. `{...}` names the values it takes."""

    kind: Kind
    prefix: str
    title: str
    body: str
    urgent: bool


STATE_PHRASES = {
    RunState.DRAFT: "still a draft",
    RunState.PREFLIGHT: "being checked before it starts",
    RunState.READY: "ready to start",
    RunState.NEEDS_INPUT: "waiting for your answer",
    RunState.QUEUED: "waiting for a worker",
    RunState.RUNNING: "working",
    RunState.VERIFYING: "running its checks",
    RunState.PUBLISHING: "ready to publish",
    RunState.PAUSED: "paused",
    RunState.MERGED: "finished, pull request merged",
    RunState.COMPLETED_WITH_PR: "finished, pull request opened",
    RunState.INCOMPLETE: "stopped with work left undone",
    RunState.FAILED: "failed",
    RunState.CANCELLED: "cancelled",
}


PARKED = (
    (
        "parked",
        "Relay is stuck on a run",
        "Run {run} is damaged. Cancel it, or leave it and relay tries again within a day.",
    ),
    (
        "kept",
        "Relay is stuck on a run",
        "Run {run} is damaged and stays on hold until what is saved for it is repaired.",
    ),
    (
        "control",
        "Relay can't read your request for a run",
        "Run {run} is on hold until the request can be read. Relay tries again within a day.",
    ),
    (
        "newerkept",
        "Relay is too old for a run",
        "Run {run} may need a newer relay than this machine has. Update relay to go on.",
    ),
    (
        "unread",
        "Relay can't read a run",
        "Run {run} can't be read. Update relay if a newer version wrote it, or repair what is saved. "
        "Relay tries again within a day.",
    ),
    (
        "newer",
        "Relay is too old for a run",
        "Run {run} may need a newer relay than this machine has. Update relay, or cancel the run.",
    ),
)
FORMS = (
    Form(
        Kind.QUESTION,
        "question",
        "{project}: a question is waiting",
        "{waiting} on run {run} in {project}.",
        True,
    ),
    Form(
        Kind.QUESTION,
        "question",
        "{project}: a question is waiting",
        "{waiting} on run {run} in {project}. With no answer, choice {choice} is taken {when}.",
        True,
    ),
    Form(
        Kind.QUESTION_DEFAULTED,
        "defaulted",
        "{project}: a question took its default",
        "No answer came on run {run} in {project}, so choice {choice} was taken and the run goes on.",
        False,
    ),
    Form(
        Kind.READY_TO_PUBLISH,
        "publishing",
        "{project}: run ready to publish",
        "Run {run} in {project} passed its checks and is ready to publish.",
        False,
    ),
    Form(
        Kind.RUN_FINISHED,
        "run",
        "{project}: run finished",
        "Run {run} in {project}: {state}.",
        False,
    ),
    Form(
        Kind.RUN_FAILED,
        "run",
        "{project}: run failed",
        "Run {run} in {project}: {state}.",
        True,
    ),
    Form(
        Kind.PUBLISH_STUCK,
        "publish",
        "{project}: publishing is stuck",
        "Publishing run {run} in {project} did not go through. Open the run to try again.",
        True,
    ),
    Form(
        Kind.PUBLISH_LATE,
        "late",
        "{project}: check for a pull request",
        "Run {run} in {project} ended, and GitHub may hold a pull request for it. Open the run to see it.",
        False,
    ),
    Form(
        Kind.TASK_INFRASTRUCTURE,
        "task",
        "{project}: a task keeps failing",
        "Task {task} of run {run} in {project} failed {count} times for reasons outside the task.",
        False,
    ),
    Form(
        Kind.MONTH_LIMIT,
        "month",
        "The monthly budget is used up",
        "{month} is spent. Runs wait for next month unless you raise it. AWS, from your relay "
        f"checkout: {in_checkout('cloud limit')} --month-usd USD. "
        f"Local: restart {relay_command('loop')} with --month-limit-usd USD.",
        True,
    ),
    Form(
        Kind.DISK_SHORT,
        "disk",
        "The worker's disk is nearly full",
        "Relay stopped work because the disk ran short, and holds it while under a fifth is free. "
        "Free space on the worker. On AWS, "
        f"grow its disk from your relay checkout: {in_checkout('cloud update')} "
        "--worker-volume-gb N.",
        True,
    ),
    Form(
        Kind.LOOP_TROUBLE,
        "step",
        "Relay is stuck on a run in {project}",
        "Run {run} failed {count} steps in a row and waiting won't fix it. The worker's log says why.",
        False,
    ),
    Form(
        Kind.LOOP_TROUBLE,
        "damaged",
        "Relay can't read part of a run in {project}",
        "Run {run} can't be read, so relay skips it. Update relay if a newer version wrote it, "
        "or repair what is saved for it.",
        False,
    ),
    *(
        Form(Kind.LOOP_TROUBLE, prefix, title + where, body, False)
        for prefix, title, body in PARKED
        for where in (" in {project}", "")
    ),
    Form(
        Kind.LOOP_STOPPED,
        "loop",
        "Relay has stopped",
        "Nothing runs until you start relay again.",
        True,
    ),
)
URGENT = {form.kind: form.urgent for form in FORMS}


@dataclass(frozen=True)
class Answerable:
    """The question a message's link may answer, the version it had when the message was made, and
    the choices a single-question notice links one by one. Only the question's own choices go here.
    The phone's message shows each as the text of its link."""

    run_id: Ident
    question_id: Ident
    version: int
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Message:
    kind: Kind
    key: Key
    title: str
    body: str
    link: str | None
    at: datetime
    urgent: bool
    answerable: Answerable | None = None


def compose(
    kind: Kind,
    key: Key,
    *,
    project: Ident | None = None,
    run_id: Ident | None = None,
    task_id: Ident | None = None,
    question_id: Ident | None = None,
    count: int | None = None,
    state: RunState | None = None,
    month: date | None = None,
    at: datetime,
    urgent: bool | None = None,
    answer_version: int | None = None,
    choice: int | None = None,
    default_at: datetime | None = None,
) -> Message:
    """The message of `kind` sent under `key`, from exactly the values its sentence takes.

    The values given must be the ones the kind's form names, no more and no fewer. A question
    also takes the id of the question its link opens, and `urgent` overrides the kind's default.
    A question that takes a default if unanswered gives the number of that choice, counted from 1,
    and the time it is taken; a message that a default was taken gives the number alone.
    With `answer_version`, the version of that question, a channel that holds a signing key makes
    the link one that answers it.
    """
    values = {
        "project": project,
        "run": run_id,
        "task": task_id,
        "count": count,
        "state": state,
        "month": month,
        "choice": choice,
        "when": default_at,
    }
    if not isinstance(key, Key):
        raise TypeError("key is not a Key")
    for name, value in values.items():
        _check(name, value)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("a message is stamped with an aware time")
    given = {name for name, value in values.items() if value is not None}
    form = _form(kind, key, given)
    if (question_id is not None) != (kind in (Kind.QUESTION, Kind.QUESTION_DEFAULTED)):
        raise ValueError("only a question message takes a question id")
    if kind is Kind.QUESTION and not count:
        raise ValueError("a question message counts at least one question")
    if answer_version is not None and (question_id is None or run_id is None or answer_version < 0):
        raise ValueError("an answer version belongs to a question message")
    if not _names(key, run_id, task_id, question_id, count, state, month):
        raise ValueError("the key names other values than the message carries")
    shown = {
        "project": _short(project, SHORT_ID),
        "run": _short(run_id, SHORT_RUN),
        "task": _short(task_id, SHORT_ID),
        "count": "" if count is None else str(_count(count)),
        "state": "" if state is None else STATE_PHRASES[state],
        "month": "" if month is None else f"{month:%Y-%m}",
        "waiting": "" if count is None else _waiting(count),
        "choice": "" if choice is None else str(_count(choice)),
        "when": "" if default_at is None else _when(default_at),
    }
    title, body = form.title.format_map(shown), form.body.format_map(shown)
    if len(title) > MAX_TITLE or len(body) > MAX_BODY:
        raise ValueError("a message is at most 90 characters of title and 240 of body")
    return Message(
        kind=kind,
        key=key,
        title=title,
        body=body,
        link=_link(kind, run_id, question_id),
        at=at.astimezone(UTC),
        urgent=URGENT[kind] if urgent is None else urgent,
        answerable=(
            None
            if answer_version is None or run_id is None or question_id is None
            else Answerable(run_id, question_id, answer_version)
        ),
    )


def _form(kind: Kind, key: Key, given: set[str]) -> Form:
    prefix = key.partition("/")[0]
    for form in FORMS:
        if (form.kind, form.prefix) == (kind, prefix) and _fields(form) == given:
            return form
    raise ValueError(f"{kind.value} does not take a {prefix} key with these values")


def _names(
    key: Key,
    run_id: Ident | None,
    task_id: Ident | None,
    question_id: Ident | None,
    count: int | None,
    state: RunState | None,
    month: date | None,
) -> bool:
    """True when each id the key names is the one the message carries."""
    prefix, *parts = key.split("/")
    match prefix, parts:
        case "question", [run, attempt]:
            return (
                run == run_id
                and question_id is not None
                and (
                    question_id.startswith(f"{attempt}-")
                    or attempt == f"{question_id}{ABOUT_RUN_SUFFIX}"
                )
            )
        case "defaulted", [run, question]:
            return run == run_id and question == question_id
        case "publishing" | "publish" | "late", [run, _]:
            return run == run_id
        case "run", [run, word]:
            return run == run_id and state is not None and word == state.value.replace("_", "-")
        case "task", [run, task, number]:
            return run == run_id and task == task_id and number == str(count)
        case "month", [word]:
            return month is not None and word == f"{month:%Y-%m}"
        case "step", [run, number]:
            return run == run_id and number == str(count)
        case "damaged", [run]:
            return run == run_id
        case "parked" | "newer" | "unread" | "kept" | "newerkept" | "control", [run, _]:
            return run == run_id
        case "loop" | "disk", [_]:
            return True
    return False


def _fields(form: Form) -> set[str]:
    names = {
        name
        for text in (form.title, form.body)
        for _, name, _, _ in string.Formatter().parse(text)
        if name
    }
    return names - {"waiting"} | {"count"} if "waiting" in names else names


def _check(name: str, value: object) -> None:
    allowed = {
        "project": Ident,
        "run": Ident,
        "task": Ident,
        "count": int,
        "state": RunState,
        "month": date,
        "choice": int,
        "when": datetime,
    }[name]
    if value is not None and (
        not isinstance(value, allowed)
        or isinstance(value, bool)
        or (isinstance(value, datetime) and name == "month")
        or (name == "when" and isinstance(value, datetime) and value.tzinfo is None)
    ):
        raise TypeError(f"{name} is not a {allowed.__name__}")


def _link(kind: Kind, run_id: Ident | None, question_id: Ident | None) -> str | None:
    match kind:
        case Kind.QUESTION if run_id is not None and question_id is not None:
            return question_link(run_id, question_id)
        case Kind.MONTH_LIMIT:
            return BUDGET_LINK
        case Kind.LOOP_STOPPED | Kind.DISK_SHORT:
            return LOOP_LINK
        case _ if run_id is not None:
            return run_link(run_id)
    return None


def _short(ident: Ident | None, width: int) -> str:
    return "" if ident is None else ident[:width]


def _count(number: int) -> int:
    if isinstance(number, bool) or not 0 <= number <= 999_999:
        raise ValueError("a count is 0 to 999999")
    return number


def _waiting(count: int) -> str:
    return "1 question waits" if count == 1 else f"{_count(count)} questions wait"


def _when(moment: datetime) -> str:
    utc = moment.astimezone(UTC)
    return f"at {utc:%H:%M} UTC on {utc:%b} {utc.day}"


def _seconds(moment: datetime) -> int:
    if moment.tzinfo is None:
        raise ValueError("a time is aware")
    return int(moment.timestamp())
