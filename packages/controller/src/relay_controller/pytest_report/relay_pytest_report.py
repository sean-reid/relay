import json
import os
import sys
from typing import Any

import pytest

MARKER = "relay-pytest-config"
REPORT: dict[str, Any] = {}


def _read(config: Any) -> dict[str, Any]:
    ini = config.inipath
    return {
        "rootdir": str(config.rootpath),
        "inifile": None if ini is None else str(ini),
        "target": None if ini is None else os.path.realpath(ini),
    }


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: Any) -> None:
    REPORT.update(_read(early_config))


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: Any) -> None:
    token = os.environ.get("RELAY_PYTEST_NONCE")
    if not token:
        return
    sys.stdout.write(f"\n{MARKER} {token} {json.dumps(REPORT or _read(config))}\n")
    sys.stdout.flush()
