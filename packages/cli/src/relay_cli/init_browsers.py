"""A Playwright config whose projects need a browser the sandbox does not have."""

import posixpath
import re
from pathlib import Path

from relay_cli.init_files import head_paths, tracked_file
from relay_cli.init_spec import HandoffSpec, task_environment
from relay_domain.environments import NODE_BROWSER

CONFIG = re.compile(r"playwright\.config\.(?:ts|js|mjs|cjs|mts|cts)")
COMMENTS = re.compile(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", re.DOTALL)
BROWSERS = (
    ("Firefox", re.compile(r"firefox", re.IGNORECASE)),
    ("WebKit", re.compile(r"webkit|safari|\biphone\b|\bipad\b", re.IGNORECASE)),
)


def browser_problems(repo: Path, spec: HandoffSpec) -> list[str]:
    """One problem for each Playwright config the commit holds that names Firefox or WebKit, for
    each task that runs in the environment with Chromium."""
    tasks = [task.id for task in spec.tasks if task_environment(task) == NODE_BROWSER]
    if not tasks:
        return []
    found: list[str] = []
    for path in sorted(head_paths(repo)):
        if not CONFIG.fullmatch(posixpath.basename(path)) or "node_modules" in path.split("/"):
            continue
        raw = tracked_file(repo, path)
        text = COMMENTS.sub("", raw.decode(errors="replace")) if raw is not None else ""
        found += [
            f"{path} has a project that needs {name}, and {NODE_BROWSER} has only Chromium: "
            f"remove the project, or its task cannot run its tests ({', '.join(tasks)})"
            for name, pattern in BROWSERS
            if pattern.search(text)
        ]
    return found
