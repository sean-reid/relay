"""A pytest plugin that writes each collected test's file, fixtures and docker mark."""

import json
import os
from typing import Any


def pytest_collection_modifyitems(items: list[Any]) -> None:
    rows = [
        {
            "file": item.path.relative_to(item.config.rootpath).as_posix(),
            "fixtures": sorted(item.fixturenames),
            "docker": item.get_closest_marker("docker") is not None,
        }
        for item in items
    ]
    with open(os.environ["FIXTURE_REPORT"], "w", encoding="utf-8") as out:
        json.dump(rows, out)
