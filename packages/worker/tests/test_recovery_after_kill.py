"""A worker process killed with SIGKILL at each point of a request, then recovered, then carried on.

The attempt runs in its own process through the real gateway; the provider is held in this one.
Nothing here needs Docker, and nothing reaches a real provider.
"""

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from journal_support import KEY, MONTH, journaling
from scripted import writes
from starlette.requests import Request
from starlette.responses import Response

from relay_controller.worker import Assignment
from relay_domain.manifest import RunManifest
from relay_gateway.admission import task_scope
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import run_app
from relay_store.evidence import FileEvidence
from relay_store.scratch import Scratch
from relay_worker.recovery import Recovered, recover_attempts
from relay_worker.run import _one_invocation
from relay_worker.spend import prior_spend

SCRIPT = Path(__file__).parent / "support/killable_attempt.py"
RUN = "run-0001"
KILLED = 1000
# One request of the fake provider priced from the sonnet rates: 16 input tokens at 2.00 USD per
# million, 4508 cache-write tokens at 2.50, 42 output tokens at 10.00.
ANSWERED = 11_722_000
# The most a request may cost: 4524 counted prompt tokens at 2.50 per million plus 1000 output
# tokens at 10.00.
RESERVED = 21_310_000
WAIT_SECONDS = 120


class Holding(FakeUpstream):
    """A provider that holds one chosen call until released: the nth token count or the nth
    message."""

    def __init__(self) -> None:
        super().__init__()
        self.count_at: int | None = None
        self.message_at: int | None = None
        self.arrived = threading.Event()
        self.release = threading.Event()
        self._counted = 0
        self._answered = 0
        self.responder = self._hold

    async def _count(self, request: Request) -> Response:
        self._counted += 1
        if self._counted == self.count_at:
            self.arrived.set()
            await asyncio.to_thread(self.release.wait, WAIT_SECONDS)
        return await super()._count(request)

    def _hold(self, body: dict[str, Any]) -> None:
        self._answered += 1
        if self._answered == self.message_at:
            self.arrived.set()
            self.release.wait(WAIT_SECONDS)


@dataclass
class Child:
    process: subprocess.Popen[str]
    lines: list[str]
    seen: threading.Event

    def wait_for(self, line: str) -> None:
        assert self.seen.wait(WAIT_SECONDS), f"the attempt never printed {line!r}"
        assert line in self.lines

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(30)
        assert self.process.returncode == -9


@pytest.fixture
def provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Holding, str, Scratch]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    fake = Holding()
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}", Scratch(tmp_path / "store")
    fake.release.set()


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    started: list[subprocess.Popen[str]] = []
    yield started
    for process in started:
        process.kill()
        process.wait(30)


def launch(
    started: list[subprocess.Popen[str]], scratch: Scratch, api_base: str, scenario: str
) -> Child:
    process = subprocess.Popen(
        [sys.executable, str(SCRIPT), str(scratch.root), api_base, RUN, str(KILLED), scenario],
        stdout=subprocess.PIPE,
        text=True,
    )
    started.append(process)
    lines: list[str] = []
    seen = threading.Event()

    def read() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.append(line.strip())
            seen.set()

    threading.Thread(target=read, daemon=True).start()
    return Child(process, lines, seen)


def evidence_file(scratch: Scratch) -> Path:
    (found,) = (
        Path(where) for _, where, _ in FileEvidence(scratch).read_files() if where.endswith(".json")
    )
    return found


