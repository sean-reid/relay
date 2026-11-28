"""Print one sha256 for a directory tree: each entry's relative path, kind, mode and content.

Anything that is not a plain file or directory, a symbolic link above all, is refused.
"""

import hashlib
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
total = hashlib.sha256()
for path in sorted(root.rglob("*")):
    mode = path.lstat().st_mode
    relative = path.relative_to(root).as_posix().encode()
    if stat.S_ISDIR(mode):
        total.update(b"d\0" + relative + b"\0" + b"%o" % stat.S_IMODE(mode) + b"\0")
    elif stat.S_ISREG(mode):
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").digest()
        total.update(b"f\0" + relative + b"\0" + b"%o" % stat.S_IMODE(mode) + b"\0" + digest)
    else:
        sys.exit(f"{path} is neither a regular file nor a directory")
print(total.hexdigest())
