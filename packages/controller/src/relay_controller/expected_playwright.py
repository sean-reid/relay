"""The tests `playwright test` runs, read from the spec files its command names."""

import posixpath
from collections.abc import Sequence

from relay_controller.expected_files import ExpectedTest, Reader, Trust
from relay_controller.expected_node import names_in

DENIED_FLAGS = (
    "--config",
    "-c",
    "--grep",
    "-g",
    "--grep-invert",
    "--gv",
    "--project",
    "--shard",
    "--last-failed",
    "--only-changed",
    "--list",
    "--tsconfig",
)


def playwright_tests(
    reader: Reader, trust: Trust, args: Sequence[str]
) -> tuple[ExpectedTest, ...] | None:
    """The tests of the trusted spec files the command names, or None when it names none, names
    anything but an existing file, or has an option that selects tests or reads another config.
    Where the config alone says which files run, no list is made."""
    if any(arg.split("=")[0] in DENIED_FLAGS for arg in args if arg.startswith("-")):
        return None
    files = [arg for arg in args if not arg.startswith("-")]
    if not files:
        return None
    found: list[ExpectedTest] = []
    for item in files:
        path = posixpath.normpath(item)
        if path.startswith(("/", "..")) or not reader.exists(path):
            return None
        if trust(path):
            found += [ExpectedTest(path, name) for name in names_in(reader.read(path) or "")]
    return tuple(sorted(set(found)))
