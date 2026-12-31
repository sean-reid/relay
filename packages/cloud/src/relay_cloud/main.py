"""Run relay in your own AWS account."""

from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from relay_cloud import checkout, help_text
from relay_cloud.down import DownOptions, down
from relay_cloud.errors import CloudError, Terminated
from relay_cloud.finish_step import FinishOptions, finish
from relay_cloud.github_step import AppOptions
from relay_cloud.limit import LimitOptions, limit
from relay_cloud.module_step import ModuleOptions, module
from relay_cloud.notify_command import NotifyOptions, notify_ntfy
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
    """Run relay in your own AWS account."""


def _guarded(call: Callable[[], int], carry_on: str) -> int:
    try:
        checkout.find()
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


def run_limit(options: LimitOptions, stand_in: StandIn | None = None) -> int:
    return _guarded(
        lambda: limit(options, stand_in=stand_in),
        "Run me again with no figure to see what each place holds.",
    )


@app.command("up", help=help_text.of("up"))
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
    dashboard_domain: Annotated[
        str | None,
        typer.Option(
            help="Serve the dashboard on your own host name, such as relay.example.com. Empty "
            "keeps the CloudFront address. It needs two DNS records that you add. Without the "
            "flag I ask on a first install. Until it is live you can change or remove it; after that you can't yet."
        ),
    ] = None,
    worker_instance_type: Annotated[
        str | None,
        typer.Option(
            help="The worker's EC2 type, an arm64 Graviton type such as r7g.large. Without it a "
            "first install uses t4g.large. To resize a worker that is there, use `update`."
        ),
    ] = None,
    worker_volume_gb: Annotated[
        str | None,
        typer.Option(
            help="The worker's data volume in GB, from 64 to 500. Without it a first install "
            "uses 64. A volume can only grow, and `update` grows one that is there."
        ),
    ] = None,
    advice_repository: Annotated[
        list[str] | None,
        typer.Option(
            help="A repository, as owner/name, whose runs are sent to the classification service "
            "for advice when they are submitted. Repeat the flag or separate names with commas. "
            "Names already stored are kept."
        ),
    ] = None,
    clear_advice_repositories: Annotated[
        bool, typer.Option(help="Empty the stored list before adding any --advice-repository.")
    ] = False,
    advice_all_repositories: Annotated[
        bool | None,
        typer.Option(
            "--advice-all-repositories/--no-advice-all-repositories",
            help="Send the runs of every repository to the classification service for advice, "
            "or go back to the listed ones only. Without it the stored setting stays, and a "
            "first install has it off.",
        ),
    ] = None,
    no_advice_repository: Annotated[
        list[str] | None,
        typer.Option(
            help="A repository, as owner/name, never sent for advice, even when it is listed or "
            "every repository is on. Repeat the flag or separate names with commas."
        ),
    ] = None,
    clear_no_advice_repositories: Annotated[
        bool,
        typer.Option(help="Empty the stored opt-outs before adding any --no-advice-repository."),
    ] = False,
    advice_daily_limit: Annotated[
        str | None,
        typer.Option(
            help="How many runs of one owner are sent for advice a UTC day. Without it the "
            "stored limit stays, 500 on a first install."
        ),
    ] = None,
    github_hourly_limit: Annotated[
        str | None,
        typer.Option(
            help="How many GitHub tokens the token function issues an hour in all, a whole "
            "number from 1 to 60. Without it a first install uses 10 and one that is there "
            "keeps its limit. 10 sets it back."
        ),
    ] = None,
) -> None:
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
            dashboard_domain,
            worker_instance_type,
            worker_volume_gb,
            tuple(advice_repository or ()),
            clear_advice_repositories,
            github_hourly_limit,
            advice_all_repositories,
            tuple(no_advice_repository or ()),
            clear_no_advice_repositories,
            advice_daily_limit,
        )
    )
    raise typer.Exit(code)


@app.command("status", help=help_text.of("status"))
def status_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix for every resource name.")] = "relay",
) -> None:
    raise typer.Exit(run_status(StatusOptions(profile, region, name_prefix)))


