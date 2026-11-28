"""Print one sha256 for a directory tree: every file's relative path and content, in path order."""

import hashlib
import sys
from pathlib import Path

root = Path(sys.argv[1])
total = hashlib.sha256()
for path in sorted(p for p in root.rglob("*") if p.is_file()):
    total.update(path.relative_to(root).as_posix().encode() + b"\0")
    with path.open("rb") as handle:
        total.update(hashlib.file_digest(handle, "sha256").digest())
print(total.hexdigest())
