"""The files each ecosystem installs its dependencies from, and the parts of reading them that
the controller and `agentctl init` share. Nothing here touches Docker or the network."""

import json
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any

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


def _tables(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _default_groups(pyproject: bytes | None) -> list[str] | None:
    """The dependency groups uv installs by default: `dev`, else the pyproject's choice. None
    means every group."""
    try:
        tool = tomllib.loads((pyproject or b"").decode("utf-8")).get("tool", {})
        chosen = tool.get("uv", {}).get("default-groups", ["dev"])
    except (
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        RecursionError,
        ValueError,
        AttributeError,
    ):
        return ["dev"]
    if chosen == "all":
        return None
    return [g for g in chosen if isinstance(g, str)] if isinstance(chosen, list) else ["dev"]


def _exported(packages: list[dict[str, Any]], groups: list[str] | None) -> list[dict[str, Any]]:
    """The packages `uv export --no-emit-project` writes: what the root project depends on, in
    its base dependencies and default groups, with no extras of its own."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for package in packages:
        if isinstance(package.get("name"), str):
            by_name.setdefault(package["name"], []).append(package)
    roots = [
        package
        for package in packages
        if isinstance(package.get("source"), dict)
        and any(package["source"].get(kind) == "." for kind in ("editable", "virtual"))
    ]
    pending = [dep for root in roots for dep in _tables(root.get("dependencies"))]
    for root in roots:
        table = root.get("dev-dependencies")
        for group, deps in table.items() if isinstance(table, dict) else []:
            if groups is None or group in groups:
                pending += _tables(deps)
    seen: set[tuple[str, str]] = set()
    reached: list[dict[str, Any]] = []
    while pending:
        dep = pending.pop()
        name = dep.get("name")
        extras = (
            [e for e in dep.get("extra", []) if isinstance(e, str)]
            if isinstance(dep.get("extra", []), list)
            else []
        )
        for package in by_name.get(name, []) if isinstance(name, str) else []:
            for extra in ("", *extras):
                key = (f"{name} {package.get('version')}", extra)
                if key in seen:
                    continue
                seen.add(key)
                if not extra:
                    reached.append(package)
                    pending += _tables(package.get("dependencies"))
                else:
                    optional = package.get("optional-dependencies")
                    if isinstance(optional, dict):
                        pending += _tables(optional.get(extra))
    return reached


def uv_lock(raw: bytes, pyproject: bytes | None = None) -> Unusable:
    """The packages that `uv export` of a uv.lock would install which come from git or have no
    wheel. A file that cannot be read has none: the controller says why when it installs."""
    found = Unusable()
    if len(raw) > MAX_READ:
        return found
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, ValueError):
        return found
    for package in _exported(_tables(data.get("package")), _default_groups(pyproject)):
        name, source = package.get("name"), package.get("source", {})
        if not isinstance(name, str) or not isinstance(source, dict) or not source:
            continue
        if "git" in source:
            found.git.append(name)
        elif source.get("registry") != PYTHON_INDEX:
            found.other.append(name)
        elif not package.get("wheels"):
            found.sdist.append(name)
    return found


def requirements(raw: bytes) -> Unusable:
    """The lines of a requirements.txt that name a git source, when the controller would install
    from it: it has --hash= lines. The controller refuses it whole in that case; a line with no
    wheel cannot be told without the registry."""
    found = Unusable()
    if b"--hash=" not in raw[:MAX_READ]:
        return found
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
