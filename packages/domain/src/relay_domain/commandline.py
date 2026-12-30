"""Parse a command line whose subcommand goes by another name."""

import argparse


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
