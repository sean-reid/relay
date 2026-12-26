"""Which test runner a check starts, read from its environment and argv."""

import contextlib
import os
import re
import shlex
from dataclasses import dataclass
from enum import StrEnum

from relay_domain.acceptance import CheckDefinition
from relay_domain.environments import GO, NODE_BROWSER, NODE_ENVIRONMENTS, RUST

JS_RUNNER_PROGRAMS = ("npm", "pnpm", "yarn")
JS_TEST_PROGRAMS = ("vitest", "jest", "mocha", "playwright")
JS_TEST_SCRIPT = re.compile(r"test(?::.*)?")
PYTEST_PROGRAMS = ("pytest", "py.test")
PYTHONS = re.compile(r"python[0-9.]*")
SHELLS = ("sh", "bash", "dash", "zsh")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
VITEST_COMMANDS = ("bench", "init", "list", "related", "typecheck", "dev", "watch")


class Runner(StrEnum):
    PYTEST = "pytest"
    GO = "go"
    CARGO = "cargo"
    NODE_TEST = "node-test"
    VITEST = "vitest"
    PLAYWRIGHT = "playwright"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Invocation:
    """The runner a check starts and the arguments it gives that runner."""

    runner: Runner
    args: tuple[str, ...] = ()


UNKNOWN = Invocation(Runner.UNKNOWN)


def _pytest_starts(argv: tuple[str, ...]) -> list[int | None]:
    """For each suffix of `argv`, the index where the arguments of the pytest it starts begin,
    or None when it starts none. One pass from the right, so the cost is linear."""
    size = len(argv)
    modules = {f"-m{name}" for name in PYTEST_PROGRAMS}
    starts: list[int | None] = [None] * (size + 1)
    first: list[int | None] = [None] * (size + 2)
    single: list[int | None] = [None] * (size + 2)
    pair: list[int | None] = [None] * (size + 2)
    dash: list[int | None] = [None] * (size + 2)
    for at in range(size - 1, -1, -1):
        word = argv[at]
        program = os.path.basename(word)
        single[at] = at + 1 if word in modules else single[at + 1]
        is_pair = word == "-m" and at + 1 < size and argv[at + 1] in PYTEST_PROGRAMS
        pair[at] = at + 2 if is_pair else pair[at + 1]
        dash[at] = at + 1 if word == "--" else dash[at + 1]
        if program in PYTEST_PROGRAMS:
            starts[at] = at + 1
        elif PYTHONS.fullmatch(program):
            starts[at] = single[at + 1] if single[at + 1] is not None else pair[at + 1]
        elif program in ("uv", "uvx"):
            after = dash[at + 1]
            starts[at] = starts[after] if after is not None else first[at + 1]
        first[at] = starts[at] if starts[at] is not None else first[at + 1]
    return starts


def _env_offset(argv: tuple[str, ...]) -> int:
    """Where the command starts after `env` and its NAME=VALUE words, or 0 when `argv` is not an
    `env` command."""
    if not argv or os.path.basename(argv[0]) != "env":
        return 0
    at = 1
    while at < len(argv) and (ASSIGNMENT.match(argv[at]) or argv[at].startswith("-")):
        at += 2 if argv[at] in ENV_VALUED else 1
    return at


def _pytest_args(argv: tuple[str, ...]) -> tuple[str, ...] | None:
    """What follows pytest on a command line that starts it, or None."""
    offset = _env_offset(argv)
    rest = argv[offset:]
    start = _pytest_starts(rest)[0] if rest else None
    return None if start is None else argv[offset + start :]


SHELL_FLAG = re.compile(r"-[A-Za-z]*c")
UV_VALUED = frozenset({"--directory", "--project", "--chdir", "--with", "--extra", "--group"})
UV_PYTHON = frozenset({"--python", "-p"})
ENV_VALUED = frozenset({"-C", "-u", "-S", "--chdir", "--unset", "--split-string"})
TIMEOUT_VALUED = frozenset({"-k", "-s", "--kill-after", "--signal"})


def _skip_timeout(rest: list[str]) -> list[str]:
    at = 1
    while at < len(rest) and rest[at].startswith("-"):
        at += 2 if rest[at] in TIMEOUT_VALUED else 1
    return rest[at + 1 :]


def _skip_nice(rest: list[str]) -> list[str]:
    at = 1
    while at < len(rest) and rest[at].startswith("-"):
        at += 2 if rest[at] in ("-n", "--adjustment") else 1
    return rest[at:]