@app.command("update", help=help_text.of("update"))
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
    worker_instance_type: Annotated[
        str | None,
        typer.Option(
            help="Change the worker's EC2 type to this arm64 Graviton type, such as r7g.large. "
            "The worker must be stopped. Without it the type stays as it is."
        ),
    ] = None,
    worker_volume_gb: Annotated[
        str | None,
        typer.Option(
            help="Grow the worker's data volume to this many GB, up to 500. A volume can only "
            "grow. Without it the size stays as it is."
        ),
    ] = None,
    advice_repository: Annotated[
        list[str] | None,
        typer.Option(
            help="Add a repository, as owner/name, whose runs are sent to the classification "
            "service for advice when they are submitted. Repeat the flag or separate names with "
            "commas. Without it the stored list stays as it is."
        ),
    ] = None,
    clear_advice_repositories: Annotated[
        bool, typer.Option(help="Empty the stored list before adding any --advice-repository.")
    ] = False,
    advice_all_repositories: Annotated[
        bool | None,
        typer.Option(
            "--advice-all-repositories/--no-advice-all-repositories",
            help="Send the runs of every repository to the classification service for advice, "
            "or go back to the listed ones only. Without it the stored setting stays, and a "
            "first install has it off.",
        ),
    ] = None,
    no_advice_repository: Annotated[
        list[str] | None,
        typer.Option(
            help="A repository, as owner/name, never sent for advice, even when it is listed or "
            "every repository is on. Repeat the flag or separate names with commas."
        ),
    ] = None,
    clear_no_advice_repositories: Annotated[
        bool,
        typer.Option(help="Empty the stored opt-outs before adding any --no-advice-repository."),
    ] = False,
    advice_daily_limit: Annotated[
        str | None,
        typer.Option(
            help="How many runs of one owner are sent for advice a UTC day. Without it the "
            "stored limit stays, 500 on a first install."
        ),
    ] = None,
    github_hourly_limit: Annotated[
        str | None,
        typer.Option(
            help="Change how many GitHub tokens the token function issues an hour in all, a "
            "whole number from 1 to 60. Without it the install keeps its limit, and 10 sets it "
            "back. An install with no worker, or in your own stack, refuses it."
        ),
    ] = None,
) -> None:
    raise typer.Exit(
        run_update(
            UpdateOptions(
                profile,
                region,
                name_prefix,
                allow_older,
                outputs,
                worker_instance_type,
                worker_volume_gb,
                tuple(advice_repository or ()),
                clear_advice_repositories,
                github_hourly_limit,
                advice_all_repositories,
                tuple(no_advice_repository or ()),
                clear_no_advice_repositories,
                advice_daily_limit,
            )
        )
    )


@app.command("limit", help=help_text.of("limit"))
def limit_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix of the install's names.")] = "relay",
    month_usd: Annotated[
        str | None,
        typer.Option(
            help="The new monthly limit on model spend, in USD. Without it I only show the "
            "current figures."
        ),
    ] = None,
    allow_below_spent: Annotated[
        bool,
        typer.Option(
            help="Set a figure below what this month has spent, which holds every run until next "
            "month."
        ),
    ] = False,
) -> None:
    raise typer.Exit(
        run_limit(LimitOptions(profile, region, name_prefix, month_usd, allow_below_spent))
    )


notify = typer.Typer(no_args_is_help=True, help=help_text.NOTIFY)
app.add_typer(notify, name="notify")


def run_notify(options: NotifyOptions) -> int:
    return _guarded(lambda: notify_ntfy(options), "Run me again.")


@notify.command("ntfy", help=help_text.NOTIFY_NTFY)
def notify_ntfy_command(
    profile: Annotated[str | None, typer.Option(help="AWS profile to use.")] = None,
    region: Annotated[str | None, typer.Option(help="AWS region, such as us-west-2.")] = None,
    name_prefix: Annotated[str, typer.Option(help="Prefix of the install's names.")] = "relay",
    topic: Annotated[
        str | None,
        typer.Option(
            help="Use this topic, 22 to 64 characters of A-Z, a-z, 0-9, - and _. Without it "
            "the stored one is kept, or a random one is made."
        ),
    ] = None,
    new: Annotated[
        bool, typer.Option("--new", help="Make a new topic even when one is stored.")
    ] = False,
    url: Annotated[
        str | None, typer.Option(help="An ntfy server of your own, in place of https://ntfy.sh.")
    ] = None,
    token_env: Annotated[
        str | None,
        typer.Option(help="Name of an environment variable that holds the server's access token."),
    ] = None,
    test: Annotated[
        bool, typer.Option("--test", help="Publish one test notice to the owner topic.")
    ] = False,
    direct: Annotated[
        bool,
        typer.Option(
            "--direct",
            help="Post one test notice from this computer to the server and say what it answered.",
        ),
    ] = False,
    remove: Annotated[
        bool, typer.Option("--remove", help="Delete the stored ntfy settings.")
    ] = False,
) -> None:
    options = NotifyOptions(
        profile, region, name_prefix, topic, new, url, token_env, test, direct, remove
    )
    raise typer.Exit(run_notify(options))


@app.command("down", help=help_text.of("down"))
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
    raise typer.Exit(
        run_down(
            DownOptions(
                profile, region, name_prefix, confirm_account, cancel, keep_github_app, outputs
            )
        )
    )


@app.command("module", help=help_text.of("module"))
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


@app.command("finish", help=help_text.of("finish"))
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