def read(path: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(path.read_text())
    return found


def killed_at(
    scenario: str,
    provider: tuple[Holding, str, Scratch],
    started: list[subprocess.Popen[str]],
    *,
    count_at: int | None = None,
    message_at: int | None = None,
) -> Path:
    fake, api_base, scratch = provider
    fake.count_at, fake.message_at = count_at, message_at
    child = launch(started, scratch, api_base, scenario)
    if scenario == "settled":
        child.wait_for("settled")
    else:
        assert fake.arrived.wait(WAIT_SECONDS), "the provider was never reached"
    child.kill()
    fake.release.set()
    return evidence_file(scratch)


def recovered(scratch: Scratch) -> Recovered:
    with _one_invocation(scratch) as held:
        return recover_attempts(scratch, lambda message: None, held)


CASES = [
    # scenario, hold, messages the provider saw, answered, still held, requests, drained
    pytest.param("first", {"count_at": 1}, 0, 0, 0, 0, True, id="the first token count blocks"),
    pytest.param(
        "first", {"message_at": 1}, 1, 0, 1, 1, False, id="the first request is in flight"
    ),
    pytest.param("second", {"message_at": 2}, 2, 1, 1, 2, False, id="a second follows one settled"),
    pytest.param("settled", {}, 2, 2, 0, 2, True, id="all settled and the tool sleeps"),
]


@pytest.mark.parametrize(
    ("scenario", "hold", "reached", "answered", "held", "requests", "drained"), CASES
)
def test_a_killed_attempt_is_recovered_and_the_task_goes_on(
    scenario: str,
    hold: dict[str, int],
    reached: int,
    answered: int,
    held: int,
    requests: int,
    drained: bool,
    provider: tuple[Holding, str, Scratch],
    children: list[subprocess.Popen[str]],
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    tree: Path,
) -> None:
    fake, api_base, scratch = provider
    path = killed_at(scenario, provider, children, **hold)
    before = read(path)
    assert (before["outcome"], before["held_nanos"]) == ("crashed", 10**9)
    assert len(fake.sent()) == reached

    assert recovered(scratch).finalised == (str(path),)
    after = read(path)
    assert (after["ledger_nanos"], after["held_nanos"]) == (answered * ANSWERED, held * RESERVED)
    assert (after["requests"], after["drained"], after["outcome"]) == (requests, drained, "crashed")
    assert after["detail"].startswith("the attempt was killed")

    files = FileEvidence(scratch)
    task = manifest.tasks[0].id
    spend = prior_spend(files, RUN, [task], MONTH, lambda message: None)
    total = answered * ANSWERED + held * RESERVED
    assert (spend.month_nanos, spend.run_nanos, spend.task_nanos[task]) == (total, total, total)

    fake.message_at = fake.count_at = None
    fake.release.clear()
    with journaling(scratch, fake, api_base) as stack:
        spend.seed(stack.handle)
        assert stack.handle.ledger.allowance(task_scope(RUN, task)).settled == total

        def carry_on(token: str, tree: Path, out: Path) -> int | None:
            stack.post(token).raise_for_status()
            return writes()(tree, out)

        worker, _ = stack.worker(carry_on, manifest, commit)
        assignment = Assignment(
            run_id=RUN,
            task=manifest.tasks[0],
            attempt_id=f"{task}-{KILLED + 1}",
            number=KILLED + 1,
            base_commit="b" * 40,
            tree=tree,
            brief="Carry on.",
            feedback=(),
        )
        result = worker.work(assignment)
    assert result.candidate_commit is not None
    now = read(stack.attempt_files(assignment)[0])
    assert (now["outcome"], now["requests"], now["refused"]) == ("candidate", 1, 0)
    assert now["ledger_nanos"] == ANSWERED
    assert len(fake.sent()) == reached + 1


def test_without_recovery_the_killed_attempt_would_block_its_task(
    provider: tuple[Holding, str, Scratch],
    children: list[subprocess.Popen[str]],
    manifest: RunManifest,
) -> None:
    _, _, scratch = provider
    path = killed_at("settled", provider, children)
    task = manifest.tasks[0].id
    spend = prior_spend(FileEvidence(scratch), RUN, [task], MONTH, lambda message: None)
    assert spend.task_nanos[task] == 10**9
    assert read(path)["held_nanos"] == 10**9
