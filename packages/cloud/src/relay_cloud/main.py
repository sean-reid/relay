"""relay-cloud: set relay up in an AWS account."""

from pathlib import Path
from typing import Annotated

import typer

from relay_cloud.errors import CloudError, Terminated
from relay_cloud.github_step import AppOptions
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
    provider_key_env: Annotated[
        str | None,
        typer.Option(
            help="Name of an environment variable that holds the model provider's API key. "
            "Without it I ask at a terminal, with the typing hidden."
        ),
    ] = None,
    replace_provider_key: Annotated[
        bool, typer.Option(help="Replace the provider key that is already stored.")
    ] = False,
    github_app: Annotated[
        str | None,
        typer.Option(
            help="The GitHub App relay opens pull requests as: new, existing or skip. Without it "
            "I ask at a terminal, and skip it when there is none."
        ),
    ] = None,
    github_organization: Annotated[
        str | None,
        typer.Option(help="Make the new App under this GitHub organization, not your account."),
    ] = None,
    github_personal: Annotated[
        bool, typer.Option(help="Make the new App under your own GitHub account.")
    ] = False,
    github_app_name: Annotated[
        str | None,
        typer.Option(
            help="Name for the new App. Names are unique across GitHub, up to 34 characters."
        ),
    ] = None,
    github_app_id: Annotated[
        str | None, typer.Option(help="With --github-app existing: the App's ID.")
    ] = None,
    github_app_key_file: Annotated[
        Path | None,
        typer.Option(
            help="With --github-app existing: the App's private key file (.pem), readable by "
            "you alone. It is read once and checked with GitHub before it is stored."
        ),
    ] = None,
    github_allow: Annotated[
        str | None,
        typer.Option(
            help="Which installed repositories relay may publish to: all, none, or names "
            "(owner/name) separated by commas. Entries already in the list are kept."
        ),
    ] = None,
    replace_github_app: Annotated[
        bool, typer.Option(help="Replace the GitHub App that is already stored.")
    ] = False,
) -> None:
    """Set relay up in an AWS account, or check that it already is.

    It sets up the control API, the dashboard, the worker machine, its provider key and the GitHub
    App relay opens pull requests with. It looks first, shows what it would create and what it costs, and changes nothing until you type yes
    at a terminal. The worker installs this checkout's commit, which must be on the public
    repository's main. Run it again after any failure and it carries on.
    """
    code = run_command(
        Options(
            profile,
            region,
            email,
            name_prefix,
            month_limit_usd,
            provider_key_env,
            replace_provider_key,
            AppOptions(
                github_app,
                github_organization,
                github_personal,
                github_app_name,
                github_app_id,
                github_app_key_file,
                github_allow,
                replace_github_app,
            ),
        )
    )
    raise typer.Exit(code)
