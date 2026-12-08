"""A pytest plugin that writes the test ids each `--shard` spec in SHARD_SPECS keeps, and all of them.

Each spec runs the shard plugin's own selection over the one real collection, so the report shows
what the CI shards run without collecting once per shard.
"""

import json
import os
from pathlib import Path

import pytest

from ci_shard_plugin import Shard


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    report = {"all": [item.nodeid for item in items]}
    for spec in os.environ["SHARD_SPECS"].split():
        report[spec] = [item.nodeid for item in Shard(config, spec).select(items)]
    Path(os.environ["SHARD_REPORT"]).write_text(json.dumps(report), "utf-8")
