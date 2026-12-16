"""The files `agentctl init` reads: the spec's directory, and the commit the handoff pins."""

import json
import os
import re
import tomllib
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from relay_cli.source import looks_secret
from relay_domain import cargo_lock
from relay_domain.cargo_lock import LockError
from relay_domain.dependency_files import (
    GO_LOCKS,
    NODE_LOCKS,
    NODE_MANIFEST,
    PYTHON_LOCKS,
    RUST_LOCKS,
    TOFU_LOCK,
)
from relay_domain.identifiers import RelativeGlob, RelativePath, glob_covers
from relay_store.gitio import git

REGULAR_MODES = ("100644", "100755")
OS_NOISE = frozenset({".DS_Store", "Thumbs.db"})
PYTEST_ONLY_FILES = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")
SHARED_CONFIG_FILES = ("pyproject.toml", "tox.ini", "setup.cfg")
PYTHON_MARKERS = ("setup.py", *PYTEST_ONLY_FILES, *SHARED_CONFIG_FILES)
CACHES = frozenset({"__pycache__", ".pytest_cache"})
MAX_FILE_BYTES = 5 << 20
MAX_TOTAL_BYTES = 50 << 20
_PLAIN = TypeAdapter(RelativePath)
_GLOB = TypeAdapter(RelativeGlob)
VENDORED = ("vendor", "node_modules")


def tracked_file(repo: Path, path: str) -> bytes | None:
    """The bytes of a regular file the commit holds at exactly `path`, else None."""
    listed = git(repo, "ls-tree", "-z", "--full-tree", "HEAD", "--", path, check=False)
    entries = [entry for entry in listed.stdout.split(b"\0") if entry]
    if listed.returncode != 0 or len(entries) != 1:
        return None
    meta, _, name = entries[0].partition(b"\t")
    mode, kind, sha = meta.decode().split(" ")
    if name.decode(errors="replace") != path or kind != "blob" or mode not in REGULAR_MODES:
        return None
    return git(repo, "cat-file", "blob", sha, check=False).stdout


def head_paths(repo: Path) -> frozenset[str]:
    """Every path of a file the commit holds."""
    listed = git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD", check=False)
    names = (entry.decode(errors="replace") for entry in listed.stdout.split(b"\0") if entry)
    return frozenset(names)


def is_python_project(paths: frozenset[str]) -> bool:
    return any(marker in paths for marker in PYTHON_MARKERS)


def looks_python(paths: frozenset[str]) -> bool:
    """Whether the commit has a Python marker at its root or any .py file."""
    return is_python_project(paths) or any(path.endswith(".py") for path in paths)


def literal_pattern(path: str) -> bool:
    """Whether a committed path can stand as its own protected path: one `protected_paths` takes,
    and with no `*` or `?` to act as a wildcard."""
    if any(char in path for char in "*?"):
        return False
    try:
        _GLOB.validate_python(path)
    except ValidationError:
        return False
    return True


class PytestReach:
    """Where a check's pytest looks: `named` are the directories its argv names (the rootdir when
    it names none), `collected` the directories it collects test files from, `files` the test
    files it names. `config` is every directory pytest walks for rootdir and inifile discovery."""

    def __init__(self, paths: frozenset[str], argv: tuple[str, ...]) -> None:
        self.named: list[str] = []
        self.collected: list[str] = []
        self.files: list[str] = []
        self.pytest = False
        tokens = list(argv)
        for index, token in enumerate(tokens):
            if token.rsplit("/", 1)[-1] in ("pytest", "py.test"):
                self.pytest = True
                tokens = tokens[index + 1 :]
                break
        else:
            return
        directories = {d for p in paths for d in _ancestors(p)}
        for token in tokens:
            target = token.split("::", 1)[0].removeprefix("./").rstrip("/")
            if token.startswith("-") or (not target and token != "."):
                continue
            if target in ("", "."):
                self.named.append("")
                self.collected.append("")
            elif target in paths or target.endswith(".py"):
                self.files.append(target)
                self.named.append(target.rpartition("/")[0])
            elif target in directories or "/" in target:
                self.named.append(target)
                self.collected.append(target)
        if not self.named:
            self.named, self.collected = [""], [""]

    @property
    def config(self) -> list[str]:
        found: list[str] = []
        for directory in self.named:
            parts = directory.split("/") if directory else []
            for depth in range(len(parts), 0, -1):
                found.append("/".join(parts[:depth]))
        return list(dict.fromkeys(found))


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")[:-1]
    return ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _under(path: str, directory: str) -> bool:
    return not directory or path.startswith(f"{directory}/")