def _skip_uv(rest: list[str]) -> list[str] | None:
    if rest[1:2] != ["run"]:
        return None
    at = 2
    while at < len(rest) and rest[at].startswith("-"):
        at += 2 if rest[at] in UV_VALUED | UV_PYTHON else 1
    return rest[at:]


ENV_CLEARING = frozenset({"-i", "--ignore-environment", "-"})
PLUGIN_VARIABLES = ("PYTHONPATH", "PYTEST_ADDOPTS", "RELAY_PYTEST_NONCE")


def clears_variables(words: list[str]) -> bool:
    """Whether `words` start `env` with an option that removes the plugin's variables."""
    if not words or os.path.basename(words[0]) != "env":
        return False
    at = 1
    while at < len(words) and (ASSIGNMENT.match(words[at]) or words[at].startswith("-")):
        word = words[at]
        if word in ENV_CLEARING:
            return True
        if (
            word in ("-u", "--unset")
            and words[at + 1 : at + 2]
            and words[at + 1] in PLUGIN_VARIABLES
        ):
            return True
        if word.startswith("--unset=") and word.partition("=")[2] in PLUGIN_VARIABLES:
            return True
        at += 2 if word in ENV_VALUED else 1
    return False


def unwrap(argv: tuple[str, ...]) -> tuple[str, bool] | None:
    """The script a shell runs with a `-c` flag (`-lc`, `-ec` too), found through `env`,
    `timeout`, `nice` and `uv run`, and whether an `env` on the way removes the plugin's
    variables; None when `argv` starts no such shell."""
    rest = list(argv)
    cleared = False
    for _ in range(6):
        if not rest:
            return None
        name = os.path.basename(rest[0])
        if name in SHELLS:
            for at in range(1, len(rest) - 1):
                if SHELL_FLAG.fullmatch(rest[at]):
                    return rest[at + 1], cleared
            return None
        if name == "env":
            cleared |= clears_variables(rest)
            rest = rest[_env_offset(tuple(rest)) :]
        elif name == "timeout":
            rest = _skip_timeout(rest)
        elif name == "nice":
            rest = _skip_nice(rest)
        elif name == "uv":
            skipped = _skip_uv(rest)
            if skipped is None:
                return None
            rest = skipped
        else:
            return None
    return None


def shell_script(argv: tuple[str, ...]) -> list[str] | None:
    """The words of the script `unwrap` finds; None when there is none or it cannot be split."""
    found = unwrap(argv)
    if found is None:
        return None
    try:
        return shlex.split(found[0])
    except ValueError:
        return None


def is_pytest(argv: tuple[str, ...]) -> bool:
    """Whether the program is pytest: directly, as `python -m pytest`, under `uv run`, or in the
    script of a shell run with `-c`, also behind `env`, `timeout`, `nice` and `uv run`."""
    if _pytest_args(argv) is not None:
        return True
    words = shell_script(argv)
    return words is not None and any(
        start is not None for start in _pytest_starts(tuple(words))[:-1]
    )


def _command_programs(words: list[str]) -> list[str]:
    """The basename of the program a command starts, past NAME=VALUE words and through `env`."""
    rest = list(words)
    while rest and (ASSIGNMENT.match(rest[0]) or rest[0].startswith("-")):
        rest.pop(0)
    if not rest:
        return []
    if os.path.basename(rest[0]) == "env":
        return [os.path.basename(rest[0]), *_command_programs(rest[1:])]
    return [os.path.basename(rest[0])]


