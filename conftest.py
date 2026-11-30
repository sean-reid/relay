"""With -n, a test file stays on one worker and every docker test shares one worker."""

import signal
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path

import pytest

_WATCHED_SIGNALS = (signal.SIGINT, signal.SIGTERM)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    if hasattr(config, "workerinput"):
        return
    if getattr(config.option, "numprocesses", None) and config.option.dist in ("no", "load"):
        config.option.dist = "loadgroup"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not config.pluginmanager.hasplugin("xdist"):
        return
    for item in items:
        if item.get_closest_marker("xdist_group") is None:
            group = "docker" if item.get_closest_marker("docker") else Path(item.path).as_posix()
            item.add_marker(pytest.mark.xdist_group(group))


def _leaked(before: dict[signal.Signals, object]) -> list[str]:
    return [
        f"{sig.name} handler left behind: {signal.getsignal(sig)!r} (was {old!r})"
        for sig, old in before.items()
        if signal.getsignal(sig) != old
    ]


def _handlers() -> dict[signal.Signals, object]:
    return {sig: signal.getsignal(sig) for sig in _WATCHED_SIGNALS}


@pytest.fixture(autouse=True, scope="module")
def _no_signal_handlers_left_by_a_module() -> Iterator[None]:
    before = _handlers()
    yield
    if leaks := _leaked(before):
        pytest.fail("; ".join(leaks), pytrace=False)


@pytest.fixture(autouse=True)
def _no_leaked_signal_handlers(request: pytest.FixtureRequest) -> Iterator[None]:
    before = _handlers()
    threads = set(threading.enumerate())
    yield
    new = [t.name for t in threading.enumerate() if t not in threads]
    if new:
        line = f"{threading.active_count()} active threads, left running: {', '.join(new)}"
        request.node.add_report_section("teardown", "threads", line)
        warnings.warn(f"{request.node.nodeid}: {line}", stacklevel=1)
    if leaks := _leaked(before):
        pytest.fail("; ".join(leaks), pytrace=False)
