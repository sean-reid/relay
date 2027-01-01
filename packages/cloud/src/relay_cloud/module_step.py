"""`module`: what the owner of their own Terraform or OpenTofu stack needs before the relay module
can be applied there. It makes the state bucket `up` makes, stores the provider key, uploads the
two packages to the bucket, and prints the module block with the inputs filled in.

Nothing in AWS changes before the owner types yes. Run again, it only reads and prints the same
block."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_cloud import (
    artifacts,
    bucket,
    build,
    existing,
    finish_command,
    identity,
    module_block,
    module_record,
    preview,
    prompts,
    provider_key,
    screen,
    sentences,
    signals,
    sources,
    stack_owner,
    tools,
    worker_screen,
    worker_step,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.costs import cost_lines
from relay_cloud.errors import CloudError
from relay_cloud.layout import Layout, home_directory
from relay_cloud.module_record import Record
from relay_cloud.plans import Plan
from relay_cloud.prices import BUDGET_USD, Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.steps import (
    Options,
    _answers,
    _prefix,
    _recheck,
    _region,
    _settle_bucket,
    _stop,
    take_key_out_of_the_environment,
    without_variable,
)
from relay_cloud.worker_screen import KEY_KEEP, KEY_REPLACE, KEY_STORE, WorkerFacts

CLOSING = f"Apply it as usual, then{sentences.from_this_checkout()} run:"


@dataclass(frozen=True)
class ModuleOptions(Options):
    out: Path | None = None


@dataclass(frozen=True)
class Work:
    """What this run would change. With none of it, the run only reads and prints."""

    bucket_plan: Plan | None
    saved: Path | None
    left: list[str]
    upload: tuple[Path, Path] | None
    key: str


def module(
    options: ModuleOptions,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    if environ is None:
        environ = take_key_out_of_the_environment(options.provider_key_env)
    previous = os.umask(0o077)
    try:
        with signals.ending_on_hangup():
            return _module(options, stand_in, environ, base or home_directory())
    finally:
        os.umask(previous)


def _require_new(
    found: existing.Found, record: Record | None, target: tuple[str, str, str]
) -> None:
    if record is None:
        existing.refuse_if_not_ours(found, None, None, target)


EDIT_IN_THE_BLOCK = {
    "--email": (
        "To change the address, edit owner_email in your block and apply it. The notice "
        "subscriptions are replaced, and the new address has to confirm them. The login `finish` "
        "made keeps the old address."
    ),
    "--month-limit-usd": (
        "To change the limit, edit month_limit_usd in your block and apply it. The worker keeps "
        "its own limit, which `{limit}` changes."
    ),
}


def _differs(
    flag: str, given: str, held: str, applied: bool, bucket: str, prefix: str
) -> CloudError:
    if applied:
        return CloudError(
            f"{flag} {given} is not what the block was made with ({held}), and your stack has "
            f"applied it. I changed nothing, and I won't print another block for this install. "
            f"{EDIT_IN_THE_BLOCK[flag].format(limit=worker_screen.limit_command(prefix))} The name prefix, the region and the account can't be "
            "changed in an install: remove it first, or use another --name-prefix for a new one."
        )
    return CloudError(
        f"{flag} {given} is not what the block was made with ({held}), and nothing of it is in "
        f"the account yet. I changed nothing. {module_record.start_over(bucket)}"
    )


def _same_answers(options: ModuleOptions, record: Record, found: existing.Found) -> None:
    for flag, given, held in (
        ("--email", options.email, record.owner_email),
        ("--month-limit-usd", options.month_limit_usd, record.month_limit_usd),
    ):
        if given is not None and given != held:
            raise _differs(
                flag, given, held, bool(found.owned()), record.state_bucket, record.name_prefix
            )


def _refuse_recorded_limit(record: Record, applied: bool) -> None:
    """`limit` needs an applied stack, so before that the way out is to start over."""
    if applied:
        command = worker_screen.limit_command(record.name_prefix)
        prompts.refuse_stored_month_limit(
            record.month_limit_usd,
            command,
            " If your stack's apply has not finished, set month_limit_usd and "
            "worker_month_limit_usd above zero in your block and apply it.",
        )
    elif prompts.month_limit_problem(record.month_limit_usd) is not None:
        raise CloudError(
            f"The month limit stored in the state bucket is {record.month_limit_usd!r}, and the "
            "worker's loop can't start with it. I changed nothing. "
            f"{module_record.start_over(record.state_bucket)}"
        )


def _megabytes(path: Path) -> str:
    return f"{path.stat().st_size / 1048576:.1f} MB"


def _screen(
    run: Run,
    who: identity.Identity,
    profile: str | None,
    work: Work,
    facts: WorkerFacts,
    plan: Plan,
) -> str:
    lines = [
        "",
        f"Account {run.account}, region {run.region}, using {profile or 'the default credentials'} "
        f"({who.caller_arn}).",
        "",
        "I will make these changes, which are everything this command does in AWS:",
    ]
    if work.bucket_plan is not None and not work.bucket_plan.empty:
        lines.append(
            f"  State bucket: {run.bucket}, versioned, encrypted and private "
            f"({len(work.bucket_plan.of('create'))} to create). "
            "It holds the packages below and the record of your answers."
        )
    else:
        lines.append(f"  State bucket: {run.bucket} is already there, and I keep to it.")
    if work.upload is not None:
        package, broker = work.upload
        lines += [
            f"  API package: upload it ({_megabytes(package)}) to the bucket, in parts.",
            f"  Token function package: upload it ({_megabytes(broker)}) the same way.",
            f"  Record: save your answers, with no secret, as {module_record.KEY} in the bucket.",
        ]
    if plan.types:
        lines += ["", "What the block will create when you apply it, in your own stack:"]
        lines += screen.groups(plan)
    lines += worker_screen.lines(facts, by_up=False)
    lines += [
        "",
        "The bucket and the packages stay after the module is applied, and nothing removes them. "
        "The functions are made from those objects, and the bucket is yours to delete when you "
        "take relay out.",
        "",
        "Cost, of this command and of the block when you apply it:",
        *[f"  {line}" for line in costs_of(work, plan, facts, run.region)],
        "",
        *worker_screen.limits(run.email, run.month_limit, plan, kept=False, prefix=run.prefix),
        "",
        "Nothing has been changed in AWS so far.",
    ]
    return "\n".join(lines)


def costs_of(work: Work, plan: Plan, facts: WorkerFacts, region: str) -> list[str]:
    plans = [p for p in (work.bucket_plan, plan) if p is not None]
    return [
        *cost_lines(plans, frozenset(worker_screen.MACHINE_TYPES)),
        *worker_screen.cost(facts, plan, region),
    ]


def _write_block(record: Record, options: ModuleOptions) -> None:
    out = options.out
    then = finish_command.command(
        profile=options.profile, region=options.region, prefix=record.name_prefix
    )
    text = module_block.render(record)
    if out is None:
        say("")
        say("Paste this into your Terraform or OpenTofu stack:")
        say("")
        say(text)
        say(CLOSING)
        say(f"  {then}")
        return
    try:
        with out.open("x") as handle:
            handle.write(text)
    except FileExistsError:
        raise CloudError(f"{out} already exists, and I never overwrite a file.") from None
    except OSError as error:
        raise CloudError(f"I couldn't write {out}: {error.strerror}.") from None
    say(f"Wrote the block to {out}. Paste it into your stack and apply it as usual,")
    say(f"then{sentences.from_this_checkout()} run:")
    say(f"  {then}")


def _module(
    options: ModuleOptions, stand_in: StandIn | None, given: Mapping[str, str], base: Path
) -> int:
    refuse_endpoint_variables(given)
    if options.month_limit_usd is not None:
        prompts.refuse_month_limit(options.month_limit_usd, "--month-limit-usd")
    if options.out is not None:
        if options.out.exists():
            raise CloudError(f"{options.out} already exists, and I never overwrite a file.")
        if not options.out.parent.is_dir():
            raise CloudError(
                f"The folder {options.out.parent} is not there, so I can't write {options.out}. "
                "I changed nothing."
            )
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
    layout = Layout.for_target(base, who.account, connection.region, prefix)
    layout.create()
    resuming = state.exists and (layout.root / "bootstrap" / "terraform.tfstate").exists()
    if not resuming:
        bucket.require_safe(state)
    target = (who.account, connection.region, prefix)
    record = module_record.read(s3, name, target) if state.exists else None
    if state.exists:
        stack_owner.refuse_if_up_owns(s3, name, who.account, "module")
    found = existing.look(connection, prefix)
    _require_new(found, record, target)
    if record is not None:
        _same_answers(options, record, found)
        _refuse_recorded_limit(record, bool(found.owned()))
        email, limit = record.owner_email, record.month_limit_usd
        held = Worker(record.release, record.zone, record.instance_type, record.data_volume_gb)
        chosen = worker_step.Chosen(held, False, record.release)
    else:
        email, limit = _answers(options, None)
        chosen = worker_step.choose(connection, source, plain, None, None, stand_in)
    secret, there = provider_key.obtain(
        connection.client("ssm"),
        variable=options.provider_key_env,
        replace=options.replace_provider_key,
        environ=given,
    )
    mode = KEY_KEEP if secret is None else KEY_REPLACE if there else KEY_STORE
    run = Run(
        source, base, connection, who, layout, environ, prefix, email, limit, name, chosen.worker
    )
    if record is not None and secret is None and state.exists:
        bucket.require_safe(state)
        _write_block(record, options)
        return 0
    packages = _packages(source, plain, stand_in)
    bucket_plan: Plan | None = None
    saved: Path | None = None
    left: list[str] = []
    if preview.bootstrap_needed(run, state):
        bucket_plan, saved, left = preview.plan_bootstrap(run)
    work = Work(bucket_plan, saved, left, packages if record is None else None, mode)
    facts = WorkerFacts(chosen.worker, False, chosen.head, mode, chosen.quota, chosen.in_use)
    say("Planning what the block would create. This only reads.")
    plan, _ = preview.plan_platform(run, packages[0], packages[1], state=None)
    say(_screen(run, who, options.profile or given.get("AWS_PROFILE"), work, facts, plan))
    if not prompts.confirm():
        say("You didn't type yes, so I changed nothing.")
        return 1
    _recheck(run)
    stack_owner.refuse_if_up_owns(s3, name, who.account, "module")
    if record is None:
        recorded = module_record.read(s3, name, target)
        if recorded is not None and (recorded.owner_email, recorded.month_limit_usd) != (
            email,
            limit,
        ):
            raise CloudError(
                "Another run of this command recorded different answers first "
                f"({recorded.owner_email}, ${recorded.month_limit_usd} a month). I changed "
                "nothing. Run me again to print its block, with the same answers."
            )
        if recorded is not None:
            say(
                "Another run of this command recorded its answers while you were reading. Its block:"
            )
            _write_block(recorded, options)
            return 0
    if bucket_plan is not None:
        _settle_bucket(run, saved, bucket_plan, left)
    _stop(run, "bucket")
    stack_owner.claim(s3, name, who.account, stack_owner.MODULE, "module")
    made = _upload_and_record(run, s3, packages if record is None else None, record, chosen)
    _stop(run, "record")
    _recheck(run)
    worker_step.store_key(run, secret, replace=mode == KEY_REPLACE)
    _stop(run, "secrets")
    run.layout.harden()
    _write_block(made, options)
    return 0


def _upload_and_record(
    run: Run,
    s3: Any,
    packages: tuple[Path, Path] | None,
    record: Record | None,
    chosen: worker_step.Chosen,
) -> Record:
    if record is not None or packages is None:
        assert record is not None
        return record
    package, broker = packages
    patient = run.connection.client("s3", patient=True)
    key, version = artifacts.upload(patient, run.bucket, package, run.account)
    broker_key, broker_version = artifacts.upload(
        patient, run.bucket, broker, run.account, name="relay-broker"
    )
    _stop(run, "packages")
    made = Record(
        account=run.account,
        region=run.region,
        name_prefix=run.prefix,
        owner_email=run.email,
        month_limit_usd=run.month_limit,
        controller_principal_arn=run.identity.principal_arn,
        state_bucket=run.bucket,
        release=chosen.worker.release,
        zone=chosen.worker.zone,
        instance_type=chosen.worker.instance_type,
        data_volume_gb=chosen.worker.data_volume_gb,
        budget_usd=BUDGET_USD,
        lifecycle_schedule_enabled=True,
        api_artifact={"s3_bucket": run.bucket, "s3_key": key, "s3_object_version": version},
        broker_artifact={
            "s3_bucket": run.bucket,
            "s3_key": broker_key,
            "s3_object_version": broker_version,
        },
    )
    kept = module_record.write(s3, made)
    if kept != made:
        raise CloudError(
            f"Another run of this command recorded different answers first. I changed nothing "
            f"more. Run me again to print its block, or {module_record.start_over(run.bucket)}"
        )
    return made


def _packages(
    source: Source, plain: Mapping[str, str], stand_in: StandIn | None
) -> tuple[Path, Path]:
    say("Building the API package and the token function's package. This changes nothing in AWS.")
    reuse = bool(stand_in and stand_in.reuse_build)
    return build.package_api(source, plain, reuse=reuse), build.package_broker(
        source, plain, reuse=reuse
    )
