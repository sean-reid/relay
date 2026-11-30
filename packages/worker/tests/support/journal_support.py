"""A gateway that journals, a worker over it, and attempts that post through the gateway."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripted import ScriptedSandbox
from starlette.requests import Request
from starlette.responses import Response

from relay_controller.worker import Assignment
from relay_domain.manifest import RunManifest
from relay_domain.money import format_usd, from_nanos
from relay_gateway.admission import attempt_scope
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Serving, serving
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.scratch import Scratch
from relay_worker import SdkWorker
from relay_worker.models import Evidence, encode_evidence
from relay_worker.request_journal import SUFFIX, AttemptJournals

MODEL = "claude-sonnet-5-5"
KEY = "sk-ant-provider-secret-for-tests"
MONTH = "2026-11"
MAX_TOKENS = 1000
WAIT_SECONDS = 120

Act = Callable[[str, Path, Path], int | None]


async def count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


def ask(base_url: str, token: str, text: str = "hello", *, timeout: float = 30) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/messages",
        json={
            "model": MODEL,
            "max_tokens": MAX_TOKENS,
            "messages": [{"role": "user", "content": text}],
        },
        headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
        timeout=timeout,
    )


@dataclass
class Journaled:
    """A serving gateway whose journals sit beside the evidence files of `scratch`."""

    handle: Serving
    journals: AttemptJournals
    scratch: Scratch
    directory: Path
    fake: FakeUpstream

    def worker(
        self, act: Act, manifest: RunManifest, commit: Callable[[Path, str], str]
    ) -> tuple[SdkWorker, ScriptedSandbox]:
        """A worker whose sandbox runs `act(token, tree, out)` with the attempt's credential."""

        def behave(tree: Path, out: Path) -> int | None:
            return act(sandbox.calls[-1]["env"]["RELAY_ATTEMPT_TOKEN"], tree, out)

        sandbox = ScriptedSandbox(behave)
        worker = SdkWorker(
            sandbox,
            self.handle,
            commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=Decimal("50.00"),
            evidence_dir=self.directory,
            clock=lambda: datetime(2026, 11, 25, tzinfo=UTC),
            month=MONTH,
        )
        return worker, sandbox

    def post(self, token: str, text: str = "hello") -> httpx.Response:
        return ask(self.handle.base_url, token, text)

    def attempt_files(self, assignment: Assignment) -> tuple[Path, Path]:
        journal = self.journals.path(assignment.run_id, assignment.task.id, assignment.attempt_id)
        return journal.with_name(journal.name.removesuffix(SUFFIX) + ".json"), journal


@contextmanager
def journaling(
    scratch: Scratch,
    fake: FakeUpstream,
    api_base: str,
    *,
    run_id: str = "run-0001",
    counted: int | None = None,
) -> Iterator[Journaled]:
    """A gateway against `fake` whose journals sit beside `scratch`'s evidence for `run_id`.
    The provider key must be in the environment. `counted` replaces the provider's token count."""

    async def counter(body: Any, betas: tuple[str, ...]) -> int:
        return COUNTED_TOKENS if counted is None else counted

    directory = scratch.run_directory(run_id) / "evidence"
    journals = AttemptJournals(directory)
    with serving(api_base=api_base, count_tokens=counter, journal=journals) as handle:
        yield Journaled(handle, journals, scratch, directory, fake)


@pytest.fixture
def journaled(
    tmp_path: Path, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Journaled]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    fake, api_base = upstream
    fake.requests.clear()
    fake.responder = None
    with journaling(Scratch(tmp_path / "store"), fake, api_base) as handle:
        yield handle


def sent(request: str, reserved: int) -> dict[str, Any]:
    return {"event": "sent", "request": request, "reserved": reserved}


def settled(request: str, nanos: int) -> dict[str, Any]:
    return {"event": "settled", "request": request, "nanos": nanos}


def unknown(request: str) -> dict[str, Any]:
    return {"event": "unknown", "request": request}


def leave_killed(
    scratch: Scratch,
    run_id: str,
    number: int,
    entries: tuple[dict[str, Any], ...] = (),
    *,
    journal: bool = True,
    limit: int = 10**9,
    journal_limit: int | None = None,
    task: str = "api",
) -> Path:
    """What a worker killed mid-attempt leaves: the provisional evidence file the worker writes,
    and the journal its gateway kept, opened and appended to through `AttemptJournals`.
    Returns the evidence file."""
    directory = scratch.run_directory(run_id) / "evidence"
    attempt = f"{task}-{number}"
    evidence = Evidence(
        run_id=run_id,
        task_id=task,
        attempt_id=attempt,
        number=number,
        model=MODEL,
        effort="medium",
        max_output_tokens=MAX_TOKENS,
        max_turns=60,
        outcome="crashed",
        month=MONTH,
        detail=PROVISIONAL_DETAIL,
        drained=False,
        held_nanos=limit,
        held_usd=format_usd(from_nanos(limit)),
        log=f"evidence/{attempt}.log",
    )
    FileEvidence(scratch).write(run_id, task, attempt, encode_evidence(evidence))
    journals = AttemptJournals(directory)
    if journal:
        journals.open(run_id, task, attempt, limit if journal_limit is None else journal_limit)
        for entry in entries:
            journals.append(attempt_scope(run_id, task, attempt), entry)
    journal_path = journals.path(run_id, task, attempt)
    return journal_path.with_name(journal_path.name.removesuffix(SUFFIX) + ".json")


class Holding(FakeUpstream):
    """A provider that holds one chosen call until released: the nth token count or the nth
    message. `script`, when set, answers the messages that are not held."""

    def __init__(self) -> None:
        super().__init__()
        self.count_at: int | None = None
        self.message_at: int | None = None
        self.script: Callable[[dict[str, Any]], Any] | None = None
        self.arrived = threading.Event()
        self.release = threading.Event()
        self._counted = 0
        self._answered = 0
        self.responder = self._respond

    async def _count(self, request: Request) -> Response:
        self._counted += 1
        if self._counted == self.count_at:
            self.arrived.set()
            await asyncio.to_thread(self.release.wait, WAIT_SECONDS)
        return await super()._count(request)

    def _respond(self, body: dict[str, Any]) -> Any:
        self._answered += 1
        if self._answered == self.message_at:
            self.arrived.set()
            self.release.wait(WAIT_SECONDS)
        return self.script(body) if self.script else None
