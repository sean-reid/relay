"""A relay-worker loop in process: the real gateway against the fake provider, the file store,
and a sandbox stand-in that makes the files each task's check looks for."""

import contextlib
import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripted import REPORT, ScriptedSandbox
from slice_support import init_repo, submit_local_slice

from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_controller.orphans import Swept
from relay_domain.states import RunState
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Serving
from relay_gateway.serve import serving as real_serving
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from relay_worker import loop_main

KEY = "sk-ant-provider-secret-for-tests"
NO_DOCKER = "unix:///relay-test-no-such-docker.sock"
FILES = {
    "api": ("src/api.txt", "reach\n"),
    "cli": ("cli/main.txt", "main\n"),
    "guide": ("docs/guide.md", "reach\n"),
}
MONTH = Decimal("50.00")


class Clock:
    """Time that moves when the loop sleeps or a test jumps it."""

    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime.now(UTC)
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += timedelta(seconds=seconds)

    def jump(self, by: timedelta) -> None:
        self.now += by


def ask(
    base_url: str, token: str, max_tokens: int = 1000, model: str = "claude-sonnet-5-5"
) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/messages",
        json={
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers={"anthropic-version": "2023-06-01", "Authorization": f"Bearer {token}"},
        timeout=60,
    )


@dataclass
class Machine:
    store: LocalStore
    api_base: str
    fake: FakeUpstream
    clock: Clock
    said: list[str] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    gateways: list[Serving] = field(default_factory=list)
    before_post: Callable[[dict[str, Any]], None] = lambda call: None
    after_post: Callable[[dict[str, Any]], None] = lambda call: None
    servers: list[threading.Thread] = field(default_factory=list)
    ask_ceiling: bool = False
    report: dict[str, Any] = field(default_factory=lambda: dict(REPORT))
    sandbox: ScriptedSandbox = field(init=False)

    def __post_init__(self) -> None:
        self.sandbox = ScriptedSandbox(self._behave)

    def _behave(self, tree: Path, out: Path) -> int | None:
        call = self.sandbox.current
        assigned = json.loads(call["files"]["assignment.json"])
        task = assigned["task_id"]
        name, text = FILES[task]
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
        self.before_post(call)
        base = f"http://127.0.0.1:{call['gateway_port']}"
        ceiling = assigned["max_output_tokens"] if self.ask_ceiling else 1000
        token = call["token"]
        ask(base, token, ceiling, assigned["model"]).raise_for_status()
        self.after_post(call)
        (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(self.report))
        return 0

    def run(self, **options: Any) -> int:
        settings: dict[str, Any] = {
            "month_limit_usd": MONTH,
            "api_base": self.api_base,
            "once": True,
            "clock": self.clock,
            "sleep": self.clock.sleep,
            "sandboxes": Sandboxes(self.sandbox),
            "runner": LOCAL,
            "warn": self.said.append,
            "max_concurrent": 1,
            **options,
        }
        return loop_main.work_loop(file_backend(self.store.root), **settings)

    def worked(self) -> list[str]:
        """The runs the sandbox was started for, in order."""
        return [
            call["log"].parts[call["log"].parts.index("runs") + 1] for call in self.sandbox.calls
        ]

    def stop_gateway(self, relay: bool = False) -> None:
        """End the proxy's server thread, or the provider relay's, as a crash in it would."""
        from litellm.proxy import proxy_server

        (thread,) = [
            found
            for found in self.servers
            if (found._target.__self__.config.app is proxy_server.app) is not relay  # type: ignore[attr-defined]
        ]
        thread._target.__self__.should_exit = True  # type: ignore[attr-defined]
        thread.join(timeout=10)

    def evidence(self, run_id: str) -> list[dict[str, Any]]:
        directory = self.store.scratch.run_directory(run_id) / "evidence"
        return sorted(
            (json.loads(path.read_text()) for path in directory.rglob("*.json")),
            key=lambda item: item["attempt_id"],
        )


def watch(machine: Machine, patch: pytest.MonkeyPatch) -> None:
    """Record the order of the start through the loop's own collaborators, which still run."""

    def spied(name: str) -> Callable[..., Any]:
        real = getattr(loop_main, name)
        if name == "sweep":

            def real(*args: Any, **named: Any) -> Swept:
                return Swept(0, 0, 0)

        def call(*args: Any, **named: Any) -> Any:
            machine.order.append(name)
            return real(*args, **named)

        return call

    for name in ("_one_invocation", "sweep", "recover_attempts", "upload_missing", "run_loop"):
        patch.setattr(loop_main, name, spied(name))

    @contextlib.contextmanager
    def watched(**options: Any) -> Iterator[Serving]:
        machine.order.append("serving")
        before = set(threading.enumerate())
        with real_serving(**options) as handle:
            machine.gateways.append(handle)
            machine.servers += [
                found
                for found in set(threading.enumerate()) - before
                if getattr(getattr(found, "_target", None), "__name__", "") == "run"
            ]
            yield handle

    patch.setattr(loop_main, "serving", watched)


def make_machine(
    store: LocalStore,
    upstream: tuple[FakeUpstream, str],
    patch: pytest.MonkeyPatch,
    clock: Clock | None = None,
) -> Machine:
    fake, api_base = upstream
    fake.requests.clear()
    fake.denied = {}
    patch.setenv("RELAY_PROVIDER_API_KEY", KEY)
    patch.setenv("DOCKER_HOST", NO_DOCKER)
    patch.setattr(loop_main, "available", lambda: True)
    patch.setattr(loop_main, "bind_address", lambda: "127.0.0.1")
    machine = Machine(store, api_base, fake, clock or Clock())
    watch(machine, patch)
    return machine


NOVEMBER = datetime(2026, 11, 30, 23, 50, tzinfo=UTC)
# One request of the fake provider settles at 11_722_000 nanodollars and reserves 21_310_000.
ANSWERED = 11_722_000
RESERVED = 21_310_000


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return make_machine(store, upstream, monkeypatch, Clock(NOVEMBER))


@pytest.fixture
def submit(tmp_path: Path, store: LocalStore) -> Callable[..., str]:
    """Submit the first task of the local-slice handoff alone, as of the machine's start.

    A test that carries the run on the real clock passes `at`, or the run is past its deadline.
    """
    repo = init_repo(tmp_path / "project")

    def named(name: str, environment: str = "shell@project", at: datetime = NOVEMBER) -> str:
        def only_the_first(run: dict[str, Any]) -> None:
            run["project_id"] = f"loop-{name}"
            run["tasks"] = run["tasks"][:1]
            run["tasks"][0]["environment"] = environment

        def only_its_check(checks: dict[str, Any]) -> None:
            checks["checks"] = checks["checks"][:1]

        return submit_local_slice(repo, store, only_the_first, only_its_check, at)

    return named


@pytest.fixture
def two_runs(submit: Callable[..., str]) -> tuple[str, str]:
    return submit("one"), submit("two")


def states(machine: Machine, *run_ids: str) -> list[RunState]:
    return [machine.store.run(run_id).state for run_id in run_ids]
