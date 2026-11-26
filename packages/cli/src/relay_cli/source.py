"""Capture the exact source a handoff refers to, without touching the owner's branch or index."""

import fnmatch
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from relay_domain.bundle import Submodule
from relay_store.gitio import GitError, git, nul_separated, text

CHECKPOINT_REFS = "refs/relay/checkpoints"
_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    ".dev.vars",
    "*.pem",
    "*.key",
    "*.p8",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "*.tfvars",
    "id_rsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "credentials",
    "credentials.json",
    "secrets.*",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
)
_LFS_POINTER = re.compile(
    rb"\Aversion https://git-lfs\.github\.com/spec/v1\n(?:.*\n)*?oid sha256:([0-9a-f]{64})\n"
)


@dataclass(frozen=True)
class Checkout:
    root: Path
    head: str
    dirty: tuple[str, ...]
    untracked: tuple[str, ...]


@dataclass
class Capture:
    """What was captured, and every reason the capture is not complete."""

    base_commit: str
    commit: str
    captured: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    submodules: tuple[Submodule, ...] = ()
    lfs_paths: tuple[str, ...] = ()
    problems: list[str] = field(default_factory=list)

    @property
    def checkpoint(self) -> bool:
        return self.commit != self.base_commit


def inspect(repo: Path) -> Checkout:
    root = Path(text(repo, "rev-parse", "--show-toplevel"))
    head = text(root, "rev-parse", "HEAD")
    entries = nul_separated(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    dirty: list[str] = []
    untracked: list[str] = []
    index = 0
    while index < len(entries):
        code, path = entries[index][:2], entries[index][3:]
        index += 1
        if code == "??":
            untracked.append(path)
            continue
        dirty.append(path)
        if "R" in code or "C" in code:
            dirty.append(entries[index])
            index += 1
    return Checkout(root, head, tuple(sorted(set(dirty))), tuple(sorted(untracked)))


def _selected(path: str, selectors: tuple[str, ...]) -> bool:
    return any(path == item or path.startswith(item.rstrip("/") + "/") for item in selectors)


def looks_secret(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _SECRET_PATTERNS)


def capture(
    repo: Path,
    include: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
    *,
    ignore: Path | None = None,
    owner_emails: tuple[str, ...] = (),
) -> Capture:
    """Decide the source commit for a handoff.

    Every tracked change must be named by `include` or `exclude`. Untracked files are left
    out unless included. Included work is committed to a checkpoint ref beside the owner's
    branch; the branch, the index, and the working tree are not changed. Files under
    `ignore`, the handoff directory itself, are not source and are not listed. A checkpoint is
    made only when the address git would put on it, as author and committer, is in `owner_emails`.
    """
    checkout = inspect(repo)
    root = checkout.root
    result = Capture(base_commit=checkout.head, commit=checkout.head)
    dirty = tuple(path for path in checkout.dirty if _exists(root, checkout.head, path))
    untracked = checkout.untracked
    if ignore is not None and ignore.resolve().is_relative_to(root.resolve()):
        inside = ignore.resolve().relative_to(root.resolve()).as_posix()
        untracked = tuple(path for path in untracked if not _selected(path, (inside,)))
    changed = tuple(sorted({*dirty, *untracked}))

    result.problems += [
        f"{path!r} is not a UTF-8 file name; rename it or delete it before a handoff"
        for path in changed
        if not _is_utf8(path)
    ]
    for selector in (*include, *exclude):
        if not any(_selected(path, (selector,)) for path in changed):
            result.problems.append(f"{selector} names no changed or untracked file")
    both = sorted(path for path in changed if _selected(path, include) and _selected(path, exclude))
    result.problems += [f"{path} is both included and excluded" for path in both]

    chosen = tuple(path for path in changed if _selected(path, include))
    result.problems += [
        f"{path} looks like a credential file and is never captured; exclude it"
        for path in chosen
        if looks_secret(path)
    ]
    result.problems += [
        f"{path} has uncommitted changes; pass --include {path} to capture them "
        f"or --exclude {path} to leave them out"
        for path in dirty
        if not _selected(path, include) and not _selected(path, exclude)
    ]
    result.excluded = tuple(path for path in changed if path not in chosen)

    if chosen and not result.problems:
        try:
            identity = _identity(root)
            result.problems += _unlisted(identity, owner_emails)
            if not result.problems:
                result.commit = _checkpoint(checkout, chosen)
                result.problems += _inexact(root, checkout.head, result.commit, chosen)
                result.problems += _misattributed(root, result.commit, identity)
        except (GitError, OSError) as error:
            result.problems.append(f"could not checkpoint the selected work: {error}")
        result.captured = chosen

    if not result.problems:
        result.submodules, problems = _submodules(root, result.commit)
        result.problems += problems
        result.lfs_paths, problems = _lfs(root, result.commit)
        result.problems += problems
    if result.problems:
        result.commit = checkout.head
    else:
        git(root, "update-ref", f"{CHECKPOINT_REFS}/{result.commit}", result.commit)
    return result


def _is_utf8(path: str) -> bool:
    try:
        path.encode()
    except UnicodeEncodeError:
        return False
    return True


def _exists(root: Path, head: str, path: str) -> bool:
    """Whether a status entry is a change against HEAD, not a file added and deleted again."""
    file = root / path
    if file.exists() or file.is_symlink():
        return True
    return git(root, "cat-file", "-e", f"{head}:{path}", check=False).returncode == 0


def _address(ident: str) -> str:
    return ident[ident.rindex("<") + 1 : ident.rindex(">")]


def _identity(root: Path) -> tuple[str, str]:
    """The author and committer addresses git would put on a commit made in `root`."""
    return (
        _address(text(root, "var", "GIT_AUTHOR_IDENT")),
        _address(text(root, "var", "GIT_COMMITTER_IDENT")),
    )


def _unlisted(identity: tuple[str, str], allowed: tuple[str, ...]) -> list[str]:
    known = {item.strip().lower() for item in allowed if item.strip()}
    author, committer = identity
    carried = author if author == committer else f"{author} as author and {committer} as committer"
    advice = "commit the work yourself, or pass --owner-email to allow the address"
    if not known:
        return [
            f"the tree has uncommitted work, and a checkpoint of it would carry {carried}; "
            f"no --owner-email is set, so {advice}"
        ]
    return [
        f"the tree has uncommitted work, and a checkpoint of it would carry {address}, "
        f"which is not an --owner-email address; {advice}"
        for address in dict.fromkeys(identity)
        if address.lower() not in known
    ]


def _misattributed(root: Path, commit: str, identity: tuple[str, str]) -> list[str]:
    made = tuple(text(root, "show", "-s", "--format=%ae%n%ce", commit).split("\n"))
    if tuple(item.lower() for item in made) == tuple(item.lower() for item in identity):
        return []
    return [
        f"the checkpoint carries {made[0]} and {made[1]}, not the {identity[0]} and {identity[1]} that were checked"
    ]


def _checkpoint(checkout: Checkout, paths: tuple[str, ...]) -> str:
    """Commit the chosen paths on top of HEAD through a scratch index."""
    root = checkout.root
    when = text(root, "show", "-s", "--format=%cI", checkout.head)
    with tempfile.TemporaryDirectory() as scratch:
        env = {"GIT_INDEX_FILE": os.path.join(scratch, "index")}
        git(root, "read-tree", checkout.head, env=env)
        git(root, "add", "--all", "--", *paths, env=env | {"GIT_LITERAL_PATHSPECS": "1"})
        tree = text(root, "write-tree", env=env)
    dated = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    message = "relay: checkpoint uncommitted work for a handoff"
    return text(root, "commit-tree", tree, "-p", checkout.head, "-m", message, env=dated)


def _inexact(root: Path, head: str, commit: str, paths: tuple[str, ...]) -> list[str]:
    """Ways the checkpoint differs from the chosen paths as they are in the working tree.

    Content is compared as git stores it, after the repository's clean filters.
    """
    literal = {"GIT_LITERAL_PATHSPECS": "1"}
    names = git(root, "diff-tree", "-r", "-z", "--no-renames", "--name-only", head, commit)
    touched = {part.decode(errors="surrogateescape") for part in names.stdout.split(b"\0") if part}
    problems = [f"{path} was captured but not selected" for path in sorted(touched - set(paths))]
    for path in paths:
        file = root / path
        stored = git(root, "rev-parse", "--verify", "--quiet", f"{commit}:{path}", check=False)
        if not file.exists() and not file.is_symlink():
            if stored.returncode == 0:
                problems.append(f"{path} was deleted but is still in the checkpoint")
            continue
        if file.is_symlink():
            link = os.readlink(file).encode(errors="surrogateescape")
            current = git(root, "hash-object", "--stdin", stdin=link).stdout.decode().strip()
        else:
            current = text(root, "hash-object", "--", path, env=literal)
        if stored.returncode != 0 or stored.stdout.decode().strip() != current:
            problems.append(f"{path} in the checkpoint differs from the working tree")
    return problems


def _submodules(root: Path, commit: str) -> tuple[tuple[Submodule, ...], list[str]]:
    listing = git(root, "ls-tree", "-r", "-z", commit).stdout.split(b"\0")
    gitlinks = {
        entry.split(b"\t", 1)[1].decode(): entry.split()[2].decode()
        for entry in listing
        if entry.startswith(b"160000 ")
    }
    if not gitlinks:
        return (), []
    urls: dict[str, str] = {}
    config = git(root, "config", "--blob", f"{commit}:.gitmodules", "--list", check=False)
    names: dict[str, dict[str, str]] = {}
    for line in config.stdout.decode().splitlines():
        key, _, value = line.partition("=")
        match = re.fullmatch(r"submodule\.(.+)\.(path|url)", key)
        if match:
            names.setdefault(match.group(1), {})[match.group(2)] = value
    for values in names.values():
        if "path" in values and "url" in values:
            urls[values["path"]] = values["url"]

    found, problems = [], []
    for path, pinned in sorted(gitlinks.items()):
        if path not in urls:
            problems.append(f"submodule {path} has no url in .gitmodules at {commit[:12]}")
            continue
        found.append(Submodule(path=path, commit=pinned, url=urls[path]))
        inner = root / path
        try:
            current = text(inner, "rev-parse", "HEAD") if (inner / ".git").exists() else ""
        except GitError:
            current = ""
        if not current:
            problems.append(
                f"submodule {path} is not checked out; run git submodule update --init {path}"
            )
        elif current != pinned:
            problems.append(
                f"submodule {path} is at {current[:12]}, the source pins {pinned[:12]}; "
                f"commit the new pointer or run git submodule update {path}"
            )
        elif git(inner, "status", "--porcelain").stdout:
            problems.append(f"submodule {path} has uncommitted changes that would not be captured")
        elif not git(inner, "branch", "--remotes", "--contains", pinned, check=False).stdout:
            problems.append(
                f"submodule {path} pins {pinned[:12]}, which is on no remote branch; "
                f"push it from {path} so a worker can fetch it"
            )
        elif b"\n160000 " in b"\n" + git(inner, "ls-tree", "-r", pinned).stdout:
            problems.append(f"submodule {path} has submodules of its own, which are not supported")
    return tuple(found), problems


def _lfs(root: Path, commit: str) -> tuple[tuple[str, ...], list[str]]:
    paths = nul_separated(root, "ls-tree", "-r", "-z", "--name-only", commit)
    if not paths:
        return (), []
    listing = "\0".join(paths).encode(errors="surrogateescape") + b"\0"
    checked = git(
        root,
        "check-attr",
        f"--source={commit}",
        "-z",
        "--stdin",
        "filter",
        stdin=listing,
        check=False,
    )
    if checked.returncode != 0:
        checked = git(root, "check-attr", "-z", "--stdin", "filter", stdin=listing)
    fields = [part.decode(errors="surrogateescape") for part in checked.stdout.split(b"\0") if part]
    tracked = [fields[i] for i in range(0, len(fields) - 2, 3) if fields[i + 2] == "lfs"]
    common = Path(text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    found, problems = [], []
    for path in tracked:
        blob = git(root, "cat-file", "blob", f"{commit}:{path}").stdout
        pointer = _LFS_POINTER.match(blob)
        if pointer is None:
            continue
        found.append(path)
        oid = pointer.group(1).decode()
        if not (common / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).is_file():
            problems.append(
                f"{path} is a Git LFS pointer whose object is not downloaded; run git lfs fetch"
            )
    return tuple(found), problems


def write_bundle(repo: Path, commit: str, destination: Path) -> str:
    """Write a git bundle holding `commit` and its history. Returns the file's sha256."""
    root = Path(text(repo, "rev-parse", "--show-toplevel"))
    ref = f"{CHECKPOINT_REFS}/{commit}"
    git(root, "-c", "pack.threads=1", "bundle", "create", str(destination), ref)
    git(root, "bundle", "verify", str(destination))
    return hashlib.sha256(destination.read_bytes()).hexdigest()
