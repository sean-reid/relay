"""What a new user sees: every command is listed, each with a line that says what it is for."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from help_plain import help_of
from sample_record import record

from relay_cloud import finish_command, finish_outputs, help_text, main, module_block


def listing() -> str:
    return help_of()


def test_every_command_is_listed_with_its_summary_in_the_order_they_are_needed() -> None:
    text = listing()
    places = [text.index(f" {name} {line}") for name, line in help_text.SUMMARIES.items()]
    assert places == sorted(places)
    assert len(main.app.registered_commands) == len(help_text.SUMMARIES)


def test_the_readme_lists_the_same_commands_with_the_same_words() -> None:
    readme = (Path(__file__).resolve().parents[3] / "README.md").read_text()
    rows = re.findall(r"^\| `relay cloud (\w+)` \| (.+) \|$", readme, re.MULTILINE)
    assert rows == list(help_text.SUMMARIES.items())


@pytest.mark.parametrize("name", ["up", "update", "limit", "module", "finish"])
def test_a_command_that_changes_aws_says_it_waits_for_a_yes(name: str) -> None:
    assert "nothing until you type yes" in help_text.of(name)


def test_the_command_that_runs_finish_is_the_same_wherever_it_is_named() -> None:
    base = finish_command.command()
    assert base == (
        "terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay-cloud finish "
        "--outputs -"
    )
    module_help = help_of("module")
    finish_help = help_of("finish")
    assert base in module_help
    assert base in finish_help
    assert base in finish_outputs.how_to_get_them()
    given = finish_command.command(profile="work", region="eu-west-1", prefix="mine")
    assert given == base + " --profile work --region eu-west-1 --name-prefix mine"
    assert given in finish_outputs.how_to_get_them(
        profile="work", region="eu-west-1", prefix="mine"
    )
    block = module_block.render(record())
    assert finish_command.command(region="us-west-2") in block


def test_a_flag_with_a_space_in_it_is_quoted() -> None:
    assert finish_command.command(profile="my profile").endswith("--profile 'my profile'")


def test_help_is_plain_words_where_the_runner_forces_colour() -> None:
    code = (
        "from help_plain import help_of\n"
        "text = help_of('update')\n"
        "assert '--allow-older' in text, text\n"
        "assert '\\x1b' not in text and '│' not in text and '\\n' not in text, repr(text)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={
            **os.environ,
            "GITHUB_ACTIONS": "true",
            "FORCE_COLOR": "1",
            "PYTHONPATH": str(Path(__file__).parent / "support"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr + done.stdout
