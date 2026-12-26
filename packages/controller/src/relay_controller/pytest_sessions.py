"""The pytest sessions a check's argv starts, and whether the report plugin reaches all of them.

The plugin's variables are set in the environment of the check's own run, so they reach every
pytest the shell starts, unless a command clears them or the command is not one this reads.
"""

import os
import re
import shlex
from dataclasses import dataclass

from relay_controller.runners import (
    ASSIGNMENT,
    PLUGIN_VARIABLES,
    _pytest_args,
    clears_variables,
    unwrap,
)

SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
HARMLESS = frozenset(
    {
        "cd", "pushd", "popd", "echo", "printf", "true", "false", ":", "pwd", "ls", "cat", "mkdir",
        "rm", "cp", "mv", "touch", "test", "[", "tee", "head", "tail", "grep", "sort", "wc", "sleep",
    }
)  # fmt: skip
VALUED_SHORT = "cpokmWnr"
LONG_INFORMATION = (("--help", 4), ("--version", 6), ("--markers", 7))
PUNCTUATION = re.compile(r"[();&|<>]+")
SUBSTITUTION = ("$(", "`")


@dataclass(frozen=True)
class Sessions:
    """How many pytest sessions print a report, and whether every command of the argv is one the
    plugin's variables reach or one known to start nothing else."""

    starts: int
    understood: bool


def information(args: tuple[str, ...]) -> bool:
    """Whether pytest prints information and starts no session for these arguments: a short
    cluster holding h or V before a valued option, `--help`, `--version`, `--markers` or an
    abbreviation argparse accepts, before `--`."""
    for word in args:
        if word == "--":
            return False
        if word.startswith("--"):
            name = word.partition("=")[0]
            if any(
                len(name) >= least and full.startswith(name) for full, least in LONG_INFORMATION
            ):
                return True
        elif word.startswith("-") and len(word) > 1:
            for letter in word[1:]:
                if letter in VALUED_SHORT:
                    break
                if letter in "hV":
                    return True
    return False


def _commands(script: str) -> tuple[list[list[str]], bool, bool]:
    """The commands of `script`, whether it joins any with `||`, and whether all of it was read."""
    clean = "\n" not in script
    try:
        lexer = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return [], False, False
    found: list[list[str]] = [[]]
    either = False
    for token in tokens:
        if token in SEPARATORS:
            either |= token == "||"
            found.append([])
        elif PUNCTUATION.fullmatch(token) or any(mark in token for mark in SUBSTITUTION):
            clean = False
        else:
            found[-1].append(token)
    return found, either, clean


def _plugin_variable(command: list[str]) -> bool:
    return any(
        ASSIGNMENT.match(word) and word.partition("=")[0] in PLUGIN_VARIABLES for word in command
    )


def sessions(argv: tuple[str, ...]) -> Sessions:
    direct = _pytest_args(argv)
    if direct is not None:
        reached = not clears_variables(list(argv)) and not _plugin_variable(list(argv))
        return Sessions(0 if information(direct) else 1, reached)
    found = unwrap(argv)
    if found is None:
        return Sessions(0, False)
    commands, either, understood = _commands(found[0])
    understood &= not found[1]
    starts = 0
    for command in commands:
        if _plugin_variable(command):
            understood = False
        while command and ASSIGNMENT.match(command[0]):
            command = command[1:]
        if not command:
            continue
        args = _pytest_args(tuple(command))
        if args is not None:
            starts += 0 if information(args) else 1
            understood &= not clears_variables(command)
        elif os.path.basename(command[0]) not in HARMLESS:
            understood = False
    return Sessions(min(starts, 1) if either else starts, understood)
