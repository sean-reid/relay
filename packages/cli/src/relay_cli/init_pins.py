"""The toolchain version a repository pins, read from the commit and held against the sandbox."""

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from relay_cli.init_files import tracked_file
from relay_cli.init_spec import HandoffSpec, task_environment
from relay_domain.environments import GO, LEAN, NODE, PYTHON_VERSION, RUST, SHELL

Version = tuple[int, int, int]
ZERO: Version = (0, 0, 0)
FOREVER: Version = (10**9, 0, 0)
CHANNELS = ("stable", "beta", "nightly")
GO_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.\d+)?(?:(?:rc|beta)\d+)?")
RUST_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.\d+)?")
COMPARATOR = re.compile(r"(>=|<=|>|<|=|\^|~)?(.*)")
OPERATOR_GAP = re.compile(r"(>=|<=|>|<|=|\^|~)\s+")
HYPHEN_RANGE = re.compile(r"\s*(\S+)\s+-\s+(\S+)\s*")
SPECIFIER = re.compile(r"(===|==|!=|~=|>=|<=|>|<)\s*(\S+)")


class UnreadablePinError(ValueError):
    """A pin file that exists but states nothing relay can compare."""


def lean_pin(text: str) -> str | None:
    """The version of a `lean-toolchain`: `leanprover/lean4:v4.36.0` is `4.36.0`."""
    lines = text.strip().splitlines()
    if not lines:
        raise UnreadablePinError("the file is empty")
    return lines[0].strip().rpartition(":")[2].removeprefix("v")


def lean_admits(pinned: str, sandbox: str) -> bool:
    return pinned == sandbox


def rust_pin(text: str) -> str | None:
    """The channel of a `rust-toolchain` or `rust-toolchain.toml`."""
    if re.search(r"^\s*\[", text, re.MULTILINE):
        try:
            table = tomllib.loads(text).get("toolchain", {})
        except tomllib.TOMLDecodeError as error:
            raise UnreadablePinError(str(error)) from error
        channel = table.get("channel") if isinstance(table, dict) else None
        if not isinstance(channel, str) or not channel.strip():
            raise UnreadablePinError("the toolchain table has no channel")
        return channel.strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    lines = [line for line in lines if not line.startswith("#")]
    if not lines:
        raise UnreadablePinError("the file is empty")
    return lines[0]


def rust_admits(pinned: str, sandbox: str) -> bool:
    """A version at most the sandbox's, or `stable`; `beta` and `nightly` are ahead of it."""
    word = pinned.split("-")[0]
    if word == "stable":
        return True
    if word in CHANNELS:
        return False
    found, have = RUST_VERSION.fullmatch(word), RUST_VERSION.fullmatch(sandbox)
    if found is None or have is None:
        raise UnreadablePinError(f"{pinned} is not a channel or a version")
    return (int(found[1]), int(found[2])) <= (int(have[1]), int(have[2]))


def go_pin(text: str) -> str | None:
    """The version on the `go` line of a `go.mod`."""
    for line in text.splitlines():
        words = line.split("//")[0].split()
        if len(words) == 2 and words[0] == "go":
            return words[1]
    raise UnreadablePinError("there is no go line")


def go_admits(pinned: str, sandbox: str) -> bool:
    """The minor version is at most the sandbox's."""
    found, have = GO_VERSION.fullmatch(pinned), GO_VERSION.fullmatch(sandbox)
    if found is None or have is None:
        raise UnreadablePinError(f"{pinned} is not a Go version")
    return (int(found[1]), int(found[2])) <= (int(have[1]), int(have[2]))


def node_pin(text: str) -> str | None:
    """`engines.node` of a `package.json`, or None when it has none."""
    try:
        data = json.loads(text)
    except ValueError as error:
        raise UnreadablePinError(str(error)) from error
    engines = data.get("engines") if isinstance(data, dict) else None
    found = engines.get("node") if isinstance(engines, dict) else None
    if found is not None and not isinstance(found, str):
        raise UnreadablePinError("engines.node is not a string")
    return found


def _partial(text: str) -> list[int]:
    """The numbers of a partial version up to its first wildcard: `1.x` is `[1]`."""
    parts = text.strip().lstrip("vV=").split("-")[0].split("+")[0].split(".")
    numbers: list[int] = []
    wild = False
    for part in parts:
        if part in ("x", "X", "*"):
            wild = True
        elif part.isdigit() and not wild and len(numbers) < 3:
            numbers.append(int(part))
        else:
            raise UnreadablePinError(f"{text!r} is not a version")
    return numbers


def _low(numbers: list[int]) -> Version:
    padded = [*numbers, 0, 0, 0][:3]
    return (padded[0], padded[1], padded[2])


def _next(numbers: list[int]) -> Version:
    if not numbers:
        return FOREVER
    return _low([*numbers[:-1], numbers[-1] + 1])


def _caret(numbers: list[int]) -> tuple[Version, Version]:
    for index, number in enumerate(numbers):
        if number > 0:
            return _low(numbers), _next(numbers[: index + 1])
    return _low(numbers), _next(numbers)


def _comparator(text: str) -> tuple[Version, Version]:
    match = COMPARATOR.fullmatch(text)
    assert match is not None
    operator, numbers = match[1] or "", _partial(match[2])
    if operator == ">=":
        return _low(numbers), FOREVER
    if operator == ">":
        return _next(numbers), FOREVER
    if operator == "<":
        return ZERO, _low(numbers)
    if operator == "<=":
        return ZERO, _next(numbers)
    if operator == "^":
        return _caret(numbers)
    if operator == "~":
        return _low(numbers), _next(numbers[:2])
    return _low(numbers), _next(numbers)


