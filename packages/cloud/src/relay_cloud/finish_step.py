"""`finish`: what `up` does after its apply, for an owner whose stack applied the block `module`
printed. It checks the outputs the stack printed, makes the first sign-in, uploads the dashboard,
writes the CLI's settings file, looks after the GitHub App, and waits for the worker's first beat.

It never runs Terraform or OpenTofu, and changes nothing the stack owns. Nothing in AWS changes
before the owner types yes."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import (
    bucket,
    commits,
    finish_outputs,
    forward,
    github_step,
    identity,
    login,
    module_record,
    next_steps,
    preview,
    prompts,
    republish,
    sentences,
    signals,
    sources,
    stack_owner,
    worker_screen,
    worker_step,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.beat import WAIT_SECONDS
from relay_cloud.errors import CloudError
from relay_cloud.github_types import telling
from relay_cloud.layout import Layout, home_directory
from relay_cloud.module_record import Record
from relay_cloud.parts import STACK_FUNCTIONS
from relay_cloud.prices import Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.steps import (
    Options,
    _deploy_dashboard,
    _env_line,
    _finish,
    _finish_login,
    _prefix,
    _recheck,
    _region,
    _save_env,
    _stop,
    _stopped,
)
from relay_domain.commandline import from_checkout

COMMAND = from_checkout("cloud finish")


@dataclass(frozen=True)
class FinishOptions(Options):
    outputs: str | None = None


def finish(
    options: FinishOptions,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    if options.outputs is None:
        raise CloudError(
            finish_outputs.how_to_get_them(
                profile=options.profile, region=options.region, prefix=options.name_prefix
            )
        )
    text = finish_outputs.read_source(options.outputs)
    options = replace(
        options, app=github_step.check(options.app, interactive=prompts.interactive())
    )
    environ = dict(os.environ) if environ is None else environ
    previous = os.umask(0o077)
    try:
        with signals.ending_on_hangup(), telling(COMMAND):
            return _finish_run(options, text, stand_in, environ, base or home_directory())
    finally:
        os.umask(previous)


def _ask_yes(source: str, app: bool = False) -> bool:
    try:
        return prompts.confirm()
    except CloudError as error:
        said = str(error)
        if app:
            said += (
                " The GitHub App is not set up, and a question about it needs a terminal. To go "
                "on without one, run me again with --github-app skip."
            )
        if source != "-":
            raise CloudError(said) from None
        raise CloudError(
            f"{said} I read the outputs from standard input, so there is no terminal to answer "
            "on. Save them with `terraform output -json relay > outputs.json` and run "
            "`finish --outputs outputs.json` in a terminal."
        ) from None


def _app_asked(app: github_step.AppOptions) -> bool:
    return any(
        (
            app.github_app,
            app.github_organization,
            app.github_personal,
            app.github_app_name,
            app.github_app_id,
            app.github_app_key_file,
            app.github_allow,
            app.replace_github_app,
        )
    )


def _app_needs_asking(connection: Connection, app: github_step.AppOptions) -> bool:
    """Whether the App step has something to do that the owner should say yes to: it was asked
    for something, and not to skip, or the App's id and key are not both stored."""
    if app.github_app == "skip":
        return False
    return _app_asked(app) or github_step.stored(connection.client("ssm")) != "both"


def _pending_notices(connection: Connection, who: identity.Identity, record: Record) -> bool:
    """Whether to tell the owner to confirm the notice emails: a subscription of this install's
    owner topic or its alarm topic still waits, or the profile may not look."""
    partition = who.caller_arn.split(":")[1]
    sns = connection.client("sns")
    for topic in (f"{record.name_prefix}-owner", f"{record.name_prefix}-owner-alarms"):
        arn = f"arn:{partition}:sns:{record.region}:{record.account}:{topic}"
        try:
            pages = sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=arn)
            if any(
                item.get("Endpoint") == record.owner_email
                and item.get("SubscriptionArn") == "PendingConfirmation"
                for page in pages
                for item in page["Subscriptions"]
            ):
                return True
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in finish_outputs.DENIED:
                say(
                    "The profile may not call sns:ListSubscriptionsByTopic, so I can't tell "
                    "whether the notice emails are confirmed."
                )
                return True
        except BotoCoreError:
            continue
    return False


