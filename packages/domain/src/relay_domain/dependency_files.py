"""The files each ecosystem installs its dependencies from, and the parts of reading them that
the controller and `agentctl init` share. Nothing here touches Docker or the network."""

import json
import re
import tomllib
from dataclasses import dataclass, field

PYTHON_LOCKS = ("uv.lock", "requirements.txt")
PYTHON_READS = ("uv.lock", "pyproject.toml", "requirements.txt")
PYTHON_INDEX = "https://pypi.org/simple"
NODE_MANIFEST = "package.json"
NODE_LOCKS = ("npm-shrinkwrap.json", "package-lock.json")
NODE_OTHER_LOCKS = {
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}
GO_MODULE_READS = ("go.mod", "go.sum", "go.work", "go.work.sum")
GO_LOCKS = ("go.sum", "go.work.sum")
CARGO_CONFIGS = (".cargo/config.toml", ".cargo/config")
RUST_READS = ("Cargo.lock", "Cargo.toml", *CARGO_CONFIGS)
RUST_LOCKS = ("Cargo.lock",)
TOFU_LOCK = ".terraform.lock.hcl"

GIT_PREFIXES = ("git+", "git:", "git@", "github:", "gitlab:", "bitbucket:", "gist:")
GO_MODULE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)*"
)
MAX_READ = 24 << 20


def is_git_source(value: str) -> bool:
    return value.lower().startswith(GIT_PREFIXES)


@dataclass
class Unusable:
    """The packages of one lock that relay refuses to install, by what is wrong with them."""

    git: list[str] = field(default_factory=list)
    sdist: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.git or self.sdist or self.other)


def uv_lock(raw: bytes) -> Unusable:
    """The packages of a uv.lock that come from git or have no wheel. A file that cannot be read
    has none: the controller says why when it installs."""
    found = Unusable()
    if len(raw) > MAX_READ:
        return found
    try:
        packages = tomllib.loads(raw.decode("utf-8")).get("package", [])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, ValueError):
        return found
    for package in packages if isinstance(packages, list) else []:
        if not isinstance(package, dict):
            continue
        name, source = package.get("name"), package.get("source", {})
        if not isinstance(name, str) or not isinstance(source, dict):
            continue
        if not source or set(source) <= {"virtual", "editable"}:
            continue
        if "git" in source:
            found.git.append(name)
        elif source.get("registry") != PYTHON_INDEX:
            found.other.append(name)
        elif not package.get("wheels"):
            found.sdist.append(name)
    return found


def requirements(raw: bytes) -> Unusable:
    """The lines of a requirements.txt that name a git source."""
    found = Unusable()
    for line in raw[:MAX_READ].decode("utf-8", errors="replace").splitlines():
        text = line.split(" #")[0].strip()
        if text and not text.startswith(("#", "-")) and ("git+" in text or "git@" in text):
            found.git.append(re.split(r"[\s=@;<>~!\[]", text, maxsplit=1)[0] or text[:60])
    return found


def npm_lock(raw: bytes) -> Unusable:
    """The packages of a package-lock.json or npm-shrinkwrap.json that come from git, or from
    anything but the registry's https."""
    found = Unusable()
    if len(raw) > MAX_READ:
        return found
    try:
        packages = json.loads(raw).get("packages", {})
    except (ValueError, RecursionError, AttributeError):
        return found
    for key, entry in packages.items() if isinstance(packages, dict) else []:
        resolved = entry.get("resolved") if isinstance(entry, dict) else None
        if not isinstance(resolved, str) or not key or entry.get("link") is True:
            continue
        name = entry.get("name") if isinstance(entry.get("name"), str) else key
        label = name.rsplit("node_modules/", 1)[-1]
        if is_git_source(resolved):
            found.git.append(label)
        elif not resolved.startswith("https://"):
            found.other.append(label)
    return found


def go_module_file(raw: bytes) -> list[str]:
    """The module paths a go.mod requires or replaces with, that the public module proxy does not
    serve, and the replacements by a directory outside the repository."""
    paths: list[str] = []
    block = ""
    for line in raw[:MAX_READ].decode("utf-8", errors="replace").splitlines():
        words = line.split("//")[0].split()
        if not words:
            continue
        if block and words[0] == ")":
            block = ""
            continue
        if not block and words[0] in ("require", "replace") and words[1:2] == ["("]:
            block = words[0]
            continue
        verb, rest = (block, words) if block else (words[0], words[1:])
        if verb == "require" and rest:
            paths.append(rest[0])
        elif verb == "replace" and "=>" in rest:
            target = rest[rest.index("=>") + 1 :]
            if target and not target[0].startswith("./"):
                paths.append(target[0])
    return sorted({p for p in paths if p.startswith(("../", "/")) or not GO_MODULE.fullmatch(p)})
