"""A digest over the module's own files, as the module's `module_digest` output computes it, so
`update` can tell that the infrastructure a stack applied is the one this checkout holds."""

import hashlib
from pathlib import Path


def of(folder: Path) -> str:
    names = sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith("."))
    lines = [f"{n} {hashlib.sha256((folder / n).read_bytes()).hexdigest()}" for n in names]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()
