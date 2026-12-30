"""What every ecosystem gets from the shared part in real containers of its own image: the watch
on size, the outage of a downloader of its own, and a repository that holds all four locks."""

import socket
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from deps_all import Case, cases
from deps_support import MapSource
from sandbox_fixtures import leftovers, remove_leftovers

import relay_controller.deps as deps_module
from relay_controller import deps_build
from relay_controller.container import DockerSandbox
from relay_controller.deps import ECOSYSTEMS, Dependencies
from relay_controller.deps_cache import TREE, describe
from relay_controller.deps_proxy import Egress
from relay_controller.deps_types import (
    Chosen,
    DependencyError,
    DependencyOutageError,
    Resolved,
    Step,
)
from relay_controller.environments import Sandboxes
from relay_controller.scratch_watch import ScratchWatch, measure

pytestmark = pytest.mark.docker

NAMES = [eco.name for eco in ECOSYSTEMS]
SLEEP = "sleep 300"
MARKS = ("marker ", "present ", "absent ")


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    before = set(leftovers())
    yield
    found = [item for item in leftovers() if item not in before]
    remove_leftovers()
    assert found == []


@pytest.fixture(params=NAMES)
def case(request: pytest.FixtureRequest) -> Case:
    return cases()[request.param]


def env_of(case: Case) -> str:
    return sorted(case.ecosystem.environments)[0]


def one_package(chosen: Any, text: str) -> Resolved:
    return Resolved("x", frozenset({"a"}), "d" * 64)


def refused(case: Case, tmp_path: Path, **hooks: Any) -> tuple[Exception, float]:
    ecosystem = replace(
        case.ecosystem,
        choose=lambda files, committed: Chosen("x", text="x"),
        resolve=one_package,
        verify=lambda resolved, fetched: 1,
        **hooks,
    )
    deps = Dependencies(tmp_path / "cache", [ecosystem])
    sandboxes = Sandboxes()
    started = time.monotonic()
    with (
        pytest.raises((DependencyError, DependencyOutageError)) as caught,
        deps.prepare(sandboxes, MapSource(case.files), [env_of(case)]),
    ):
        pass
    return caught.value, time.monotonic() - started


