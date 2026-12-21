"""A Playwright config whose projects need a browser the sandbox does not have."""

import contextlib
import itertools
import posixpath
import re
import shlex
from pathlib import Path

from relay_cli.init_files import head_paths, tracked_file
from relay_cli.init_spec import HandoffSpec, task_environment
from relay_domain.environments import NODE, NODE_BROWSER

CONFIG = re.compile(r"playwright\.config\.(?:ts|js|mjs|cjs|mts|cts)")
COMMENTS = re.compile(r"/\*.*?\*/|(?<![:\"'])//[^\n]*", re.DOTALL)
BROWSERS = (
    ("Firefox", re.compile(r"firefox", re.IGNORECASE)),
    ("WebKit", re.compile(r"webkit|safari|\biphone\b|\bipad\b", re.IGNORECASE)),
)


def runs_playwright(argv: tuple[str, ...]) -> bool:
    """Whether the command line, or the script of an `sh -c`, runs `playwright test`."""
    words = list(argv)
    if "-c" in argv[1:]:
        with contextlib.suppress(IndexError, ValueError):
            words += shlex.split(argv[argv.index("-c") + 1])
    names = [posixpath.basename(word) for word in words]
    return any(a == "playwright" and b == "test" for a, b in itertools.pairwise(names))


def plain_node_problems(spec: HandoffSpec) -> list[str]:
    """One problem for each check of a task in node@26 that runs `playwright test`, which has no
    browser there."""
    named = {
        check_id: task.id
        for task in spec.tasks
        if task_environment(task) == NODE
        for check_id in task.checks
    }
    return [
        f"check {check.id} runs playwright test, and {NODE} has no browser: give task "
        f"{named[check.id]} language: typescript@26-browser"
        for check in spec.checks
        if check.id in named and runs_playwright(check.argv)
    ]


def browser_problems(repo: Path, spec: HandoffSpec) -> list[str]:
    """One problem for each Playwright config the commit holds that names Firefox or WebKit, for
    each task that runs in the environment with Chromium."""
    tasks = [task.id for task in spec.tasks if task_environment(task) == NODE_BROWSER]
    if not tasks:
        return plain_node_problems(spec)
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
    return found + plain_node_problems(spec)
