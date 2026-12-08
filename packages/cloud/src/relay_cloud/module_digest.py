"""A digest over the module's own files as the commit holds them, in the form the module's
`module_digest` output computes, so `update` can tell that the infrastructure a stack applied is
the one this checkout holds. Files that are ignored, untracked or only in the folder are not in
it."""

import hashlib
import subprocess
from collections.abc import Mapping
from pathlib import Path

from relay_cloud.aws import without_aws
from relay_cloud.errors import CloudError

MODULE = "infra/relay"


def _git(root: Path, environ: Mapping[str, str], *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=60,
            check=True,
            env=without_aws(environ),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise CloudError(f"I couldn't read {MODULE} from the commit {root} is at.") from None


def of(root: Path, environ: Mapping[str, str]) -> str:
    listing = _git(root, environ, "ls-tree", "-z", "HEAD", f"{MODULE}/").split(b"\0")
    names = []
    for entry in listing:
        if not entry:
            continue
        head, _, path = entry.partition(b"\t")
        mode, kind, _ = head.split(b" ")
        name = path.decode().removeprefix(f"{MODULE}/")
        if kind == b"blob" and mode in (b"100644", b"100755") and not name.startswith("."):
            names.append(name)
    lines = [
        f"{n} {hashlib.sha256(_git(root, environ, 'show', f'HEAD:{MODULE}/{n}')).hexdigest()}"
        for n in sorted(names)
    ]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()
