"""go.mod and go.sum text for the unit tests of the Go lock rules."""

import hashlib

from relay_controller.deps_go_fetch import hash1


def h(seed: str) -> str:
    return hash1([("x", hashlib.sha256(seed.encode()).hexdigest())])


def sums(*entries: str) -> bytes:
    """go.sum lines for 'module version' entries: an archive hash for each, a go.mod hash for
    each, and a go.mod hash alone for an entry that ends in /go.mod."""
    lines = []
    for entry in entries:
        module, version = entry.split()
        if version.endswith("/go.mod"):
            lines.append(f"{module} {version} {h(entry)}")
        else:
            lines.append(f"{module} {version} {h(entry)}")
            lines.append(f"{module} {version}/go.mod {h(entry + '/go.mod')}")
    return ("\n".join(lines) + "\n").encode()


def gomod(*lines: str, go: str = "1.27", module: str = "example.com/app") -> bytes:
    return "\n".join([f"module {module}", "", f"go {go}", "", *lines, ""]).encode()


TEXT = "golang.org/x/text v0.44.0"
SYNC = "golang.org/x/sync v0.25.0"
