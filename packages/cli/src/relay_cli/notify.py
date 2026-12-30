"""agentctl notify: set up the phone notices and try them."""

import os
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from relay_cli import config
from relay_controller.channel_factory import with_env_file
from relay_controller.channels import ChannelError
from relay_controller.ntfy_channel import NtfyChannel
from relay_domain import ntfy
from relay_domain.phone import Notice
from relay_store import envfile

TEST_BODY = "This is a test notice from relay, sent at {at:%H:%M:%S} UTC."

notify = typer.Typer(no_args_is_help=True, help="Set up the notices your phone gets.")


@notify.callback()
def _notify() -> None:
    """Set up the notices your phone gets."""


@notify.command("ntfy")
def ntfy_command(
    context: typer.Context,
    new: Annotated[
        bool, typer.Option("--new", help="Make a new topic even when one is already set.")
    ] = False,
    print_only: Annotated[
        bool, typer.Option("--print", help="Print the line for the env file and change no file.")
    ] = False,
    test: Annotated[
        bool, typer.Option("--test", help="Send one test notice and say whether it was taken.")
    ] = False,
) -> None:
    """Make an ntfy topic, or show the one that is set, with the address to subscribe to.

    ntfy is free and needs no account. Anyone who has the topic's name reads its notices, so the
    name is 128 random bits and belongs in no shared place. A new topic is written as the
    RELAY_NTFY_TOPIC line of the env file (~/.relay/env, mode 600), which relay-worker loop and
    relay-controller watch read; its other lines stay as they are. With --print the line is
    printed and no file changes. RELAY_NTFY_URL names another server than https://ntfy.sh, and
    RELAY_NTFY_TOKEN is sent to it as a bearer token.
    """
    stored = context.meta.get(config.ENV_FILE_META_KEY)
    path = stored or config.default_path()
    try:
        env = with_env_file({**os.environ, "RELAY_ENV_FILE": str(path)})
        url = ntfy.checked_url(env.get(ntfy.URL_VARIABLE, "").strip() or ntfy.NTFY)
        topic = env.get(ntfy.TOPIC_VARIABLE, "").strip()
        made = new or not topic
        if made:
            topic = ntfy.new_topic()
        channel = NtfyChannel(topic, url=url, token=env.get(ntfy.TOKEN_VARIABLE, "").strip())
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    if not made:
        typer.echo("A topic is already set. Pass --new to make another.")
    elif print_only:
        _print_line(path, topic)
    else:
        try:
            envfile.set_value(path, ntfy.TOPIC_VARIABLE, topic)
        except envfile.EnvFileError as error:
            typer.echo(str(error), err=True)
            typer.echo("Nothing was changed. Pass --print to get the line instead.", err=True)
            raise typer.Exit(1) from None
        typer.echo(f"I wrote {ntfy.TOPIC_VARIABLE} to {path}.")
    if made and os.environ.get(ntfy.TOPIC_VARIABLE):
        typer.echo(f"Your environment sets {ntfy.TOPIC_VARIABLE}, which wins over the file.")
    typer.echo(f"Subscribe in the ntfy app or a browser: {url}/{topic}")
    if not test:
        return
    body = TEST_BODY.format(at=datetime.now(UTC))
    try:
        channel.publish(Notice("relay test", body))
    except ChannelError as error:
        typer.echo(f"The test notice was not accepted: {error}", err=True)
        raise typer.Exit(1) from None
    typer.echo("The server accepted the test notice.")


def _print_line(path: Path, topic: str) -> None:
    typer.echo(f"Add this line to {path}, in place of any {ntfy.TOPIC_VARIABLE} line there:")
    typer.echo(f"\n  {ntfy.TOPIC_VARIABLE}={topic}\n")
    typer.echo(f"Others must not read the file: chmod 600 {shlex.quote(str(path))}")
