"""The hashed list pip installs from: every line a pinned release with sha256 hashes and nothing
else. Lengths are capped before any pattern runs, and every pattern is linear."""

import hashlib
import re

from relay_controller.deps_types import DependencyError, Resolved

MAX_LINE = 64 * 1024
MAX_HASHES = 512
MAX_PACKAGES = 1500

HEAD = re.compile(
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?P<extras>\[[A-Za-z0-9._,-]*\])?"
    r"==(?P<version>[A-Za-z0-9._!+*-]+)(?: ?; ?(?P<marker>[^#]*))?"
)
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")
HASH_MARK = " --hash="


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _refuse_line(line: str, number: int) -> str:
    word = line[:200].split()[0] if line[:200].split() else line[:200]
    if word.startswith("-"):
        return f"line {number}: the option {word.split('=')[0]} is not allowed"
    if "@" in line or "://" in line or word.startswith(("git+", ".", "/", "~")):
        return f"line {number}: {word} is a URL, a git source or a path, not a pinned release"
    if "==" not in word and "==" not in line[:400]:
        return f"line {number}: {word} is not pinned with =="
    if "--hash=sha256:" not in line:
        return f"line {number}: {word} has no sha256 hash"
    return f"line {number}: {word} is not a pinned requirement with sha256 hashes"


def _too_long(number: int) -> DependencyError:
    return DependencyError(f"line {number}: is over {MAX_LINE // 1024} KiB")


def _logical(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    pending, started = "", 0
    for number, raw in enumerate(text.splitlines(), 1):
        if len(raw) > MAX_LINE:
            raise _too_long(number)
        piece = raw.split(" #")[0] if not raw.lstrip().startswith("#") else ""
        if not pending:
            started = number
        if piece.rstrip().endswith("\\"):
            pending += piece.rstrip()[:-1] + " "
        else:
            pending += piece
            if pending.strip():
                lines.append((started, " ".join(pending.split())))
            pending = ""
        if len(pending) > MAX_LINE:
            raise _too_long(started)
    if pending.strip():
        lines.append((started, " ".join(pending.split())))
    return lines


def parse(text: str) -> Resolved:
    """The list `text` holds, once every line is a pinned release with a sha256 hash and nothing
    else: no option, URL, git source or path. The result is sorted, so the same set of
    requirements always has the same digest."""
    entries: list[str] = []
    names: set[str] = set()
    for number, line in _logical(text):
        head, mark, tail = line.partition(HASH_MARK)
        tokens = (HASH_MARK.strip() + tail).split() if mark else []
        if len(tokens) > MAX_HASHES:
            raise DependencyError(f"line {number}: has over {MAX_HASHES} hashes")
        found = HEAD.fullmatch(head)
        hashes = [HASH.fullmatch(token) for token in tokens]
        if found is None or not tokens or not all(hashes):
            raise DependencyError(_refuse_line(line, number))
        name = canonical(found["name"])
        digests = sorted({item.group(1) for item in hashes if item})
        marker = f" ; {found['marker']}" if found["marker"] else ""
        entries.append(
            f"{name}{found['extras'] or ''}=={found['version']}{marker} "
            + " ".join(f"--hash=sha256:{h}" for h in digests)
        )
        names.add(name)
    if len(entries) > MAX_PACKAGES:
        raise DependencyError(f"the list has {len(entries)} entries; the limit is {MAX_PACKAGES}")
    body = "\n".join(sorted(entries)) + ("\n" if entries else "")
    return Resolved(body, frozenset(names), hashlib.sha256(body.encode()).hexdigest())
