"""With -n, a test file stays on one worker and every docker test shares one worker."""

import signal
import threading
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any

import pytest

_WATCHED_SIGNALS = (signal.SIGINT, signal.SIGTERM)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    if hasattr(config, "workerinput"):
        return
    if getattr(config.option, "numprocesses", None) and config.option.dist in ("no", "load"):
        config.option.dist = "loadgroup"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("shard")
    group.addoption("--shard", metavar="NAME:K/N", help="run shard K of N of the table NAME")
    group.addoption("--shard-record", metavar="PATH", help="write the seconds each file took")


def pytest_configure(config: pytest.Config) -> None:
    if spec := config.getoption("shard"):
        from ci_shard_plugin import Shard

        config.pluginmanager.register(Shard(config, spec), "shard-run")
    # A shell starts a background job with SIGINT ignored, and every child inherits that.
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not config.pluginmanager.hasplugin("xdist"):
        return
    for item in items:
        if item.get_closest_marker("xdist_group") is None:
            group = "docker" if item.get_closest_marker("docker") else Path(item.path).as_posix()
            item.add_marker(pytest.mark.xdist_group(group))


def _leaked(before: dict[signal.Signals, Any]) -> list[str]:
    leaks = []
    for sig, old in before.items():
        now = signal.getsignal(sig)
        if now == old:
            continue
        leaks.append(f"{sig.name} handler left behind: {now!r} (was {old!r})")
        restorable = callable(old) or old in (signal.SIG_DFL, signal.SIG_IGN)
        if restorable and threading.current_thread() is threading.main_thread():
            signal.signal(sig, old)
    return leaks


def _handlers() -> dict[signal.Signals, object]:
    return {sig: signal.getsignal(sig) for sig in _WATCHED_SIGNALS}


@pytest.fixture(autouse=True, scope="module")
def _no_signal_handlers_left_by_a_module(request: pytest.FixtureRequest) -> Iterator[None]:
    before = _handlers()
    yield
    if leaks := _leaked(before):
        pytest.fail(
            f"module- or fixture-scope leak in {request.module.__name__}: " + "; ".join(leaks),
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _no_leaked_signal_handlers() -> Iterator[None]:
    before = _handlers()
    yield
    if leaks := _leaked(before):
        pytest.fail("; ".join(leaks), pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if call.when == "call" and report.failed:
        try:
            names = ", ".join(t.name for t in threading.enumerate())
            state = [f"{sig.name} handler: {handler!r}" for sig, handler in _handlers().items()]
            state.append(f"{threading.active_count()} live threads: {names}")
            report.sections.append(("Process state at the failure", "\n".join(state)))
        except Exception:
            pass
    return report
