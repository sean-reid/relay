"""relay-cloud: set relay up in an AWS account."""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from relay_cloud.down import DownOptions, down
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.finish_step import FinishOptions, finish
from relay_cloud.github_step import AppOptions
from relay_cloud.module_step import ModuleOptions, module
from relay_cloud.prompts import warn
from relay_cloud.standin import StandIn
from relay_cloud.status import StatusOptions, status
from relay_cloud.steps import Options, up
from relay_cloud.update import Options as UpdateOptions
from relay_cloud.update import update

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_show_locals=False
)


@app.callback()
def root() -> None:
    """relay-cloud: set relay up in an AWS account."""


def _guarded(call: Callable[[], int], carry_on: str) -> int:
    try:
        return call()
    except CloudError as error:
        warn(str(error))
        return 1
    except Exception as error:
        warn(f"Something I didn't expect stopped me ({type(error).__name__}). {carry_on}")
        return 1
    except Terminated as stop:
        warn(f"Stopped. {carry_on}")
        return 128 + stop.signum
    except KeyboardInterrupt:
        warn(f"Interrupted. {carry_on}")
        return 130


UP_CARRY_ON = "Whatever finished stays finished. Run me again and I'll carry on."


def run_command(options: Options, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: up(options, stand_in=stand_in), UP_CARRY_ON)


def run_finish(options: FinishOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: finish(options, stand_in=stand_in), UP_CARRY_ON)


def run_module(options: ModuleOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: module(options, stand_in=stand_in), UP_CARRY_ON)


def run_down(options: DownOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: down(options, stand_in=stand_in), UP_CARRY_ON)


def run_update(options: UpdateOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: update(options, stand_in=stand_in), UP_CARRY_ON)


def run_status(options: StatusOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(lambda: status(options, stand_in=stand_in), "I changed nothing.")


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


@app.command("status")
def status_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix for every resource name.")] = "relay",
) -> None:
    """Show what relay is doing in an AWS account. It changes nothing.

    It reads the worker, the versions, the dashboard, the notice emails, the GitHub App's
    parameters and this month's spend. The worker and the spend come from the API, which needs
    the sign-in `agentctl login` stores; without it they say so.

    Exit 0: every line was read and nothing needs you. Exit 3: something needs you, or a line
    could not be read. Exit 1: no install was found, it is not proved to be the one up made, or
    AWS could not be read well enough to tell.
    """
    raise typer.Exit(run_status(StatusOptions(profile, region, name_prefix)))


@app.command("module")
def module_command(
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
    out: Annotated[
        Path | None, typer.Option(help="Write the block to this file. It must not exist.")
    ] = None,
) -> None:
    """Set relay up inside your own Terraform or OpenTofu stack, instead of with `up`.

    Use it when your own stack should own relay's resources. It asks the same questions as `up`, stores the model provider's key, uploads the packages to a versioned state bucket, and prints a block of Terraform to paste into your stack. It shows what the block will create and what it costs, and changes nothing until you type yes at a terminal. Run it again and it prints the same block. Apply the block with your own tools, then finish from this checkout. Later, `update --outputs` brings the code to a newer commit.

    To finish:
    terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay-cloud finish --outputs -
    """
    options = ModuleOptions(
        profile=profile,
        region=region,
        email=email,
        name_prefix=name_prefix,
        month_limit_usd=month_limit_usd,
        provider_key_env=provider_key_env,
        replace_provider_key=replace_provider_key,
        out=out,
    )
    raise typer.Exit(run_module(options))


@app.command("finish")
def finish_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix for every resource name.")] = "relay",
    outputs: Annotated[
        str | None,
        typer.Option(
            help="What `terraform output -json relay` (or tofu) printed: a file, or - for "
            "standard input. Without it I say the command to run."
        ),
    ] = None,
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
    """Finish setting up relay after your stack applied the block `module` printed.

    Run it from the same checkout, at the commit the block was made from. It reads what your stack's `relay` output printed, checks that it is this install's, shows what it will do, and changes nothing until you type yes at a terminal. It makes the first sign-in, uploads the dashboard, writes the command line's settings file, sets up the GitHub App and waits for the worker's first beat. It never runs Terraform or OpenTofu and changes nothing your stack owns. Run it again after any stop and it carries on. Without --outputs it prints the command that gets them:
    terraform -chdir=PATH_TO_YOUR_STACK output -json relay | uv run relay-cloud finish --outputs -
    """
    options = FinishOptions(
        profile=profile,
        region=region,
        name_prefix=name_prefix,
        outputs=outputs,
        app=AppOptions(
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
    raise typer.Exit(run_finish(options))


@app.command("down")
def down_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix for every resource name.")] = "relay",
    confirm_account: Annotated[
        str | None,
        typer.Option(help="The account number, for a run with no terminal to type it in."),
    ] = None,
    keep_github_app: Annotated[
        bool,
        typer.Option(
            help="Keep the GitHub App's key in Parameter Store for a later install. "
            "Without it a terminal is asked, and no terminal means the key is removed."
        ),
    ] = False,
    cancel: Annotated[
        bool,
        typer.Option(
            help="Mark the removal as cancelled, if it has not started deleting. `up` puts back what it turned off."
        ),
    ] = False,
    outputs: Annotated[
        str | None,
        typer.Option(
            help="Only for an install your own stack looks after, one set up with `module`: what "
            "`terraform output -json relay` (or tofu) printed, from a file or - for standard "
            "input, the first time. Without it I print the command that gets it."
        ),
    ] = None,
) -> None:
    """Remove what up made in an AWS account, after you type the account number.

    For an install your own stack looks after (set up with `module`), I empty the data and turn off what starts the worker, then you take the module block out of your stack and apply, and run me again to remove the rest.

    It removes the platform, the keys under /relay/secrets/, this install's files under ~/.relay and
    the state bucket last, then checks AWS for anything left. It never removes the GitHub App on
    GitHub. Run it again if it stops; it carries on from where it was.
    """
    raise typer.Exit(
        run_down(
            DownOptions(
                profile, region, name_prefix, confirm_account, cancel, keep_github_app, outputs
            )
        )
    )


@app.command("update")
def update_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix of the install's names.")] = "relay",
    allow_older: Annotated[
        bool,
        typer.Option(
            help="Go to this checkout's commit even when it is older than the commit the "
            "install runs, or the install's commit is not in this checkout."
        ),
    ] = False,
    outputs: Annotated[
        str | None,
        typer.Option(
            help="Only for an install your own stack looks after, one set up with `module`: what "
            "`terraform output -json relay` (or tofu) printed, from a file or - for standard "
            "input. Without it I print the command that gets it. Leave it out for an install "
            "`up` set up."
        ),
    ] = None,
) -> None:
    """Bring an install to this checkout's commit.

    For an install `up` set up, it brings the infrastructure, the functions, the dashboard and the worker's release to that one commit. For an install your own stack looks after (set up with `module`), it brings only the code, and you pass --outputs: set the block's ?ref= to this checkout's commit and apply your stack first, then run the command that `update` prints without --outputs. It shows every change and asks first: nothing changes until you type yes at a terminal. It refuses while the worker machine is awake, and it never starts or stops it. A function that fails its check after it moves is put back. If it stops, run it again and it carries on. It won't go back to an older commit unless you pass --allow-older. The commit must be on the public repository's main.
    """
    raise typer.Exit(run_update(UpdateOptions(profile, region, name_prefix, allow_older, outputs)))