def timed(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Marks of the watched container's life: when its step began, when the watch first saw
    bytes, when it ended the container, and when the step returned."""
    marks: dict[str, float] = {}
    check = ScratchWatch.check
    step = DockerSandbox.run_step

    def watched(self: ScratchWatch) -> bool:
        now = time.monotonic()
        if any(measure(each.source).size for each in self._mounts) and "first" not in marks:
            marks["first"] = now
        stop = check(self)
        if stop:
            marks.setdefault("stopped", time.monotonic())
        return stop

    def stepped(self: DockerSandbox, *args: Any, **kwargs: Any) -> Any:
        marks["step"] = time.monotonic()
        try:
            return step(self, *args, **kwargs)
        finally:
            marks["returned"] = time.monotonic()

    monkeypatch.setattr(ScratchWatch, "check", watched)
    monkeypatch.setattr(DockerSandbox, "run_step", stepped)
    return marks


def test_a_fetch_that_writes_too_much_is_killed_in_every_language(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_build, "MAX_FETCH_BYTES", 30 << 20)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    marks = timed(monkeypatch)
    script = f"dd if=/dev/zero of=/relay/fetched/big bs=1M count=200 2>/dev/null; {SLEEP}"
    began = time.monotonic()
    error, seconds = refused(case, tmp_path, fetch=lambda r: Step(("sh", "-c", script)))
    ended = began + seconds
    phases = {
        "before the step (image, proxy, network)": marks["step"] - began,
        "step start to the first bytes seen": marks["first"] - marks["step"],
        "first bytes to the watch stopping it": marks["stopped"] - marks["first"],
        "stopped to the step returning": marks["returned"] - marks["stopped"],
        "after the step (removal, network)": ended - marks["returned"],
    }
    print(f"{case.ecosystem.name}: " + ", ".join(f"{k} {v:.1f}s" for k, v in phases.items()))
    assert "the fetch was stopped: it wrote over 30 MiB" in str(error)
    assert phases["first bytes to the watch stopping it"] < 30
    assert phases["stopped to the step returning"] < 60


def test_an_install_that_writes_too_much_is_killed_in_every_language(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deps_build, "MAX_INSTALLED_BYTES", 30 << 20)
    monkeypatch.setattr(deps_build, "POLL_SECONDS", 0.2)
    mount = case.ecosystem.mount
    script = f"dd if=/dev/zero of={mount}/big bs=1M count=200 2>/dev/null; {SLEEP}"
    error, seconds = refused(
        case,
        tmp_path,
        fetch=lambda r: Step(("true",)),
        install=lambda r: Step(("sh", "-c", script)),
    )
    assert "the install was stopped: it wrote over 30 MiB" in str(error)
    assert seconds < 90


def test_a_downloader_of_the_languages_own_that_says_the_registry_is_down_is_an_outage(
    case: Case, tmp_path: Path
) -> None:
    program = "echo 'relay-fetch: the registry answered 503'; exit 4"
    error, _ = refused(case, tmp_path, fetch=lambda r: Step(("sh", "-c", program)))
    assert isinstance(error, DependencyOutageError)
    assert error.network
    assert error.hosts == case.ecosystem.hosts
    assert all(host in error.notice() for host in case.ecosystem.hosts)


def test_a_downloader_of_the_languages_own_that_refuses_the_lock_is_an_author_error(
    case: Case, tmp_path: Path
) -> None:
    lock = case.strict[0]
    program = f"echo 'relay-fetch: refused {lock} has no entry for x'; exit 3"
    error, _ = refused(case, tmp_path, fetch=lambda r: Step(("sh", "-c", program)))
    assert type(error) is DependencyError
    where = deps_module.platform()
    suffix = (
        ""
        if where == deps_module.WORKER_PLATFORM
        else f" (checked here for {where}; workers run {deps_module.WORKER_PLATFORM})"
    )
    assert str(error) == f"{lock} has no entry for x{suffix}"


def test_a_registry_that_cannot_be_reached_is_the_networks_outage_in_every_language(
    case: Case, tmp_path: Path
) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        raise socket.gaierror("no such name")

    ecosystem = case.ecosystem
    egress = {ecosystem.name: Egress(hosts=ecosystem.hosts, resolve=resolve)}
    deps = Dependencies(tmp_path / "cache", [ecosystem], egress)
    with (
        pytest.raises(DependencyOutageError) as caught,
        deps.prepare(Sandboxes(), MapSource(case.files), [env_of(case)]),
    ):
        pass
    assert caught.value.network
    assert caught.value.hosts == ecosystem.hosts
    notice = caught.value.notice()
    assert all(host in notice for host in ecosystem.hosts)
    others = {host for eco in ECOSYSTEMS for host in eco.hosts} - set(ecosystem.hosts)
    assert not any(host in notice for host in others)


def everything() -> dict[str, bytes]:
    return {path: data for each in cases().values() for path, data in each.files.items()}


def test_a_repository_with_every_lock_gives_each_language_only_its_own_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str] = []

    def build(self: deps_build.Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        name = self._eco.name
        built.append(name)
        tree = work / TREE
        tree.mkdir()
        (tree / "marker").write_text(name)
        return {
            "empty": False,
            "digest": "d" * 64,
            "count": 1,
            "bytes": 1,
            "files": describe(tree),
        }

    monkeypatch.setattr(deps_build.Builder, "build", build)
    sandboxes = Sandboxes()
    wanted = sorted(env for eco in ECOSYSTEMS for env in eco.environments)
    deps = Dependencies(tmp_path / "cache")
    with deps.prepare(sandboxes, MapSource(everything()), wanted) as found:
        assert sorted(found) == wanted
        assert sorted(built) == sorted(NAMES)
        bound = sandboxes.bound(found)
        for eco in ECOSYSTEMS:
            (env,) = eco.environments
            sandbox = bound.get(env)
            assert isinstance(sandbox, DockerSandbox)
            out, work, log = (
                tmp_path / f"out-{eco.name}",
                tmp_path / f"w-{eco.name}",
                tmp_path / "log",
            )
            out.mkdir()
            work.mkdir()
            others = " ".join(o.mount for o in ECOSYSTEMS if o.mount != eco.mount)
            script = (
                f'echo "marker $(cat {eco.mount}/marker)"; '
                f"for m in {others}; do "
                'if [ -e "$m" ]; then echo "present $m"; else echo "absent $m"; fi; done'
            )
            sandbox.run(
                ["sh", "-c", script],
                work,
                env={},
                files={},
                out=out,
                gateway_port=None,
                timeout_seconds=60,
                log=log,
            )
            lines = [line for line in log.read_text().splitlines() if line.startswith(MARKS)]
            assert lines == [f"marker {eco.name}", *(f"absent {m}" for m in others.split())]


def test_only_the_environments_a_run_names_are_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str] = []

    def build(self: deps_build.Builder, chosen: Chosen, work: Path) -> dict[str, Any]:
        built.append(self._eco.name)
        (work / TREE).mkdir()
        return {"empty": True, "digest": "d" * 64, "count": 0, "bytes": 0}

    monkeypatch.setattr(deps_build.Builder, "build", build)
    monkeypatch.setattr(deps_module, "platform", lambda: "linux/aarch64")
    deps = Dependencies(tmp_path / "cache")
    with deps.prepare(Sandboxes(), MapSource(everything()), ["shell@project", "node@26"]) as found:
        assert found == {}
    assert sorted(built) == ["node", "python"]
