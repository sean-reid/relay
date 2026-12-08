"""What a new user sees: every command is listed, each with a line that says what it is for."""

from sample_record import record
from typer.testing import CliRunner

from relay_cloud import finish_command, finish_outputs, main, module_block

EXPECTED = {
    "module": "Print a block that sets relay up in your own Terraform or OpenTofu stack.",
    "finish": "Finish what that block started: sign-in, dashboard, GitHub App and the worker.",
}


def listing() -> str:
    done = CliRunner().invoke(main.app, ["--help"])
    assert done.exit_code == 0, done.output
    return " ".join(done.output.replace("│", " ").split())


def test_module_and_finish_are_listed_with_one_line_each() -> None:
    text = listing()
    for name in ("up", "status", "module", "finish"):
        assert f" {name} " in text, name
    for name, line in EXPECTED.items():
        assert line in text, name


def test_each_help_says_what_the_command_asks_for_and_that_it_changes_nothing_before_yes() -> None:
    module = " ".join(CliRunner().invoke(main.app, ["module", "--help"]).output.split())
    finish = " ".join(CliRunner().invoke(main.app, ["finish", "--help"]).output.split())
    assert "--out" in module
    assert "changes nothing until you type yes" in module
    assert "--outputs" in finish
    assert "never runs Terraform or OpenTofu" in finish
    assert "changes nothing in AWS until you type yes" in finish


def test_the_command_that_runs_finish_is_the_same_wherever_it_is_named() -> None:
    base = finish_command.command()
    assert base == (
        "terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay-cloud finish "
        "--outputs -"
    )
    module_help = " ".join(
        CliRunner().invoke(main.app, ["module", "--help"]).output.replace("│", " ").split()
    )
    finish_help = " ".join(
        CliRunner().invoke(main.app, ["finish", "--help"]).output.replace("│", " ").split()
    )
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