def _alternative(text: str) -> tuple[Version, Version]:
    """The versions one `||` branch of a semver range admits, as a half-open span."""
    hyphen = HYPHEN_RANGE.fullmatch(text)
    if hyphen:
        return _low(_partial(hyphen[1])), _next(_partial(hyphen[2]))
    low, high = ZERO, FOREVER
    for token in OPERATOR_GAP.sub(r"\1", text).split():
        span = _comparator(token)
        low, high = max(low, span[0]), min(high, span[1])
    return low, high


def node_admits(pinned: str, sandbox: str) -> bool:
    """Whether the semver range includes some version of the sandbox's major."""
    major = int(sandbox)
    for branch in pinned.split("||"):
        low, high = _alternative(branch)
        if max(low, (major, 0, 0)) < min(high, (major + 1, 0, 0)):
            return True
    return False


def python_pin(text: str) -> str | None:
    """`requires-python` of a `pyproject.toml`, or None when it has none."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise UnreadablePinError(str(error)) from error
    project = data.get("project")
    found = project.get("requires-python") if isinstance(project, dict) else None
    if found is not None and not isinstance(found, str):
        raise UnreadablePinError("requires-python is not a string")
    return found


def _release(text: str) -> list[int]:
    if not re.fullmatch(r"\d+(\.\d+)*", text):
        raise UnreadablePinError(f"{text!r} is not a version")
    return [int(part) for part in text.split(".")]


def _compare(left: list[int], right: list[int]) -> int:
    size = max(len(left), len(right))
    first, second = [*left, *[0] * size][:size], [*right, *[0] * size][:size]
    return (first > second) - (first < second)


def _clause(text: str, have: list[int]) -> bool:
    match = SPECIFIER.fullmatch(text.strip())
    if match is None:
        raise UnreadablePinError(f"{text.strip()!r} is not a version specifier")
    operator, wanted = match[1], match[2]
    if operator == "===":
        return wanted == ".".join(map(str, have))
    if wanted.endswith(".*"):
        if operator not in ("==", "!="):
            raise UnreadablePinError(f"{text.strip()!r} is not a version specifier")
        prefix = _release(wanted[:-2])
        same = _compare(have[: len(prefix)], prefix) == 0
        return same == (operator == "==")
    target = _release(wanted)
    order = _compare(have, target)
    if operator == "~=":
        if len(target) < 2:
            raise UnreadablePinError(f"{text.strip()!r} is not a version specifier")
        return order >= 0 and _compare(have[: len(target) - 1], target[:-1]) == 0
    return {
        "==": order == 0,
        "!=": order != 0,
        ">=": order >= 0,
        "<=": order <= 0,
        ">": order > 0,
        "<": order < 0,
    }[operator]


def python_admits(pinned: str, sandbox: str) -> bool:
    """Whether every clause of the specifier set admits the sandbox's Python."""
    have = _release(sandbox)
    return all(_clause(clause, have) for clause in pinned.split(","))


@dataclass(frozen=True)
class Rule:
    tool: str
    files: tuple[str, ...]
    pin: Callable[[str], str | None]
    admits: Callable[[str, str], bool]


def _family(environment: str) -> str:
    return environment.partition("@")[0]


RULES = {
    _family(LEAN): Rule("Lean", ("lean-toolchain",), lean_pin, lean_admits),
    _family(RUST): Rule("Rust", ("rust-toolchain", "rust-toolchain.toml"), rust_pin, rust_admits),
    _family(GO): Rule("Go", ("go.mod",), go_pin, go_admits),
    _family(NODE): Rule("Node", ("package.json",), node_pin, node_admits),
    _family(SHELL): Rule("Python", ("pyproject.toml",), python_pin, python_admits),
}


def sandbox_version(environment: str) -> str:
    return PYTHON_VERSION if environment == SHELL else environment.partition("@")[2]


def pin_findings(repo: Path, spec: HandoffSpec) -> tuple[list[str], list[str]]:
    """Refusals and warnings for each environment a task runs in whose pin the commit sets."""
    tasks: dict[str, list[str]] = {}
    for task in spec.tasks:
        tasks.setdefault(task_environment(task), []).append(task.id)
    problems: list[str] = []
    warnings: list[str] = []
    for environment, ids in tasks.items():
        rule = RULES.get(_family(environment))
        if rule is None:
            continue
        who = f"{'tasks' if len(ids) > 1 else 'task'} {', '.join(ids)}"
        sandbox = sandbox_version(environment)
        for name in rule.files:
            raw = tracked_file(repo, name)
            if raw is None:
                continue
            try:
                pinned = rule.pin(raw.decode())
                if pinned is not None and not rule.admits(pinned, sandbox):
                    problems.append(
                        f"{who}: {name} pins {rule.tool} {pinned}, but {environment} "
                        f"has {rule.tool} {sandbox}"
                    )
            except (UnreadablePinError, UnicodeDecodeError) as error:
                warnings.append(
                    f"{who}: {name} could not be read as a {rule.tool} pin ({error}), "
                    f"so {environment} was not checked against it"
                )
            break
    return problems, warnings
