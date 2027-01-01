"""How relay commands are parsed and spelled."""

import argparse

from relay_domain import installed


def parse(
    parser: argparse.ArgumentParser,
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",
    argv: list[str] | None,
    prog: str | None,
) -> argparse.Namespace:
    """With `prog`, argv[0] names the subcommand, and usage and errors call it `prog`."""
    if prog is None or argv is None:
        return parser.parse_args(argv)
    chosen = commands.choices[argv[0]]
    chosen.prog = prog
    return chosen.parse_args(argv[1:], argparse.Namespace(command=argv[0]))


PROGRAM = "relay"
# For a sentence written where nobody knows how the owner runs relay.
FROM_CLONE = "From a clone, put uv run first."


def relay_command(words: str) -> str:
    """How a message spells the command that `words` names under relay, e.g. "cloud limit"."""
    return f"{PROGRAM} {words}"


def in_checkout(words: str) -> str:
    """The same, as typed in a relay checkout, for a command that only runs from one."""
    return f"uv run {relay_command(words)}"


def from_checkout(words: str) -> str:
    """The same, as typed where this relay runs: a wheel puts relay on the PATH, a checkout does not."""
    return relay_command(words) if installed.from_wheel() else in_checkout(words)
