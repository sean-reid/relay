"""`up`, in order. Nothing in AWS changes before the owner types yes."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from relay_cloud import (
    advice,
    artifacts,
    bucket,
    build,
    commits,
    domain_step,
    envfile,
    existing,
    forward,
    github_step,
    hourly_limit,
    identity,
    limit_places,
    login,
    next_steps,
    plans,
    preview,
    prompts,
    provider_key,
    removal,
    republish,
    screen,
    settings,
    signals,
    sources,
    stack_owner,
    states,
    tools,
    worker_screen,
    worker_size,
    worker_step,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.errors import CloudError
from relay_cloud.inventory import parse
from relay_cloud.layout import Layout, home_directory
from relay_cloud.parts import API, BROKER
from relay_cloud.plans import Plan
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_cloud.target import region_for
from relay_cloud.worker_screen import KEY_KEEP, KEY_REPLACE, KEY_STORE, WorkerFacts
from relay_domain.commandline import from_checkout


@dataclass(frozen=True)
class Options:
    profile: str | None = None
    region: str | None = None
    email: str | None = None
    name_prefix: str = "relay"
    month_limit_usd: str | None = None
    provider_key_env: str | None = None
    replace_provider_key: bool = False
    app: github_step.AppOptions = field(default_factory=github_step.AppOptions)
    dashboard_domain: str | None = None
    worker_instance_type: str | None = None
    worker_volume_gb: str | None = None
    advice_repository: tuple[str, ...] = ()
    clear_advice_repositories: bool = False
    github_hourly_limit: str | None = None
    advice_all_repositories: bool | None = None
    no_advice_repository: tuple[str, ...] = ()
    clear_no_advice_repositories: bool = False
    advice_daily_limit: str | None = None

    @property
    def advice_given(self) -> advice.Given:
        return advice.given(
            list(self.advice_repository),
            self.clear_advice_repositories,
            self.advice_all_repositories,
            list(self.no_advice_repository),
            self.clear_no_advice_repositories,
            self.advice_daily_limit,
        )

    @property
    def size_given(self) -> worker_size.Given:
        return worker_size.Given(self.worker_instance_type, self.worker_volume_gb)


def _region(options: Options, environ: Mapping[str, str]) -> str:
    return region_for(options.profile, options.region, environ)


def _recheck(run: Run) -> None:
    again = identity.current_account(run.connection)
    if again != run.account:
        raise CloudError(
            f"The profile now answers as account {again}, and you read account "
            f"{run.account} on the screen. I changed nothing. Run me again."
        )


def _stop(run: Run, step: str) -> None:
    if run.stand_in is not None:
        run.stand_in.reached(step)


def _settle_bucket(run: Run, saved: Path | None, previewed: Plan, left: list[str]) -> None:
    """Makes or finishes the state bucket when there is anything to do, and always makes the
    private files private and checks that the bucket is there and safe, so a run that resumes
    with nothing left to plan still does."""
    if saved is None:
        say("Finishing the state bucket.")
        preview.finish_bootstrap(run, previewed, left)
    elif not previewed.empty:
        say("Creating the state bucket.")
        preview.apply_bootstrap(run, saved)
    run.layout.harden()
    state = bucket.inspect(run.connection.client("s3"), run.bucket, run.account)
    if not state.exists:
        raise CloudError(f"The state bucket {run.bucket} is still not there. Run me again.")
    bucket.require_safe(state)


def _move_addresses(run: Run) -> None:
    say(preview.MOVES_SAID)
    preview.apply_moves(run)
    _stop(run, "moves")
    say(preview.MOVES_DONE)


def _apply_platform(
    run: Run,
    s3: Any,
    packages: tuple[Path, Path],
    secret: provider_key.Secret | None,
    replace_key: bool,
    previewed: Plan,
    left: list[str],
    *,
    apply_anyway: bool = False,
) -> dict[str, Any]:
    package, broker = packages
    stack_owner.claim(s3, run.bucket, run.account, stack_owner.UP, "up")
    patient = run.connection.client("s3", patient=True)
    key, version = artifacts.upload(patient, run.bucket, package, run.account)
    broker_key, broker_version = artifacts.upload(
        patient, run.bucket, broker, run.account, name="relay-broker"
    )
    _stop(run, "packages")
    worker = run.worker
    before = settings.read(s3, run.bucket, run.account)
    stored = settings.Settings(
        account=run.account,
        region=run.region,
        name_prefix=run.prefix,
        owner_email=run.email,
        month_limit_usd=run.month_limit,
        worker_enabled=worker is not None,
        worker_release=worker.release if worker else "",
        worker_zone=worker.zone if worker else "",
        dashboard_domain=run.dashboard_domain,
        dashboard_domain_live=bool(
            before
            and before.dashboard_domain == run.dashboard_domain
            and before.dashboard_domain_live
        ),
        worker_instance_type=worker.instance_type if worker else "",
        worker_data_volume_gb=worker.data_volume_gb if worker else 0,
        advice_repositories=list(run.advice_repositories),
        broker_hourly_limit=run.hourly_limit,
    ).with_scope(run.advice_scope)
    if before != stored:
        settings.write(s3, run.bucket, stored)
    _stop(run, "settings")
    worker_step.store_key(run, secret, replace=replace_key)
    _stop(run, "secrets")
    runner = preview.prepare_platform(run, real=True)
    for address in left:
        runner.untaint(address)
    artifact = {"s3_bucket": run.bucket, "s3_key": key, "s3_object_version": version}
    broker_artifact = {
        "s3_bucket": run.bucket,
        "s3_key": broker_key,
        "s3_object_version": broker_version,
    }
    variables = run.write_json(
        "platform.tfvars.json", run.platform_variables(artifact, broker_artifact)
    )
    out = run.layout.root / "platform.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the install")
    plans.require_same(
        previewed,
        plans.summarize(shown),
        cleared=left,
        replaceable=domain_step.replaceable(run),
    )
    if not previewed.empty or apply_anyway:
        say("Applying the plan.")
        runner.apply(out, what="applying the plan")
    run.layout.harden()
    _stop(run, "apply")
    return runner.outputs()


def _go_live(
    run: Run, s3: Any, packages: tuple[Path, Path], outputs: Mapping[str, Any]
) -> dict[str, Any]:
    """Waits for the certificate, then applies the platform with the host name live."""
    stand_in = run.stand_in
    say(
        "Waiting for ACM to issue the certificate, checking every 15 seconds for up to 30 "
        "minutes. Ctrl-C is safe: when you run me again I pick up here."
    )
    domain_step.wait_for_certificate(
        run.connection,
        domain_step.certificate_arn(outputs),
        run.dashboard_domain,
        seconds=(stand_in and stand_in.certificate_wait_seconds) or domain_step.WAIT_SECONDS,
        poll=(stand_in and stand_in.certificate_poll_seconds) or domain_step.POLL_SECONDS,
    )
    _stop(run, "certificate")
    _recheck(run)
    stack_owner.refuse_if_a_stack_owns(s3, run.bucket, run.account, "up")
    live = domain_step.go_live(run, s3, packages)
    _stop(run, "live")
    return live


def _check_certificate(
    run: Run,
    s3: Any,
    packages: tuple[Path, Path],
    outputs: Mapping[str, Any],
    notes: list[CloudError | str | None],
) -> dict[str, Any]:
    """The certificate check, which says what the run could not do before it if it stops."""
    try:
        return domain_step.prepare_certificate(run, s3, packages, outputs)
    except CloudError:
        for note in notes:
            if note:
                say(str(note))
        raise


def _finish_login(run: Run, outputs: Mapping[str, Any]) -> bool:
    _recheck(run)
    pool = outputs["user_pool_id"]["value"]
    created = login.ensure_user(run.connection.client("cognito-idp"), pool, run.email)
    if created:
        say(f"Created the login {run.email}. Cognito emails it a temporary password.")
    _stop(run, "login")
    return created


def _deploy_dashboard(run: Run, outputs: Mapping[str, Any], dist: Path) -> None:
    _recheck(run)
    listing = run.write_json("outputs.json", dict(outputs))
    env = run.connection.dashboard_env(run.environ)
    puts, skipped, _ = build.deploy_dashboard(run.source, env, listing, dist, dry_run=False)
    say(f"Dashboard: {puts} uploaded, {skipped} already there.")
    _stop(run, "dashboard")
    if run.stand_in is None:
        login.check_health(outputs["api_url"]["value"])
    else:
        say("The API health check is only for real AWS; skipped.")


def _save_env(run: Run, outputs: Mapping[str, Any], *, missing_note: bool = False) -> Path:
    path, outcome = envfile.save(outputs["cli_env"]["value"], run.base, run.env_tag)
    if outcome == envfile.BESIDE:
        say(
            f"You already have a different {run.base / 'env'}, so I left it alone and wrote {path}."
        )
        say(f"To use this deployment: cp {path} {run.base / 'env'}")
    elif outcome == envfile.WRITTEN:
        say(f"{path} was missing, so I wrote it." if missing_note else f"Wrote {path}.")
    _stop(run, "env")
    return path


def _finish(
    run: Run,
    outputs: Mapping[str, Any],
    *,
    new_login: bool,
    new_topic: bool,
    app: github_step.Step,
) -> None:
    say("")
    say(f"Dashboard: {outputs['dashboard_url']['value']}")
    if new_login:
        say(f"Sign in as {run.email} with the temporary password Cognito emailed you.")
    else:
        say(f"Sign in as {run.email}.")
    if new_topic:
        say(f"Confirm the subscription emails AWS sent to {run.email} to receive notices.")
    for line in github_step.closing(app):
        say(line)


def _stopped(
    run: Run, outputs: Mapping[str, Any], app: github_step.Step, *, closed: bool = False
) -> None:
    """A signal in the App step: the closing lines still print, the wait for the worker is
    skipped, and the signal ends the run."""
    if not closed:
        _finish(run, outputs, new_login=False, new_topic=False, app=app)
    say("I skipped the wait for the worker's first beat, because you stopped me.")
    worker_step.say_state(run, outputs)
    assert app.stop is not None
    raise app.stop


def _env_line(run: Run, extra: Any) -> str | None:
    if extra is None:
        return f"Settings file: write {run.base / 'env'}, or a file beside it if you already have a different one."
    path, how = envfile.outcome(extra.outputs["cli_env"]["value"], run.base, run.env_tag)
    if how == envfile.CURRENT:
        return None
    return f"Settings file: write {path}."


def _prefix(options: Options) -> str:
    return prompts.ask(
        "Name prefix",
        "--name-prefix",
        prompts.PREFIX,
        "3 to 12 lowercase letters, digits or hyphens, starting with a letter, "
        "without aws, amazon or cognito in it",
        given=options.name_prefix,
    )


def _answers(options: Options, stored: Any) -> tuple[str, str]:
    """The email and month limit, from the flags, else what an earlier run stored (anything with
    owner_email and month_limit_usd), else a question."""
    email = prompts.ask(
        "Your email address",
        "--email",
        prompts.EMAIL,
        "an email address",
        given=options.email or (stored.owner_email if stored else None),
    )
    given = options.month_limit_usd
    if given is not None:
        prompts.refuse_month_limit(given, "--month-limit-usd")
    elif stored:
        given = stored.month_limit_usd
        prompts.refuse_stored_month_limit(
            given,
            worker_screen.limit_command(options.name_prefix),
            f" If `{from_checkout('cloud up')}` never finished this install, give it --month-limit-usd instead.",
        )
    limit = prompts.ask(
        "Monthly limit on model spend, in USD",
        "--month-limit-usd",
        lambda figure: prompts.month_limit_problem(figure) is None,
        "an amount above zero such as 5 or 12.50",
        given=given,
        default=prompts.DEFAULT_MONTH_LIMIT,
    )
    return email, limit


def _refuse_worker_parameter(connection: Connection, prefix: str) -> None:
    """An apply leaves the parameter as it is, so no flag of this command can fix it."""
    held = limit_places.read_worker(connection)
    if not isinstance(held, str):
        return
    problem = prompts.month_limit_problem(held)
    if problem is None:
        return
    raise CloudError(
        f"The worker's limit in {limit_places.PARAMETER} is {held!r}, which is {problem}, and the "
        "worker's loop can't start with it. I changed nothing. Run "
        f"`{worker_screen.limit_command(prefix)}` with an amount above zero. If "
        f"`{from_checkout('cloud up')}` never finished this install, set the parameter in the "
        "Parameter Store console first."
    )


def _cancelled_removal(s3: Any, name: str, account: str, exists: bool) -> removal.Held | None:
    """A removal that was cancelled is set right by this run, which then deletes its marker. One
    that was not, or whose marker can't be read, stops the run."""
    if not exists or not settings.removal_started(s3, name, account):
        return None
    try:
        held = removal.read_held(s3, name, account)
    except CloudError:
        held = None
    if held is not None and held.marker.cancelled_at and not held.marker.deleting_since:
        return held
    raise CloudError(
        f"A removal of this install is half done in account {account}. I changed nothing. "
        f"{removal.way_on(held.marker if held else None)} Then I can set it up again."
    )


