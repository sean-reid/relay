import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

MARKER = "relay-pytest-config"
REPORT: dict[str, Any] = {}


def _inside(path: Path | None, root: Path) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def _read(config: Any) -> dict[str, Any] | None:
    tree = os.environ.get("RELAY_PYTEST_TREE")
    if not tree:
        return None
    root = Path(tree).resolve()
    return {
        "plugin": os.path.dirname(os.path.abspath(__file__)),
        "rootdir": _inside(config.rootpath, root),
        "inifile": _inside(config.inipath, root),
    }


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: Any) -> None:
    found = _read(early_config)
    if found is not None:
        REPORT.update(found)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: Any) -> None:
    token = os.environ.get("RELAY_PYTEST_NONCE")
    report = REPORT or _read(config)
    if not token or report is None:
        return
    sys.stdout.write(f"\n{MARKER} {token} {json.dumps(report)}\n")
    sys.stdout.flush()
