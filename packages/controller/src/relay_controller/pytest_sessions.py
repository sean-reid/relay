"""Which pytest sessions the report plugin loads into, read from a check's argv.

The plugin's variables are set in the environment of the check's own run, so they reach every
pytest the shell starts, unless the argv replaces them. An argv that does is left unjudged.
"""

import os
import re
import shlex
from collections.abc import Sequence

from relay_controller.runners import (
    ASSIGNMENT,
    PLUGIN_VARIABLES,
    PYTHONS,
    _env_offset,
    _pytest_args,
    _skip_nice,
    _skip_timeout,
    clears_variables,
    unwrap,
)

SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
VALUED_SHORT = "cpokmWnr"
INFORMATION = frozenset({"--help", "--version", "--markers"})
PUNCTUATION = re.compile(r"[();&|<>]+")
PYTHON_ISOLATION = re.compile(r"-[A-Za-z]*[IE][A-Za-z]*")


def information(args: Sequence[str]) -> bool:
    """Whether pytest prints information and starts no session for these arguments: `--help`,
    `--version`, `--markers`, or a short cluster holding h or V before a valued option."""
    for word in args:
        if word == "--":
            return False
        if word.startswith("--"):
            if word.partition("=")[0] in INFORMATION:
                return True
        elif word.startswith("-") and len(word) > 1:
            for letter in word[1:]:
                if letter in VALUED_SHORT:
                    break
                if letter in "hV":
                    return True
    return False


def blocks(argv: tuple[str, ...]) -> bool:
    """Whether the argv replaces or ignores the plugin's variables: it sets PYTHONPATH or
    PYTEST_ADDOPTS, clears the environment with `env`, or runs python with -I or -E."""
    script = _words(unwrap(argv))
    words = [*argv, *script]
    if any(ASSIGNMENT.match(word) and word.partition("=")[0] in PLUGIN_VARIABLES for word in words):
        return True
    for at, word in enumerate(words):
        if os.path.basename(word) == "env" and clears_variables(words[at:]):
            return True
        if PYTHONS.fullmatch(os.path.basename(word)):
            for flag in words[at + 1 :]:
                if flag == "-m" or not flag.startswith("-"):
                    break
                if PYTHON_ISOLATION.fullmatch(flag):
                    return True
    return False


def _words(script: str | None) -> list[str]:
    try:
        return shlex.split(script) if script else []
    except ValueError:
        return []


def _commands(script: str) -> tuple[list[list[str]], list[str], bool]:
    """The commands of `script`, the words that joined them, and whether it held anything this
    does not read: a redirect, a substitution, a newline or an unbalanced quote."""
    plain = "\n" not in script and "$(" not in script and "`" not in script
    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [], [], False
    found: list[list[str]] = [[]]
    joins: list[str] = []
    for token in tokens:
        if token in SEPARATORS:
            joins.append(token)
            found.append([])
        elif PUNCTUATION.fullmatch(token):
            plain = False
        else:
            found[-1].append(token)
    return found, joins, plain


def _bare(command: list[str]) -> tuple[str, ...]:
    """The command past leading NAME=VALUE words and `env`, `timeout` and `nice`."""
    rest = list(command)
    for _ in range(6):
        while rest and ASSIGNMENT.match(rest[0]):
            rest.pop(0)
        if not rest:
            break
        name = os.path.basename(rest[0])
        if name == "env":
            rest = rest[_env_offset(tuple(rest)) :]
        elif name == "timeout":
            rest = _skip_timeout(rest)
        elif name == "nice":
            rest = _skip_nice(rest)
        else:
            break
    return tuple(rest)


def _layout(argv: tuple[str, ...]) -> tuple[list[list[str]], list[str], bool]:
    script = unwrap(argv)
    if script is None:
        return [list(argv)], [], True
    return _commands(script)


def pytest_arguments(argv: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The arguments of every pytest the argv starts, as a command in its script."""
    found = []
    for command in _layout(argv)[0]:
        args = _pytest_args(_bare(command))
        if args is not None:
            found.append(args)
    return found


def loads(argv: tuple[str, ...]) -> bool:
    """Whether the plugin loads into at least one session of the argv."""
    return not blocks(argv) and any(not information(args) for args in pytest_arguments(argv))


def single(argv: tuple[str, ...]) -> bool:
    """Whether the argv starts exactly one pytest session as a single command, alone or after
    one `cd DIR &&`, in the plugin's reach: nothing else in it can touch the plugin or the log."""
    if blocks(argv):
        return False
    commands, joins, plain = _layout(argv)
    if not plain or not commands:
        return False
    if len(commands) == 2 and joins == ["&&"]:
        first = commands[0]
        if os.path.basename(first[0] if first else "") != "cd" or len(first) != 2:
            return False
    elif len(commands) != 1:
        return False
    args = _pytest_args(_bare(commands[-1]))
    return args is not None and not information(args)