def _clear_marker(s3: Any, name: str, account: str, held: removal.Held | None) -> None:
    """Deletes the marker of a cancelled removal once the apply has worked."""
    if held is None:
        return
    try:
        removal.remove(s3, name, account, held)
    except removal.MarkerChanged:
        raise CloudError(
            "The platform is set up again, but a removal was started again while I was working, "
            f"so I left its marker. Run `{from_checkout('cloud status')}`."
        ) from None
    say("The cancelled removal's marker is deleted.")


def up(
    options: Options,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    options = replace(
        options, app=github_step.check(options.app, interactive=prompts.interactive())
    )
    if environ is None:
        environ = take_key_out_of_the_environment(options.provider_key_env)
    previous = os.umask(0o077)
    try:
        with signals.ending_on_hangup():
            return _up(options, stand_in, environ, base or home_directory())
    finally:
        os.umask(previous)


def take_key_out_of_the_environment(variable: str | None) -> dict[str, str]:
    """The environment as it was, for reading the key from; the process itself no longer has the
    variable, so nothing it starts can inherit it."""
    environ = dict(os.environ)
    if variable:
        os.environ.pop(variable, None)
    return environ


def without_variable(environ: Mapping[str, str], name: str | None) -> dict[str, str]:
    """The environment every child process gets: the variable that holds the provider key is not
    in it."""
    return {k: v for k, v in environ.items() if k != name}


def _up(options: Options, stand_in: StandIn | None, given: Mapping[str, str], base: Path) -> int:
    refuse_endpoint_variables(given)
    worker_size.validate(options.size_given)
    advice.validate(options.advice_given)
    hourly_limit.parse(options.github_hourly_limit)
    if options.month_limit_usd is not None:
        prompts.refuse_month_limit(options.month_limit_usd, "--month-limit-usd")
    environ = without_variable(given, options.provider_key_env)
    plain = without_aws(environ)
    source = sources.find(base)
    source.require(plain)
    tools.check_tofu(source, plain)
    if not (stand_in and stand_in.allow_dirty_checkout):
        source.require_clean(plain)
    prefix = _prefix(options)
    connection = Connection(options.profile, _region(options, environ), stand_in)
    who = identity.resolve(connection)
    s3 = connection.client("s3")
    name = bucket.name_for(who.account, connection.region, prefix)
    state = bucket.inspect(s3, name, who.account)
    cancelled = _cancelled_removal(s3, name, who.account, state.exists)
    layout = Layout.for_target(base, who.account, connection.region, prefix)
    layout.create()
    resuming = state.exists and (layout.root / "bootstrap" / "terraform.tfstate").exists()
    if not resuming:
        bucket.require_safe(state)
    if state.exists:
        stack_owner.refuse_if_a_stack_owns(s3, name, who.account, "up")
    stored = settings.read(s3, name, who.account) if state.exists else None
    platform_state = settings.state_text(s3, name, who.account) if state.exists else None
    found = existing.look(connection, prefix)
    target = (who.account, connection.region, prefix)
    existing.refuse_if_not_ours(found, stored, platform_state, target)
    email, limit = _answers(options, stored)
    if stored is not None and stored.worker_enabled:
        _refuse_worker_parameter(connection, prefix)
    domain, live = domain_step.settle(options.dashboard_domain, stored, platform_state)
    was = stored.advice_repositories if stored else []
    listed = advice.settle(options.advice_given, was)
    scope_was = stored.advice_scope if stored else advice.Scope()
    scope = advice.settle_scope(options.advice_given, scope_was)
    hourly_was = stored.broker_hourly_limit if stored else hourly_limit.DEFAULT
    hourly = hourly_limit.settle(options.github_hourly_limit, hourly_was)
    chosen = worker_step.choose(
        connection, source, plain, stored, platform_state, stand_in, options.size_given
    )
    if platform_state is not None:
        forward.require_not_older(
            connection,
            source,
            plain,
            name,
            who.account,
            commits.function_names(parse(platform_state)),
            chosen.head,
            connection.client("ssm") if states.worker_of(platform_state)["machine"] else None,
        )
    secret, there = provider_key.obtain(
        connection.client("ssm"),
        variable=options.provider_key_env,
        replace=options.replace_provider_key,
        environ=given,
    )
    mode = KEY_KEEP if secret is None else KEY_REPLACE if there else KEY_STORE
    run = Run(
        source,
        base,
        connection,
        who,
        layout,
        environ,
        prefix,
        email,
        limit,
        name,
        chosen.worker,
        domain,
        live,
        tuple(listed),
        hourly,
        scope,
    )
    say(
        "Building the API package, the token function's package and the dashboard. "
        "This changes nothing in AWS."
    )
    reuse = bool(stand_in and stand_in.reuse_build)
    package = build.package_api(source, plain, reuse=reuse)
    broker = build.package_broker(source, plain, reuse=reuse)
    dist = source.dashboard(plain, reuse=reuse)
    say(
        "Planning. This only reads, with one exception: in an account that has never used "
        "Parameter Store, AWS creates its own managed key, free and permanent, when the plan "
        "looks it up."
    )
    bucket_plan: Plan | None = None
    saved: Path | None = None
    bucket_left: list[str] = []
    if preview.bootstrap_needed(run, state):
        bucket_plan, saved, bucket_left = preview.plan_bootstrap(run)
    has_state = platform_state is not None
    platform_plan, left = preview.plan_platform(run, package, broker, state=platform_state)
    if left:
        preview.prepare_platform(run, real=True)
    for planned in (bucket_plan, platform_plan):
        if planned is not None:
            plans.refuse_removals(planned, domain_step.replaceable(run))
    plans.refuse_unpublished(platform_plan)
    moves_only = has_state and not left and platform_plan.empty and bool(platform_plan.moved)
    extra = preview.inspect_existing(run, dist) if has_state else None
    puts = extra.dashboard_puts if extra else sum(f.is_file() for f in dist.rglob("*")) + 1
    missing = extra.user_missing if extra else True
    bucket_idle = bucket_plan is None or bucket_plan.empty
    stale = extra.invalidate if extra else False
    unfinished = [*bucket_left, *left]
    api_stale = plans.goes_live_by_republish(platform_plan) or bool(extra and extra.api_stale)
    if api_stale and extra:
        republish.require_sound(connection, extra.outputs["api_function_name"]["value"])
    late = (
        commits.late_in_state(
            connection,
            run.bucket,
            run.account,
            platform_state,
            {API: package, BROKER: broker},
            chosen.head,
            left,
        )
        if platform_state is not None
        else []
    )
    if late and not chosen.kept:
        raise commits.refuse_adding_a_worker(late, chosen.head)
    given_up = domain_step.stale_certificate(run, platform_state)
    only_dashboard = (
        bool(extra)
        and platform_plan.empty
        and bucket_idle
        and not unfinished
        and secret is None
        and given_up is None
    )
    rest_quiet = bool(
        platform_plan.empty
        and bucket_idle
        and extra
        and not (puts or missing or stale or unfinished or api_stale or secret)
        and not domain_step.pending(run)
        and given_up is None
    )
    if rest_quiet and moves_only:
        say(
            f"\nAccount {who.account}, region {connection.region}, using "
            f"{options.profile or environ.get('AWS_PROFILE') or 'the default credentials'} "
            f"({who.caller_arn}).\n\n  {plans.moves_line(platform_plan.moved)}\n\n"
            "Nothing has been changed in AWS so far."
        )
        if not prompts.confirm():
            say("You didn't type yes, so I changed nothing.")
            return 1
        _recheck(run)
        stack_owner.refuse_if_a_stack_owns(s3, name, who.account, "up")
        _move_addresses(run)
        platform_plan = replace(platform_plan, moved=0)
        moves_only = False
    if rest_quiet and extra and not platform_plan.moved:
        layout.harden()
        bucket.require_safe(state)
        if late:
            say(commits.say_late(late, chosen.head, extra.outputs["dashboard_url"]["value"]))
            return 1
        if run.stand_in is None:
            login.check_health(extra.outputs["api_url"]["value"])
        env_path = run.base / "env"
        _save_env(run, extra.outputs, missing_note=not env_path.exists())
        _clear_marker(s3, name, who.account, cancelled)
        say(
            f"Nothing to change: relay is already set up at {extra.outputs['dashboard_url']['value']}"
        )
        worker_step.say_kept(chosen)
        if stored is not None:
            kept = replace(
                stored,
                dashboard_domain_live=live,
                advice_repositories=list(listed),
                broker_hourly_limit=hourly,
            ).with_scope(scope)
            if kept != stored:
                settings.write(s3, name, kept)
        if run.dashboard_domain and run.dashboard_domain_live:
            domain_step.say_cname(run.dashboard_domain, extra.outputs)
        app = github_step.run_step(run, options.app)
        if app.stop is not None:
            _stopped(run, extra.outputs, app)
        say("")
        for line in github_step.closing(app):
            say(line)
        waited = worker_step.wait_for_beat(run, extra.outputs)
        next_steps.say_next(run, extra.outputs, new_login=False)
        return 130 if not waited else 1 if app.failed else 0
    if late:
        say(commits.note_late(late, chosen.head))
    say(
        screen.render(
            screen.Facts(
                account=who.account,
                region=connection.region,
                profile=options.profile or environ.get("AWS_PROFILE"),
                caller=who.caller_arn,
                prefix=prefix,
                email=email,
                month_limit=limit,
                state_bucket=name,
                bucket_plan=bucket_plan,
                plan=platform_plan,
                dashboard_files=puts,
                user_missing=missing,
                package_bytes=None if only_dashboard else package.stat().st_size,
                broker_bytes=None if only_dashboard else broker.stat().st_size,
                store_settings=not only_dashboard,
                invalidate=stale,
                env_line=_env_line(run, extra),
                finish=unfinished,
                worker=WorkerFacts(
                    chosen.worker,
                    chosen.kept,
                    chosen.head,
                    mode,
                    chosen.quota,
                    chosen.in_use,
                    chosen.vcpus,
                ),
                republish=api_stale,
                dashboard_domain=domain,
                dashboard_domain_live=live,
                advice=tuple(listed),
                advice_was=tuple(states.deployed_advice(platform_state, was)),
                advice_scope=scope,
                advice_scope_was=states.deployed_scope(platform_state, scope_was),
                token_limit=hourly,
                token_limit_was=states.deployed_limit(platform_state, hourly_was),
                app_lines=github_step.screen_lines(connection.client("ssm"), options.app),
            )
        )
    )
    if not prompts.confirm():
        say("You didn't type yes, so I changed nothing.")
        return 1
    _recheck(run)
    stack_owner.refuse_if_a_stack_owns(s3, name, who.account, "up")
    if moves_only:
        _move_addresses(run)
        platform_plan = replace(platform_plan, moved=0)
    if bucket_plan is not None:
        _settle_bucket(run, saved, bucket_plan, bucket_left)
    _stop(run, "bucket")
    _recheck(run)
    record_warning: str | None = None
    if not only_dashboard:
        try:
            if commits.add(
                connection,
                run.bucket,
                run.account,
                commits.package_hashes({API: package, BROKER: broker}, chosen.head),
                source=source,
                env=plain,
            ):
                say(commits.DAMAGED_LINE)
        except CloudError as error:
            record_warning = f"{error} The install itself is done. Run `{from_checkout('cloud update')}` to record it."
    outputs = (
        extra.outputs
        if only_dashboard and extra
        else _apply_platform(
            run,
            s3,
            (package, broker),
            secret,
            mode == KEY_REPLACE,
            platform_plan,
            left,
            apply_anyway=given_up is not None,
        )
    )
    _clear_marker(s3, name, who.account, cancelled)
    domain_step.drop_stale(run, given_up, outputs)
    if run.dashboard_domain_live and not (stored and stored.dashboard_domain_live):
        recorded = settings.read(s3, name, who.account)
        if recorded is not None:
            settings.write(s3, name, replace(recorded, dashboard_domain_live=True))
    unpublished: CloudError | None = None
    try:
        worker_step.put_settings_live(run, outputs)
    except CloudError as error:
        unpublished = error
    _stop(run, "published")
    new_login = _finish_login(run, outputs)
    _deploy_dashboard(run, outputs, dist)
    _save_env(run, outputs)
    if domain_step.pending(run):
        outputs = _check_certificate(
            run, s3, (package, broker), outputs, [unpublished, record_warning]
        )
    app = github_step.run_step(run, options.app)
    went_live = app.stop is None and domain_step.pending(run)
    if went_live:
        outputs = _go_live(run, s3, (package, broker), outputs)
        try:
            worker_step.put_settings_live(run, outputs)
        except CloudError as error:
            unpublished = unpublished or error
        _deploy_dashboard(run, outputs, dist)
        _save_env(run, outputs)
    _finish(run, outputs, new_login=new_login, new_topic=bool(platform_plan.emails()), app=app)
    if went_live or (run.dashboard_domain and run.dashboard_domain_live):
        domain_step.say_cname(run.dashboard_domain, outputs)
    if went_live:
        domain_step.say_worker(run, outputs)
    if record_warning:
        say(record_warning)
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