def _missing_markers(paths: frozenset[str], reach: PytestReach) -> list[str]:
    """For each directory holding a committed test file the check collects or names, its
    `__init__.py` when the commit lacks one, and going up while the directories have one, the
    first that lacks one: adding it makes pytest import a package at collection. Directories
    under tests/ are left to tests/**."""
    found: list[str] = []
    tests = [
        p
        for p in paths
        if _is_test_file(p) and (p in reach.files or any(_under(p, d) for d in reach.collected))
    ]
    for directory in sorted({p.rsplit("/", 1)[0] for p in tests if "/" in p}):
        if directory == "tests" or directory.startswith("tests/"):
            continue
        parts = directory.split("/")
        while parts:
            marker = "/".join([*parts, "__init__.py"])
            if marker not in paths:
                if marker not in found:
                    found.append(marker)
                break
            parts.pop()
        else:
            if "__init__.py" not in paths and "__init__.py" not in found:
                found.append("__init__.py")
    return found


def default_protected(
    paths: frozenset[str], left_out: list[str] | None = None, argv: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """The test and configuration paths that decide how Python tests run. pytest reads the files
    only it uses, and conftest.py, in the directory of each path it is given and above it, so
    those are covered at any depth. The lock files uv.lock and requirements.txt are covered at the
    root. pyproject.toml, tox.ini and setup.cfg are covered at the root, by path wherever the
    commit has one, and, when `argv` runs pytest, in each directory it names and each directory
    above one, so a new package elsewhere can ship its own. One inside a vendored directory is
    covered by that directory's own pattern, as the Go and Rust defaults cover vendor/. A pytest
    argv that names no path or a directory also covers test files under it, which pytest collects
    and runs with the task's code in the process, and the `__init__.py` a commit lacks beside or
    above a committed test file it collects. All of these are covered in a Python project whether
    or not the commit has them, so a task cannot add one. A path that cannot stand as a pattern
    is added to `left_out`."""
    found = ["tests/**"] if any(path.startswith("tests/") for path in paths) else []
    if not looks_python(paths):
        return tuple(found)
    reach = PytestReach(paths, argv)
    found += [f"**/{name}" for name in ("conftest.py", *PYTEST_ONLY_FILES)]
    vendored: set[str] = set()
    for name in SHARED_CONFIG_FILES:
        found.append(name)
        nested = {p for p in paths if p.endswith(f"/{name}")}
        nested |= {f"{d}/{name}" for d in reach.config}
        for path in sorted(nested):
            inside = [part for part in path.split("/")[:-1] if part in VENDORED]
            if inside:
                vendored.add(inside[0])
            elif path in found:
                continue
            elif literal_pattern(path):
                found.append(path)
            elif left_out is not None:
                left_out.append(path)
    if reach.pytest:
        for directory in reach.collected:
            if "tests/**" in found and (directory == "tests" or _under(directory, "tests")):
                continue
            prefix = f"{directory}/" if directory else ""
            if directory and not literal_pattern(directory):
                if left_out is not None:
                    left_out.append(directory)
                continue
            found += [f"{prefix}**/test_*.py", f"{prefix}**/*_test.py"]
        for marker in _missing_markers(paths, reach):
            if literal_pattern(marker):
                found.append(marker)
            elif left_out is not None:
                left_out.append(marker)
    found += PYTHON_LOCKS
    found += [f"**/{name}/**" for name in VENDORED if name in vendored]
    return tuple(dict.fromkeys(found))


GO_MODULE_FILES = ("**/go.mod", "**/go.sum", "**/go.work", "**/go.work.sum", "**/vendor/**")


def go_protected(paths: frozenset[str]) -> tuple[str, ...]:
    """The module files and vendored sources at any depth, and the committed tests the commit has."""
    found = list(GO_MODULE_FILES)
    found += ["**/*_test.go"] if any(path.endswith("_test.go") for path in paths) else []
    found += ["**/testdata/**"] if any("testdata/" in f"/{path}" for path in paths) else []
    return tuple(found)


RUST_MANIFEST_FILES = (
    "**/Cargo.toml",
    "**/Cargo.lock",
    "**/.cargo/**",
    "**/vendor/**",
    "**/build.rs",
)


def rust_protected(paths: frozenset[str], left_out: list[str] | None = None) -> tuple[str, ...]:
    """The manifests, cargo config and vendored sources at any depth, and the tests/ and benches/
    directories that sit beside a Cargo.toml the commit has and hold files, outside vendor/."""
    own = [p for p in paths if "/vendor/" not in f"/{p}"]
    crates = sorted(p.removesuffix("Cargo.toml") for p in own if p.split("/")[-1] == "Cargo.toml")
    found = list(RUST_MANIFEST_FILES)
    for directory in ("tests", "benches"):
        for crate in crates:
            if not any(p.startswith(f"{crate}{directory}/") for p in own):
                continue
            if literal_pattern(f"{crate}{directory}"):
                found.append(f"{crate}{directory}/**")
            elif left_out is not None:
                left_out.append(f"{crate}{directory}")
    return tuple(found)


LOCK_LIMIT = 24 << 20
TYPESCRIPT_PROJECT_FILES = (
    "**/package.json",
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/.npm-cache/**",
    "**/.npmrc",
    "**/tsconfig*.json",
    "**/vitest.config.*",
    "**/vitest.workspace.*",
    "**/vite.config.*",
    "**/jest.config.*",
    "**/.mocharc*",
    "**/babel.config.*",
    "**/.babelrc*",
    "**/.swcrc",
    "**/vitest.setup.*",
)
TEST_DIRECTORIES = (
    "test",
    "tests",
    "__tests__",
    "__snapshots__",
    "__fixtures__",
    "fixtures",
    "testdata",
)
SCRIPT = r"[cm]?[jt]s"
TEST_FILE_FORMS = (
    (re.compile(rf"[^/]+\.((?:test|spec)(?:-d)?\.(?:{SCRIPT}|[jt]sx))"), "*.{0}"),
    (re.compile(rf"[^/]+(-test\.{SCRIPT})"), "*{0}"),
    (re.compile(rf"[^/]+(_test\.{SCRIPT})"), "*{0}"),
    (re.compile(rf"(test-)[^/]+(\.{SCRIPT})"), "{0}*{1}"),
    (re.compile(rf"(test\.{SCRIPT})"), "{0}"),
    (re.compile(r"[^/]+(\.snap(?:shot)?)"), "*{0}"),
)


def typescript_protected(paths: frozenset[str]) -> tuple[str, ...]:
    """The package, lock, cache and tool configuration files at any depth, and the tests the
    commit has outside node_modules: test files by every name vitest and node --test find them
    by, snapshots, and the test, snapshot and fixture directories."""
    own = [p for p in paths if "node_modules" not in p.split("/")]
    found = list(TYPESCRIPT_PROJECT_FILES)
    globs: set[str] = set()
    for name in (p.rsplit("/", 1)[-1] for p in own):
        for form, glob in TEST_FILE_FORMS:
            if hit := form.fullmatch(name):
                globs.add("**/" + glob.format(*hit.groups()))
    found += sorted(globs)
    for directory in TEST_DIRECTORIES:
        if any(directory in p.split("/")[:-1] for p in own):
            found.append(f"**/{directory}/**")
    return tuple(found)


OPS_FILES = (
    "**/*.bats",
    "**/test/**",
    "**/.shellcheckrc",
    "**/.editorconfig",
    "**/actionlint.y*ml",
    "**/zizmor.y*ml",
    ".github/workflows/**",
)


def ops_protected(paths: frozenset[str]) -> tuple[str, ...]:
    """The bats files, the test directories, the shellcheck, shfmt, actionlint and zizmor
    configuration and the workflows, at any depth, and a tests directory the commit has."""
    found = list(OPS_FILES)
    found += ["**/tests/**"] if any("tests" in path.split("/")[:-1] for path in paths) else []
    return tuple(found)


TOFU_FILES = (
    "**/*.tftest.hcl",
    "**/*.tftest.json",
    "**/*.tofutest.hcl",
    "**/*.tofutest.json",
    "**/tests/**",
    "**/override.tf",
    "**/override.tf.json",
    "**/override.tofu",
    "**/override.tofu.json",
    "**/*_override.tf",
    "**/*_override.tf.json",
    "**/*_override.tofu",
    "**/*_override.tofu.json",
    "**/.tflint.hcl",
    "**/.tflint.json",
    "**/.trivy.y*ml",
    "**/trivy.y*ml",
    "**/.trivyignore*",
    "**/.terraform.lock.hcl",
    "**/.tofu-mirror/**",
)


def tofu_protected() -> tuple[str, ...]:
    """The tofu test files, a tests directory, the override files that can replace a resource under
    test, the tflint and trivy configuration and ignore files, the dependency lock and a committed
    provider mirror, at any depth."""
    return TOFU_FILES


LEAN_FILES = (
    "**/*Test.lean",
    "**/*Tests.lean",
    "**/test/**",
    "**/tests/**",
    "**/RelayTest.lean",
    "**/RelayTest/**",
    "**/lakefile.lean",
    "**/lakefile.toml",
    "**/lake-manifest.json",
    "**/lean-toolchain",
)


def lean_protected() -> tuple[str, ...]:
    """The Lean test files (names ending in Test or Tests, and test and tests directories) and the
    lake configuration and toolchain pin, at any depth."""
    return LEAN_FILES


LOCK_PATTERNS = frozenset(
    {*PYTHON_LOCKS} | {f"**/{name}" for name in (*NODE_LOCKS, *GO_LOCKS, *RUST_LOCKS, TOFU_LOCK)}
)
MANIFEST_PATTERNS = frozenset(
    {"pyproject.toml"}
    | {f"**/{name}" for name in (NODE_MANIFEST, "go.mod", "go.work", "Cargo.toml")}
)
DEPENDENCY_PATHS = (
    *PYTHON_LOCKS,
    "pyproject.toml",
    NODE_MANIFEST,
    *NODE_LOCKS,
    "go.mod",
    *GO_LOCKS,
    "go.work",
    "Cargo.toml",
    *RUST_LOCKS,
    TOFU_LOCK,
)


def without_dependency_files(protected: tuple[str, ...]) -> tuple[str, ...]:
    """The protected paths, less the lock files and manifests a task that changes dependencies
    must write, wherever the commit has them."""
    opened = LOCK_PATTERNS | MANIFEST_PATTERNS
    return tuple(
        pattern
        for pattern in protected
        if pattern not in opened and pattern.rsplit("/", 1)[-1] != "pyproject.toml"
    )


def opened_paths(before: tuple[str, ...], after: tuple[str, ...]) -> list[str]:
    """The dependency files at the root that `before` protects and `after` does not."""
    return [
        path
        for path in DEPENDENCY_PATHS
        if any(glob_covers(p, path) for p in before)
        and not any(glob_covers(p, path) for p in after)
    ]


FOREIGN_LOCKS = ("pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")


def typescript_inputs_missing(paths: frozenset[str]) -> list[str]:
    """What the install of the commit's packages needs and the commit lacks: the lockfile."""
    if "package-lock.json" not in paths and "npm-shrinkwrap.json" not in paths:
        return ["a package-lock.json at the root"]
    return []


def _allowed(listed: object, *values: str) -> bool:
    """npm's rule for an os, cpu or libc list: no name on a deny list, and one of `values` among
    the plain names when there are any."""
    if not isinstance(listed, list) or not listed:
        return True
    names = [item for item in listed if isinstance(item, str)]
    plain = [item for item in names if not item.startswith("!")]
    return any(f"!{value}" not in names and (not plain or value in plain) for value in values)


def _on_linux(entry: dict[str, object]) -> bool:
    """Whether npm would install the package on linux with glibc, on x64 or arm64."""
    return (
        _allowed(entry.get("os"), "linux")
        and _allowed(entry.get("cpu"), "x64", "arm64")
        and _allowed(entry.get("libc"), "glibc")
    )


def install_scripts(repo: Path) -> list[str]:
    """The packages the root lockfile lists, that linux installs, whose install script the
    sandbox will not run."""
    raw = tracked_file(repo, "npm-shrinkwrap.json") or tracked_file(repo, "package-lock.json")
    if raw is None or len(raw) > LOCK_LIMIT:
        return []
    try:
        packages = json.loads(raw).get("packages", {})
    except (ValueError, RecursionError, AttributeError):
        return []
    if not isinstance(packages, dict):
        return []
    found = {
        key.rsplit("node_modules/", 1)[-1]
        for key, entry in packages.items()
        if isinstance(entry, dict)
        and entry.get("hasInstallScript") is True
        and "node_modules/" in key
        and _on_linux(entry)
    }
    return sorted(found)


def vendors_crates_io(repo: Path) -> bool:
    """Whether the commit's .cargo/config.toml replaces crates-io with a directory source."""
    for name in (".cargo/config.toml", ".cargo/config"):
        text = tracked_file(repo, name)
        if text is None:
            continue
        try:
            sources = tomllib.loads(text.decode()).get("source", {})
            replacement = sources["crates-io"]["replace-with"]
            return isinstance(sources[replacement]["directory"], str)
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
            return False
    return False


def rust_lock(repo: Path) -> str | None:
    """None when the commit has no Cargo.lock, an empty string when relay can install the crates
    it lists or has none to install, else what stops it."""
    raw = tracked_file(repo, "Cargo.lock")
    if raw is None:
        return None
    try:
        cargo_lock.read(raw)
    except LockError as error:
        return str(error)
    return ""


def inside(spec_path: Path, name: str, what: str, kind: str) -> tuple[Path | None, str | None]:
    """A path inside the spec's directory, reached without a symlink."""
    base = spec_path.parent.resolve(strict=True)
    current = base
    for part in name.split("/"):
        current = current / part
        if current.is_symlink():
            return None, f"{what} {name} passes through the symlink {current.name}"
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None, f"{what} {name} is not a {kind} inside the spec's directory"
    return resolved, None


def held_out_files(spec_path: Path, name: str) -> tuple[dict[str, bytes], list[str], list[str]]:
    """The files of a held-out directory beside the spec, keyed by path under it, with faults and skips."""
    where = f"the held-out directory {name}"
    root, why = inside(spec_path, name, "the held-out directory", "directory")
    if root is None or not root.is_dir():
        return {}, [why or f"{where} is not a directory inside the spec's directory"], []
    found: dict[str, bytes] = {}
    problems: list[str] = []
    skipped: list[str] = []
    total = 0
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                relative = Path(entry.path).relative_to(root).as_posix()
                if entry.name in OS_NOISE:
                    continue
                if entry.name in CACHES or entry.name.endswith(".pyc"):
                    skipped.append(relative)
                    continue
                refusal = _refusal(entry, relative)
                if refusal:
                    problems.append(f"{where} holds {relative}, {refusal}")
                elif entry.is_dir():
                    pending.append(Path(entry.path))
                else:
                    size = entry.stat(follow_symlinks=False).st_size
                    total += size
                    if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                        problems.append(f"{where} holds {relative}, which passes the size limit")
                    elif not problems:
                        found[relative] = Path(entry.path).read_bytes()
    if not found and not problems:
        problems.append(f"{where} holds no files")
    notes = [f"{where} holds {', '.join(skipped)}, which init left out"] if skipped else []
    return dict(sorted(found.items())), problems, notes


def _refusal(entry: os.DirEntry[str], relative: str) -> str | None:
    if entry.is_symlink():
        return "a symlink"
    if entry.name.startswith("."):
        return "a hidden entry; delete it or rename it"
    if looks_secret(entry.name) or _unusable(relative):
        return "which is not a plain name to hold out"
    if entry.is_dir():
        return None
    if not entry.is_file():
        return "which is not a plain file"
    if entry.stat(follow_symlinks=False).st_nlink > 1:
        return "a hard link"
    return None


def _unusable(relative: str) -> bool:
    try:
        _PLAIN.validate_python(relative)
    except ValidationError:
        return True
    return False
