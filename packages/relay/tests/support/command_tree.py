"""The commands under relay, read from their --help."""

import re
from typing import Any

from typer.main import get_command
from typer.testing import CliRunner

from relay_app.main import app

# CI makes Typer colour its help.
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def help_of(path: list[str]) -> str:
    result = CliRunner().invoke(app, [*path, "--help"], prog_name="relay", env={"COLUMNS": "200"})
    assert result.exit_code == 0, f"{path}: {result.output}"
    text = ESCAPES.sub("", result.output)
    usage = text.strip().splitlines()[0]
    assert re.match(rf"(?i)usage: {' '.join(['relay', *path])}( |$)", usage), usage
    return text


def choices(help_text: str) -> list[str]:
    """The subcommands an argparse help lists."""
    found = re.search(r"^positional arguments:\n\s+\{([\w,-]+)\}", help_text, re.M)
    return found.group(1).split(",") if found else []


def tree() -> list[str]:
    """Every command under relay, each one's --help run on the way."""
    found: list[str] = []
    root = get_command(app)
    context = root.context_class(root, info_name="relay")

    def walk(command: Any, path: list[str]) -> None:
        text = help_of(path)
        if path:
            found.append(" ".join(path))
        if hasattr(command, "list_commands"):
            for name in command.list_commands(context):
                walk(command.get_command(context, name), [*path, name])
        else:
            for name in choices(text):
                walk(None, [*path, name])

    walk(root, [])
    return found
