"""With -n, a test file stays on one worker and every docker test shares one worker."""

import signal
import threading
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


@pytest.fixture(autouse=True)
def _no_leaked_signal_handlers(request: pytest.FixtureRequest) -> Iterator[None]:
    handlers = {sig: signal.getsignal(sig) for sig in _WATCHED_SIGNALS}
    threads = set(threading.enumerate())
    yield
    new = [t.name for t in threading.enumerate() if t not in threads]
    if new:
        request.node.add_report_section(
            "teardown", "threads", f"{threading.active_count()} active, new: {', '.join(new)}"
        )
    for sig, before in handlers.items():
        after = signal.getsignal(sig)
        if after != before:
            pytest.fail(
                f"{sig.name} handler left behind: {after!r} (was {before!r})", pytrace=False
            )
