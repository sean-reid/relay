import json
import os
import sys
from pathlib import Path
from typing import Any

MARKER = "relay-pytest-config"


def _inside(path: Path | None, root: Path) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def pytest_configure(config: Any) -> None:
    token = os.environ.get("RELAY_PYTEST_NONCE")
    tree = os.environ.get("RELAY_PYTEST_TREE")
    if not token or not tree:
        return
    root = Path(tree).resolve()
    report = {
        "plugin": os.path.dirname(os.path.abspath(__file__)),
        "rootdir": _inside(config.rootpath, root),
        "inifile": _inside(config.inipath, root),
    }
    sys.stdout.write(f"\n{MARKER} {token} {json.dumps(report)}\n")
    sys.stdout.flush()
