"""`--shard NAME:K/N` keeps the test files shard K of N is given; see ci_shards."""

import json
from collections import defaultdict
from pathlib import Path

import pytest

import ci_shards


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("shard")
    group.addoption("--shard", metavar="NAME:K/N", help="run shard K of N of the table NAME")
    group.addoption("--shard-record", metavar="PATH", help="write the seconds each file took")


def pytest_configure(config: pytest.Config) -> None:
    if spec := config.getoption("shard"):
        config.pluginmanager.register(Shard(config, spec), "shard-run")


def file_of(nodeid: str) -> str:
    return nodeid.partition("::")[0]


class Shard:
    def __init__(self, config: pytest.Config, spec: str) -> None:
        self.config = config
        self.spec = spec
        self.name, self.index, self.count = ci_shards.parse(spec)
        self.seconds = ci_shards.load(self.name)
        self.mine: set[str] = set()
        self.spent: defaultdict[str, float] = defaultdict(float)

    def select(self, items: list[pytest.Item]) -> list[pytest.Item]:
        """The items in the files this shard is given."""
        files = {file_of(item.nodeid) for item in items}
        self.mine = set(ci_shards.split(files, self.seconds, self.count)[self.index - 1])
        return [item for item in items if file_of(item.nodeid) in self.mine]

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        kept = self.select(items)
        keep = {id(item) for item in kept}
        self.config.hook.pytest_deselected(items=[i for i in items if id(i) not in keep])
        items[:] = kept

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.spent[file_of(report.nodeid)] += report.duration

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        write = terminalreporter.write_line
        expected = sum(self.seconds.get(path, 0.0) for path in self.mine)
        write(
            f"shard {self.spec}: {len(self.mine)} files, {sum(self.spent.values()):.0f} s "
            f"measured, {expected:.0f} s expected from scripts/ci_timings.json"
        )
        for path, took in sorted(self.spent.items(), key=lambda pair: -pair[1])[:10]:
            write(f"  {took:7.1f} s  {path}")
        untimed = sorted(path for path in self.mine if path not in self.seconds)
        if untimed:
            write(f"::warning::{len(untimed)} files have no timing: {', '.join(untimed[:5])}")
        if record := self.config.getoption("shard_record"):
            Path(record).write_text(json.dumps(dict(sorted(self.spent.items())), indent=1) + "\n")
