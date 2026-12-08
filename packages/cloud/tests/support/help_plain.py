"""A command's `--help` as plain words: no colour, no box characters, no line breaks."""

import re

from typer.testing import CliRunner

from relay_cloud.main import app

ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOXES = "│╭╮╰╯─┃┏┓┗┛━┌┐└┘├┤┬┴┼"


def help_of(*command: str) -> str:
    """What `relay-cloud COMMAND --help` prints, as one line of words."""
    done = CliRunner().invoke(
        app,
        [*command, "--help"],
        env={"NO_COLOR": "1", "FORCE_COLOR": None, "COLUMNS": "200", "TERM": "dumb"},
    )
    assert done.exit_code == 0, done.output
    text = ESCAPES.sub("", done.output)
    return " ".join(text.translate(dict.fromkeys(map(ord, BOXES), " ")).split())
