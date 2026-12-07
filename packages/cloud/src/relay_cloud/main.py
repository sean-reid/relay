"""relay-cloud: set relay up in an AWS account."""

from typing import Annotated

import typer

from relay_cloud.errors import CloudError, Terminated
from relay_cloud.prompts import warn
from relay_cloud.standin import StandIn
from relay_cloud.steps import Options, up

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_show_locals=False
)


@app.callback()
def root() -> None:
    """relay-cloud: set relay up in an AWS account."""


def run_command(options: Options, stand_in: StandIn | None = None) -> int:
    try:
        return up(options, stand_in=stand_in)
    except CloudError as error:
        warn(str(error))
        return 1
    except Exception as error:
        warn(
            f"Something I didn't expect stopped me ({type(error).__name__}). "
            "Whatever finished stays finished. Run me again and I'll carry on."
        )
        return 1
    except Terminated as stop:
        warn("Stopped. Whatever finished stays finished. Run me again and I'll carry on.")
        return 128 + stop.signum
    except KeyboardInterrupt:
        warn("Interrupted. Whatever finished stays finished. Run me again and I'll carry on.")
        return 130


@app.command("up")
def up_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    email: Annotated[
        str | None, typer.Option(help="Your email address, for the login and notices.")
    ] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix for every resource name.")] = "relay",
    month_limit_usd: Annotated[
        str | None, typer.Option(help="Monthly limit on model spend, in USD.")
    ] = None,
) -> None:
    """Set relay up in an AWS account, or check that it already is.

    It looks first, shows what it would create and what it costs, and changes nothing until you
    type yes at a terminal. Run it again after any failure and it carries on.
    """
    code = run_command(Options(profile, region, email, name_prefix, month_limit_usd))
    raise typer.Exit(code)
