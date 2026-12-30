"""relay: hand off work, run it, and follow it."""

import copy
from importlib import import_module
from typing import Any

import typer
from typer.core import TyperCommand, TyperGroup
from typer.main import get_command, get_command_name

from relay_cli import main as agentctl
from relay_cli.attempt_command import attempts
from relay_cli.config import ENV_FILE_FLAG_META_KEY

HAND_OFF = "Hand off"
RUN = "Run"
FOLLOW = "Follow and steer"
ACCOUNT = "Account"
SETUP = "Setup"
CLOUD = "Cloud"
DEV = "Development"

CONTROLLER = "relay_controller.main"
WORKER = "relay_worker.main"


class _Forward(TyperCommand):
    """A command whose arguments, --help included, belong to an argparse main."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        rest = list(args)
        ctx.args = rest
        return rest


class _Cloud(TyperGroup):
    """The relay-cloud commands, imported when one of them is asked for."""

    def list_commands(self, ctx: Any) -> list[str]:
        return list(self._commands())

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        return self._commands().get(cmd_name)

    def _commands(self) -> dict[str, Any]:
        from relay_cloud.main import app as cloud

        group = get_command(cloud)
        assert isinstance(group, TyperGroup)
        # Typer reads self.commands to suggest a name for a mistyped one.
        self.commands.update(group.commands)
        return dict(self.commands)


def _refuse_env_file(context: typer.Context) -> None:
    if context.meta.get(ENV_FILE_FLAG_META_KEY):
        context.fail("--env-file has no effect here; leave it out, or set RELAY_ENV_FILE")


def _take(to: typer.Typer, panel: str, *names: str) -> None:
    found = {
        info.name or get_command_name(getattr(info.callback, "__name__", "")): info
        for info in agentctl.app.registered_commands
    }
    for name in names:
        info = copy.copy(found[name])
        info.rich_help_panel = panel
        to.registered_commands.append(info)


def _forward(
    to: typer.Typer,
    name: str,
    module: str,
    command: str | None,
    summary: str,
    panel: str | None = None,
) -> None:
    """`relay ... NAME` calls MODULE's main, with COMMAND as its first argument when given."""

    def call(context: typer.Context) -> None:
        _refuse_env_file(context)
        leading = [] if command is None else [command]
        main = import_module(module).main
        raise typer.Exit(main([*leading, *context.args], prog=context.command_path))

    to.command(name, cls=_Forward, add_help_option=False, help=summary, rich_help_panel=panel)(call)


app = typer.Typer(
    no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_show_locals=False
)
app.callback()(agentctl.root_options)

_take(app, HAND_OFF, "init", "prepare", "review", "submit", "scope", "estimate")
_forward(
    app,
    "prove",
    CONTROLLER,
    "prove",
    "Run each check of a prepared handoff on its pinned commit and show that it fails.",
    HAND_OFF,
)
_forward(
    app,
    "vet",
    CONTROLLER,
    "vet",
    "Trace each requirement of a prepared handoff to the checks that cover it.",
    HAND_OFF,
)
_forward(
    app,
    "grade",
    CONTROLLER,
    "grade",
    "Say which of the tests a change adds fail before the change.",
    HAND_OFF,
)
_forward(app, "run", WORKER, "run", "Work a queued run with agent sessions in containers.", RUN)
_forward(app, "loop", WORKER, "loop", "Work every live run until stopped.", RUN)
_take(app, FOLLOW, "status", "runs", "report", "publish", "questions", "answer", "hint")
_take(app, FOLLOW, "pause", "resume", "cancel", "notes")
app.add_typer(attempts, name="attempt", rich_help_panel=FOLLOW)
_take(app, ACCOUNT, "login", "logout", "whoami")
_forward(app, "images", WORKER, "images", "Manage the sandbox images.", SETUP)

cloud = typer.Typer(cls=_Cloud, no_args_is_help=True)
cloud.callback()(_refuse_env_file)
app.add_typer(
    cloud,
    name="cloud",
    help="Run relay in your own AWS account.",
    rich_help_panel=CLOUD,
)

dev = typer.Typer(no_args_is_help=True)
_forward(
    dev,
    "simulate",
    CONTROLLER,
    "run",
    "Work a run with a scripted worker in place of a model, then stop.",
)
_forward(
    dev,
    "simulate-loop",
    CONTROLLER,
    "loop",
    "Work every live run with a scripted worker until stopped.",
)
_forward(dev, "watch", CONTROLLER, "watch", "Tell the owner's phone when the loop stopped or hung.")
_forward(dev, "summarise", CONTROLLER, "summarise", "Write the summary each run's card shows.")
_forward(dev, "lifecycle", WORKER, "lifecycle", "Write the loop's life signs to the store.")
_forward(dev, "schema", "relay_domain.schema", None, "Export and validate the JSON Schemas.")
app.add_typer(
    dev,
    name="dev",
    help="Internal commands: simulation, life signs and schemas.",
    rich_help_panel=DEV,
)