def _record(s3: Any, name: str, target: tuple[str, str, str]) -> Record:
    held = stack_owner.owner_of(s3, name, target[0])
    if held == stack_owner.UP:
        raise CloudError(
            f"Account {target[0]} holds an install that `up` set up under the prefix "
            f"{target[2]}, and `finish` is for one in your own stack. I changed nothing."
        )
    record = module_record.read(s3, name, target)
    if record is None:
        raise CloudError(
            f"There is no record from `module` for the prefix {target[2]} in account {target[0]}, "
            f"region {target[1]}. Run `{from_checkout('cloud module')}` first, with the same profile, "
            "region and --name-prefix. I changed nothing."
        )
    return record


def _screen(
    run: Run, who: identity.Identity, profile: str | None, extra: Any, app_lines: list[str]
) -> str:
    puts = extra.dashboard_puts
    lines = [
        "",
        f"Account {run.account}, region {run.region}, using {profile or 'the default credentials'} "
        f"({who.caller_arn}).",
        "",
        "The outputs are this install's: I checked them against the record `module` made and "
        "against what is in the account.",
        "",
        "I will do these things. None of them changes anything your stack owns:",
    ]
    if extra.user_missing:
        lines.append(
            f"  Login: create the user {run.email}. Cognito emails it a temporary password."
        )
    if puts:
        noun = "file" if puts == 1 else "files"
        lines.append(f"  Dashboard: upload {puts} {noun}.")
    if extra.invalidate:
        lines.append("  Dashboard cache: clear it, since the last upload was not followed by one.")
    if extra.api_stale:
        lines.append(
            "  API settings: the API's environment changed, so I publish its function again and "
            "move the live alias to it, with a health check and a rollback."
        )
    env_line = _env_line(run, extra)
    if env_line:
        lines.append(f"  {env_line}")
    lines += app_lines
    lines += [
        f"  Worker: then I look at it, and wait for its first beat for up to "
        f"{WAIT_SECONDS // 60} minutes if it has not beaten yet. Ctrl-C then is safe; run me "
        "again to look again.",
        "",
        "Cost: nothing this makes bills by the hour or the month. The login and the dashboard "
        "files are charged only for use, by Cognito, S3 and CloudFront.",
        "",
        "Nothing has been changed in AWS so far.",
    ]
    return "\n".join(lines)


def _other_release(
    source: Source, connection: Connection, bucket_name: str, account: str, made: str, head: str
) -> str:
    if source.installed:
        version = commits.versions(connection, bucket_name, account).get(made)
        return sentences.other_release(made, version, head)
    return (
        f"This checkout is at {head[:12]}, and the block was made from {made[:12]}. "
        "The dashboard I would build must match the API the block made, so check out that "
        f"commit (git checkout {made}) and run me again. I changed nothing."
    )


