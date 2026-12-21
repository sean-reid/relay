"""The toolchain version a repository pins, read from the commit and held against the sandbox."""

import json
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from relay_cli.init_files import tracked_file
from relay_cli.init_spec import HandoffSpec, TaskSpec, task_environment
from relay_domain.environments import (
    GO,
    GO_VERSION,
    LEAN,
    LEAN_CORE,
    LEAN_CORE_VERSION,
    LEAN_VERSION,
    NODE,
    NODE_BROWSER,
    NODE_VERSION,
    PYTHON_VERSION,
    RUST,
    RUST_VERSION,
    SHELL,
)

Version = tuple[int, int, int]
ZERO: Version = (0, 0, 0)
FOREVER: Version = (10**9, 0, 0)
CHANNELS = ("stable", "beta", "nightly")
GO_NUMBER = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?((?:rc|beta)\d+)?")
RUST_NUMBER = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
UNKNOWN_PATCH = 10**6
PYTHON_PROGRAMS = ("python", "python3", "pytest", "py.test")
COMPARATOR = re.compile(r"(>=|<=|>|<|=|\^|~)?(.*)")
OPERATOR_GAP = re.compile(r"(>=|<=|>|<|=|\^|~)\s+")
HYPHEN_RANGE = re.compile(r"\s*(\S+)\s+-\s+(\S+)\s*")
SPECIFIER = re.compile(r"(===|==|!=|~=|>=|<=|>|<)\s*(\S+)")


class UnreadablePinError(ValueError):
    """A pin file that exists but states nothing relay can compare."""


class IndeterminatePinError(UnreadablePinError):
    """A pin the sandbox's stated version does not decide."""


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
    found, have = RUST_NUMBER.fullmatch(word), RUST_NUMBER.fullmatch(sandbox)
    if found is None or have is None:
        raise UnreadablePinError(f"{pinned} is not a channel or a version")
    return _triple(found) <= _triple(have)


def _triple(found: re.Match[str]) -> tuple[int, int, int]:
    """The version a match holds; a Go release candidate sorts before its release."""
    patch = int(found[3]) if found[3] else (-1 if found.re is GO_NUMBER and found[4] else 0)
    return int(found[1]), int(found[2]), patch


def go_pin(text: str) -> str | None:
    """The `go` line of a `go.mod`, followed by `toolchain` and its version when it has that line."""
    lines = [line.split("//")[0].split() for line in text.splitlines()]
    versions = [words[1] for words in lines if len(words) == 2 and words[0] == "go"]
    if not versions:
        raise UnreadablePinError("there is no go line")
    chosen = [
        words[1].removeprefix("go")
        for words in lines
        if len(words) == 2 and words[0] == "toolchain" and words[1] not in ("default", "local")
    ]
    return f"{versions[0]} toolchain {chosen[0]}" if chosen else versions[0]


def go_admits(pinned: str, sandbox: str) -> bool:
    """The go line and any toolchain line are at most the sandbox's Go; a newer one is downloaded."""
    have = GO_NUMBER.fullmatch(sandbox)
    versions = [word for word in pinned.split() if word != "toolchain"]
    if have is None:
        raise UnreadablePinError(f"{sandbox} is not a Go version")
    for word in versions:
        found = GO_NUMBER.fullmatch(word)
        if found is None:
            raise UnreadablePinError(f"{word} is not a Go version")
        if _triple(found) > _triple(have):
            return False
    return True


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
    """Whether the semver range includes the sandbox's Node."""
    have = _low(_partial(sandbox))
    return any(low <= have < high for low, high in map(_alternative, pinned.split("||")))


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
        raise UnreadablePinError(f"{text.strip()!r} is not a version specifier")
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
    """Whether the specifier set admits every patch release of the sandbox's Python, none of
    them, or neither (a clause that depends on the patch the image does not state)."""
    known = _release(sandbox)
    answers = {
        all(_clause(clause, [*known, patch]) for clause in pinned.split(","))
        for patch in (0, UNKNOWN_PATCH)
    }
    if len(answers) > 1:
        raise IndeterminatePinError(f"it depends on the patch release of Python {sandbox}")
    return answers.pop()


