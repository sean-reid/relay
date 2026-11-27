"""Publish the runs whose owner asked for it from the dashboard."""

import re
from dataclasses import dataclass
from datetime import datetime

from relay_cli.github_app import AppSession, configuration
from relay_cli.publish import Published, PublishError
from relay_cli.publish import publish as publish_run
from relay_domain.events import Actor, StaleVersionError
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.records import every_run

NOTE = "the owner requested it from the dashboard"
MOVED = "The run changed while it was being published."
MAX_PROBLEM = 300
_COMMIT = re.compile(r"\b([0-9a-f]{8})[0-9a-f]{32}\b")
_USERINFO = re.compile(r"(?<=://)[^/\s@]+@")
_TOKEN = re.compile(r"\b(?:gh[pousr]_|github_pat_)\w+")


@dataclass(frozen=True)
class Outcome:
    line: str
    failed: bool


def publish_as_app(
    backend: Backend,
    record: RunRecord,
    actor: Actor,
    now: datetime,
    remote: str | None = None,
    note: str = "",
) -> Published:
    """Publish `record` through the GitHub App, which pushes with its own short-lived token."""
    session = AppSession(record.repository, configuration())
    try:
        return publish_run(
            backend.records,
            backend.inputs,
            backend.scratch,
            record.run_id,
            session,
            actor,
            now,
            remote,
            session.token,
            evidence=backend.evidence,
            note=note,
        )
    finally:
        session.close()


def sentence(error: Exception) -> str:
    """One line a person can read: no credentials in a URL, no token, short commit ids."""
    text = " ".join(str(error).split())
    text = _COMMIT.sub(r"\1", _TOKEN.sub("[redacted]", _USERINFO.sub("", text)))
    if len(text) > MAX_PROBLEM:
        text = text[:MAX_PROBLEM].rsplit(" ", 1)[0].rstrip(".,;:")
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def publish_requested(
    backend: Backend, actor: Actor, now: datetime, remote: str | None = None
) -> list[Outcome]:
    """Publish each publishing run that holds a pending request, oldest submission first.

    A run that cannot be published has the reason recorded on its request, and the rest go on.
    """
    records = backend.records
    publishing = [run for run in every_run(records) if run.state is RunState.PUBLISHING]
    outcomes = []
    for run in reversed(publishing):
        request = records.publish_request(run.run_id)
        if request is None or not request.pending:
            continue
        try:
            done = publish_as_app(backend, run, actor, now, remote, NOTE)
        except (PublishError, StaleVersionError) as error:
            problem = MOVED if isinstance(error, StaleVersionError) else sentence(error)
            records.fail_publish(request, problem, now)
            outcomes.append(Outcome(f"{run.run_id}  failed: {problem}", True))
        else:
            outcomes.append(Outcome(f"{run.run_id}  {done.branch}  {done.url}", False))
    return outcomes