def _finish_run(
    options: FinishOptions,
    text: str,
    stand_in: StandIn | None,
    environ: Mapping[str, str],
    base: Path,
) -> int:
    refuse_endpoint_variables(environ)
    plain = without_aws(environ)
    values = finish_outputs.parse(text)
    source = sources.find(base)
    source.require(plain, ("node", "npm", "git", "uv", "zip"))
    prefix = _prefix(options)
    connection = Connection(options.profile, _region(options, environ), stand_in)
    who = identity.resolve(connection)
    s3 = connection.client("s3")
    name = bucket.name_for(who.account, connection.region, prefix)
    state = bucket.inspect(s3, name, who.account)
    target = (who.account, connection.region, prefix)
    if not state.exists:
        raise CloudError(
            f"There is no state bucket for the prefix {prefix} in account {who.account}, "
            f"region {connection.region}, so `module` has not been run here. Run "
            f"`{from_checkout('cloud module')}` first. I changed nothing."
        )
    bucket.require_safe(state)
    record = _record(s3, name, target)
    prompts.refuse_stored_month_limit(record.month_limit_usd, worker_screen.limit_command(prefix))
    head = source.head(plain)
    if head != record.release:
        raise CloudError(
            _other_release(source, connection, name, who.account, record.release, head)
        )
    if not (stand_in and stand_in.allow_dirty_checkout):
        source.require_clean(plain)
    outputs = finish_outputs.check_forms(values, record)
    finish_outputs.check_account(
        connection, outputs, record, commits.load(connection, name, who.account)
    )
    forward.require_not_older(
        connection,
        source,
        plain,
        name,
        who.account,
        {part: outputs[output]["value"] for part, output in STACK_FUNCTIONS.items()},
        head,
        connection.client("ssm"),
    )
    outputs["cli_env"] = {
        "value": finish_outputs.settings_text(
            {name: item["value"] for name, item in outputs.items()}
        )
    }
    layout = Layout.for_target(base, who.account, connection.region, prefix)
    layout.create()
    held = Worker(record.release, record.zone, record.instance_type, record.data_volume_gb)
    run = Run(
        source,
        base,
        connection,
        who,
        layout,
        environ,
        prefix,
        record.owner_email,
        record.month_limit_usd,
        name,
        held,
    )
    say("Building the dashboard. This changes nothing in AWS.")
    reuse = bool(stand_in and stand_in.reuse_build)
    dist = source.dashboard(plain, reuse=reuse)
    extra = preview.read_outputs(run, outputs, dist)
    if extra.api_stale:
        republish.require_sound(connection, outputs["api_function_name"]["value"])
    app_lines = github_step.screen_lines(connection.client("ssm"), options.app)
    app_to_do = _app_needs_asking(connection, options.app)
    quiet = not (
        extra.dashboard_puts
        or extra.user_missing
        or extra.invalidate
        or extra.api_stale
        or _env_line(run, extra)
        or app_to_do
    )
    if quiet:
        layout.harden()
        health = (
            outputs["api_url"]["value"]
            if stand_in is None
            else (stand_in.health_url or "").removesuffix("/health")
        )
        if health:
            login.check_health(health)
        say(f"Nothing to change: relay is already finished at {outputs['dashboard_url']['value']}")
        return _close(run, outputs, options, new_login=False, worked=False)
    say(
        _screen(
            run,
            who,
            options.profile or environ.get("AWS_PROFILE"),
            extra,
            app_lines,
        )
    )
    if not _ask_yes(options.outputs or "", app_to_do):
        say("You didn't type yes, so I changed nothing.")
        return 1
    _recheck(run)
    unpublished: CloudError | None = None
    try:
        worker_step.put_settings_live(run, outputs)
    except CloudError as error:
        unpublished = error
    _stop(run, "published")
    new_login = _finish_login(run, outputs)
    _deploy_dashboard(run, outputs, dist)
    _save_env(run, outputs)
    return _close(
        run,
        outputs,
        options,
        new_login=new_login,
        unpublished=unpublished,
        notices=_pending_notices(connection, who, record),
    )


def _close(
    run: Run,
    outputs: Mapping[str, Any],
    options: FinishOptions,
    *,
    new_login: bool,
    unpublished: CloudError | None = None,
    worked: bool = True,
    notices: bool = False,
) -> int:
    """The App step, the summary and the wait, which end `finish` whether or not it had work."""
    app = github_step.run_step(run, options.app)
    if worked:
        _finish(run, outputs, new_login=new_login, new_topic=notices, app=app)
    else:
        say("")
        for line in github_step.closing(app):
            say(line)
    if app.stop is not None:
        if unpublished is not None:
            say(str(unpublished))
        _stopped(run, outputs, app, closed=True)
    try:
        waited = worker_step.wait_for_beat(run, outputs)
    except CloudError:
        if unpublished is not None:
            say(str(unpublished))
        raise
    if unpublished is not None:
        raise unpublished
    next_steps.say_next(run, outputs, new_login=new_login)
    return 130 if not waited else 1 if app.failed else 0