@dataclass(frozen=True)
class Rule:
    tool: str
    files: tuple[str, ...]
    pin: Callable[[str], str | None]
    admits: Callable[[str, str], bool]
    sandboxes: Mapping[str, str]
    refuses: bool


def _family(environment: str) -> str:
    return environment.partition("@")[0]


RULES = {
    _family(LEAN): Rule(
        "Lean",
        ("lean-toolchain",),
        lean_pin,
        lean_admits,
        {LEAN: LEAN_VERSION, LEAN_CORE: LEAN_CORE_VERSION},
        True,
    ),
    _family(RUST): Rule(
        "Rust",
        ("rust-toolchain", "rust-toolchain.toml"),
        rust_pin,
        rust_admits,
        {RUST: RUST_VERSION},
        True,
    ),
    _family(GO): Rule("Go", ("go.mod",), go_pin, go_admits, {GO: GO_VERSION}, True),
    _family(NODE): Rule(
        "Node",
        ("package.json",),
        node_pin,
        node_admits,
        {NODE: NODE_VERSION, NODE_BROWSER: NODE_VERSION},
        False,
    ),
    _family(SHELL): Rule(
        "Python", ("pyproject.toml",), python_pin, python_admits, {SHELL: PYTHON_VERSION}, False
    ),
}


def _elsewhere(rule: Rule, environment: str, pinned: str) -> str:
    """The other environments of the family whose version the pin admits, as a sentence tail."""
    found = [
        f"{name} has {rule.tool} {version}"
        for name, version in rule.sandboxes.items()
        if name != environment and rule.admits(pinned, version)
    ]
    return f"; {', '.join(found)}" if found else ""


def runs_python(spec: HandoffSpec, task: TaskSpec) -> bool:
    """Whether a check the task names runs python or pytest."""
    named = set(task.checks)
    for check in spec.checks:
        if check.id in named:
            words = " ".join(check.argv).split()
            if any(word.rsplit("/", 1)[-1] in PYTHON_PROGRAMS for word in words):
                return True
    return False


def pin_findings(repo: Path, spec: HandoffSpec) -> tuple[list[str], list[str]]:
    """Refusals and warnings for each environment a task runs in whose pin the commit sets.

    Lean, Rust and Go refuse, since the sandbox has no network to fetch another toolchain; Node
    and Python warn, since neither enforces the pin. A task in shell@project is held to its
    Python pin only when one of its checks runs python or pytest."""
    tasks: dict[str, list[str]] = {}
    for task in spec.tasks:
        environment = task_environment(task)
        if environment == SHELL and not runs_python(spec, task):
            continue
        tasks.setdefault(environment, []).append(task.id)
    problems: list[str] = []
    warnings: list[str] = []
    for environment, ids in tasks.items():
        rule = RULES.get(_family(environment))
        if rule is None or environment not in rule.sandboxes:
            continue
        sandbox = rule.sandboxes[environment]
        who = f"{'tasks' if len(ids) > 1 else 'task'} {', '.join(ids)}"
        for name in rule.files:
            raw = tracked_file(repo, name)
            if raw is None:
                continue
            pinned = None
            try:
                pinned = rule.pin(raw.decode())
                if pinned is not None and not rule.admits(pinned, sandbox):
                    found = (
                        f"{who}: {name} pins {rule.tool} {pinned}, but {environment} "
                        f"has {rule.tool} {sandbox}{_elsewhere(rule, environment, pinned)}"
                    )
                    if rule.refuses:
                        problems.append(found)
                    else:
                        warnings.append(f"{found}, and the build may fail")
            except IndeterminatePinError as error:
                warnings.append(
                    f"{who}: {name} pins {rule.tool} {pinned}, which {environment} does not "
                    f"settle ({error}), so it was not checked"
                )
            except (UnreadablePinError, UnicodeDecodeError) as error:
                warnings.append(
                    f"{who}: {name} could not be read as a {rule.tool} pin ({error}), "
                    f"so {environment} was not checked against it"
                )
            break
    return problems, warnings