def _programs(argv: tuple[str, ...]) -> list[str]:
    """The programs in command position: argv[0], what `env` runs, and the first word of each
    command in an `sh -c` script. An argument is never a command."""
    found = _command_programs(list(argv))
    if argv and os.path.basename(argv[0]) in SHELLS and "-c" in argv:
        try:
            lexer = shlex.shlex(argv[argv.index("-c") + 1], posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except (IndexError, ValueError):
            return found
        command: list[str] = []
        for token in [*tokens, ";"]:
            if token in SEPARATORS:
                found += _command_programs(command)
                command = []
            else:
                command.append(token)
    return found


def is_cargo(definition: CheckDefinition) -> bool:
    """Whether the check is cargo's, whose "0 passed; 3 failed" lines only look like pytest's.

    A check pytest runs never is. Every other check in the Rust environment is; elsewhere cargo
    must be in command position, as the program, after `env`, or at the start of a command in an
    `sh -c` script.
    """
    if is_pytest(definition.argv):
        return False
    if definition.environment == RUST:
        return True
    return "cargo" in _programs(definition.argv)


def _words(argv: tuple[str, ...]) -> list[str]:
    """Every word of the command line, and of the script of an `sh -c`."""
    words = list(argv)
    if argv and os.path.basename(argv[0]) in SHELLS and "-c" in argv:
        with contextlib.suppress(IndexError, ValueError):
            words += shlex.split(argv[argv.index("-c") + 1])
    return [os.path.basename(word) for word in words]


def is_js_test_run(definition: CheckDefinition) -> bool:
    """Whether the check runs vitest, jest, mocha or node --test in the Node environment, directly
    or through an npm test script. A type check or a linter there reads as any other command."""
    if definition.environment not in NODE_ENVIRONMENTS or is_pytest(definition.argv):
        return False
    words = _words(definition.argv)
    if any(runner in words for runner in JS_TEST_PROGRAMS) or (
        "node" in words and "--test" in words
    ):
        return True
    return any(word in JS_RUNNER_PROGRAMS for word in words) and any(
        JS_TEST_SCRIPT.fullmatch(word) for word in words
    )


def _go(argv: tuple[str, ...]) -> Invocation:
    args = argv[2:]
    if len(argv) < 2 or argv[1] != "test" or any(a.split("=")[0] == "-json" for a in args):
        return UNKNOWN
    return Invocation(Runner.GO, args)


def _cargo(argv: tuple[str, ...]) -> Invocation:
    rest = argv[1:]
    if rest and rest[0].startswith("+"):
        rest = rest[1:]
    if not rest or rest[0] != "test":
        return UNKNOWN
    return Invocation(Runner.CARGO, rest[1:])


def _vitest(args: tuple[str, ...]) -> Invocation:
    if args and args[0] == "run":
        args = args[1:]
    elif args and args[0] in VITEST_COMMANDS:
        return UNKNOWN
    return Invocation(Runner.VITEST, args)


def _playwright(args: tuple[str, ...]) -> Invocation:
    return Invocation(Runner.PLAYWRIGHT, args[1:]) if args[:1] == ("test",) else UNKNOWN


def _npx(argv: tuple[str, ...], browser: bool) -> Invocation:
    rest = argv[1:]
    for at, token in enumerate(rest):
        if not token.startswith("-"):
            if token == "vitest":
                return _vitest(rest[at + 1 :])
            return _playwright(rest[at + 1 :]) if token == "playwright" and browser else UNKNOWN
    return UNKNOWN


def invocation(definition: CheckDefinition) -> Invocation:
    """The runner the check starts, and its arguments. `npm test`, `npm run`, `sh -c`,
    `go test -json`, `cargo nextest` and `python -m unittest` are unknown."""
    argv = definition.argv
    if not argv:
        return UNKNOWN
    program = os.path.basename(argv[0])
    if (args := _pytest_args(argv)) is not None:
        return Invocation(Runner.PYTEST, args)
    if definition.environment == GO and program == "go":
        return _go(argv)
    if definition.environment == RUST and program == "cargo":
        return _cargo(argv)
    if definition.environment in NODE_ENVIRONMENTS:
        if program == "vitest":
            return _vitest(argv[1:])
        if program == "playwright" and definition.environment == NODE_BROWSER:
            return _playwright(argv[1:])
        if program == "npx":
            return _npx(argv, definition.environment == NODE_BROWSER)
        if program == "node" and "--test" in argv[1:]:
            return Invocation(Runner.NODE_TEST, tuple(a for a in argv[1:] if a != "--test"))
    return UNKNOWN


def recognise(definition: CheckDefinition) -> Runner:
    return invocation(definition).runner


def reporting(definition: CheckDefinition) -> tuple[str, ...]:
    """The argv of a direct pytest or `go test` run with `-v` added, which makes the log name each
    test and its result, and for pytest `--continue-on-collection-errors`, so a file that does not
    import does not stop the others. Any other argv, and a verbosity the argv sets itself, stays."""
    argv = definition.argv
    call = invocation(definition)
    if call.runner is Runner.PYTEST:
        added = ["--continue-on-collection-errors"]
        if not any(a in ("-q", "-qq", "--quiet", "-v", "-vv", "--verbose") for a in call.args):
            added.append("-v")
        at = len(argv) - len(call.args)
        return (*argv[:at], *added, *argv[at:])
    if call.runner is Runner.GO and "-v" not in call.args and "-args" not in call.args:
        return (*argv[:2], "-v", *argv[2:])
    return argv
