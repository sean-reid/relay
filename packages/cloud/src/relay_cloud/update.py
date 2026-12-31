"""`update`, in order. Brings an install to this checkout's commit, every part to the same one,
and changes nothing in AWS before the owner types yes."""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, WaiterError

from relay_cloud import (
    advice,
    ancestry,
    artifacts,
    build,
    checkout,
    commits,
    domain_step,
    drain_wait,
    finish_outputs,
    hourly_limit,
    identity,
    install,
    lambdas,
    limits,
    module_digest,
    module_record,
    ownership,
    plans,
    preview,
    prompts,
    release,
    removal,
    settings,
    signals,
    stack_owner,
    states,
    survey,
    tools,
    update_screen,
    worker_release,
    worker_screen,
    worker_size,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory, Resource
from relay_cloud.layout import Layout, home_directory
from relay_cloud.parts import API, BROKER, FUNCTIONS
from relay_cloud.plans import Plan
from relay_cloud.prices import Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_cloud.status import REMOVAL
from relay_cloud.target import region_for
from relay_cloud.update_screen import Facts
from relay_domain.commandline import from_checkout

AGAIN = from_checkout("cloud update")
PACKAGERS = {API: build.package_api, BROKER: build.package_broker}
NEEDED = ("api_url", "table_name", "dashboard_bucket", "dashboard_distribution_id")


@dataclass(frozen=True)
class Options:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    allow_older: bool = False
    outputs: str | None = None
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


@dataclass(frozen=True)
class Basis:
    """What `update` needs to know of an install, from its state or from its stack's outputs."""

    inventory: Inventory
    names: dict[str, str]
    email: str
    month_limit: str
    worker: Worker | None
    recorded: str
    installed: str | None
    state: str | None
    outputs: dict[str, Any] | None
    stack: bool
    dashboard_domain: str = ""
    dashboard_domain_live: bool = False
    resize: worker_size.Resize | None = None
    advice_repositories: list[str] = field(default_factory=list)
    token_limit: int = hourly_limit.DEFAULT
    advice_deployed: list[str] = field(default_factory=list)
    token_limit_deployed: int = hourly_limit.DEFAULT
    advice_scope: advice.Scope = advice.UNSET
    advice_scope_deployed: advice.Scope = advice.UNSET


STACK_FUNCTIONS = {
    "broker": "github_token_function_name",
    "lifecycle": "lifecycle_function_name",
    "notify": "notify_function_name",
    "api": "api_function_name",
}


def _of_state(
    seen: install.Install,
    connection: Connection,
    ssm: Any,
    head: str,
    given: worker_size.Given,
) -> Basis:
    inventory = ownership.verify(seen)
    ownership.verify_parameters(ssm, inventory)
    names = _refuse_unfinished(seen, inventory, connection)
    stored = seen.settings
    assert stored is not None
    assert seen.state is not None
    worker, resize = _worker(seen, connection, head, given)
    return Basis(
        inventory,
        names,
        stored.owner_email,
        stored.month_limit_usd,
        worker,
        stored.worker_release,
        _installed(ssm, seen),
        seen.state,
        None,
        False,
        stored.dashboard_domain,
        domain_step.is_live(stored, seen.state),
        resize,
        list(stored.advice_repositories),
        stored.broker_hourly_limit,
        states.deployed_advice(seen.state, stored.advice_repositories),
        states.deployed_limit(seen.state, stored.broker_hourly_limit),
        stored.advice_scope,
        states.deployed_scope(seen.state, stored.advice_scope),
    )


def _of_stack(
    options: Options,
    seen: install.Install,
    connection: Connection,
    ssm: Any,
    root: Path,
    head: str,
    env: Mapping[str, str],
) -> Basis:
    """An install the owner's stack looks after. The infrastructure is theirs, so I read what
    their stack printed, check it as `finish` does, and require the stack's module to be this
    checkout's."""
    s3 = connection.client("s3")
    record = module_record.read(
        s3, seen.bucket.name, (seen.account, connection.region, seen.prefix)
    )
    if record is None:
        raise CloudError(
            f"The prefix {seen.prefix} in account {seen.account} is claimed by `module`, which "
            f"has not recorded its answers. Run `{from_checkout('cloud module')}` again. I changed nothing."
        )
    if options.outputs is None:
        raise CloudError(
            "This install is looked after by your own stack, so I read its outputs and change "
            "only the code, never the infrastructure.\n"
            + finish_outputs.how_to_get_them(
                profile=options.profile,
                region=options.region,
                prefix=options.name_prefix,
                subcommand="update",
            )
        )
    outputs = finish_outputs.check_forms(
        finish_outputs.parse(finish_outputs.read_source(options.outputs)), record
    )
    finish_outputs.check_account(
        connection, outputs, record, commits.load(connection, seen.bucket.name, seen.account)
    )
    if outputs["module_digest"]["value"] != module_digest.of(root, env):
        raise CloudError(
            "The infrastructure your stack applied is not this checkout's. Set the block's "
            f"source to end in ?ref={head}, run your stack's init with the upgrade option and "
            f"apply it, then run `{AGAIN} --outputs` again from its outputs. I changed nothing."
        )
    value = {name: item["value"] for name, item in outputs.items()}
    names = {part: value[name] for part, name in STACK_FUNCTIONS.items()}
    waiting = commits.unfinished(connection, names)
    if waiting:
        raise CloudError(
            f"{', '.join(waiting)} has no live alias yet, so the stack's apply did not finish. "
            "I changed nothing. Apply it again, then run me again."
        )
    instance = Resource(
        "aws_instance", "worker", "module.relay", None, "", {"id": value["worker_instance_id"]}
    )
    found = worker_release.read(ssm)
    if found is None:
        raise CloudError(
            f"{worker_release.PARAMETER} is not set, so I can't tell which commit this install "
            "runs. I changed nothing. Apply your stack again."
        )
    return Basis(
        Inventory((instance,), seen.account, {}),
        names,
        record.owner_email,
        record.month_limit_usd,
        Worker(head, value["worker_zone"], record.instance_type, record.data_volume_gb),
        found,
        found,
        None,
        outputs,
        True,
    )


def _way_on(connection: Connection, seen: install.Install, stack: bool) -> str:
    try:
        held = removal.read_held(connection.client("s3"), seen.bucket.name, seen.account)
    except CloudError:
        return ""
    return removal.way_on(held.marker if held else None, stack)


def _recheck(run: Run) -> None:
    again = identity.current_account(run.connection)
    if again != run.account:
        raise CloudError(
            f"The profile now answers as account {again}, and you read account "
            f"{run.account} on the screen. I changed nothing more. Run `{AGAIN}` again."
        )


def _stop(run: Run, step: str) -> None:
    if run.stand_in is not None:
        run.stand_in.reached(step)


def update(
    options: Options,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    given = dict(os.environ) if environ is None else environ
    previous = os.umask(0o077)
    try:
        with signals.ending_on_hangup():
            return _update(options, stand_in, given, base or home_directory())
    finally:
        os.umask(previous)


def _refuse_unfinished(
    seen: install.Install, inventory: Inventory, connection: Connection
) -> dict[str, str]:
    """The function names of an install that `up` finished, else the refusal that says to finish it."""
    assert seen.state is not None
    left = states.tainted_names(seen.state)
    if left:
        raise CloudError(
            f"An earlier `{from_checkout('cloud up')}` left {', '.join(left)} half made. I changed "
            f"nothing. Run `{from_checkout('cloud up')}` to finish it, then run "
            f"`{AGAIN}`."
        )
    names = commits.function_names(inventory)
    machine = bool(states.worker_of(seen.state)["machine"])
    needed = FUNCTIONS if machine else FUNCTIONS[-1:]
    missing = [p.label.lower() for p in needed if p.resource not in names]
    if missing:
        raise CloudError(
            f"The state does not hold the {', '.join(missing)}, so `up` did not finish this "
            f"install. I changed nothing. Run `{from_checkout('cloud up')}` to finish it, then run "
            f"`{AGAIN}`."
        )
    waiting = commits.unfinished(connection, names)
    if waiting:
        raise CloudError(
            f"{', '.join(waiting)} has no live alias yet, which an install that `up` did not "
            f"finish leaves. I changed nothing. Run `{from_checkout('cloud up')}` to finish it, then "
            f"run `{AGAIN}`."
        )
    return names


def _known(
    records: Mapping[str, str | None], names: Mapping[str, str], release_now: str | None
) -> dict[str, list[str]]:
    """Every commit the install says it runs, with the parts that say it."""
    found: dict[str, list[str]] = {}
    for part in FUNCTIONS:
        commit = records.get(part.resource)
        if commit and part.resource in names:
            found.setdefault(commit, []).append(part.label)
    if release_now:
        found.setdefault(release_now, []).append("worker release")
    return found


def _require_forward(
    root: Path,
    env: Mapping[str, str],
    known: Mapping[str, list[str]],
    head: str,
    allow_older: bool,
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    """Refuses to go back from any commit the install holds. With --allow-older it returns the
    parts that go back, and those whose commit this checkout does not hold, as (part, commit)."""
    back: list[tuple[str, str]] = []
    unsure: list[tuple[str, str]] = []
    for commit, labels in known.items():
        found = ancestry.relation(root, env, commit, head)
        if found in (ancestry.SAME, ancestry.NEWER):
            continue
        who = " and ".join(labels)
        if not allow_older:
            again = f"To go to {head[:12]} anyway, run `{AGAIN} --allow-older`."
            if found == ancestry.UNKNOWN:
                fetch = "git fetch --unshallow" if ancestry.is_shallow(root, env) else "git fetch"
                raise CloudError(
                    f"The {who} runs {commit[:12]}, which this checkout does not hold, so I can't "
                    f"tell whether {head[:12]} is newer. I changed nothing. Fetch it with "
                    f"`{fetch}` and run `{AGAIN}` again. {again}"
                )
            how = "older than" if found == ancestry.OLDER else "on another line from"
            raise CloudError(
                f"This checkout is at {head[:12]}, which is {how} {commit[:12]}, which the {who} "
                f"runs. I changed nothing. Check out a commit that contains {commit[:12]}. {again}"
            )
        (unsure if found == ancestry.UNKNOWN else back).extend((label, commit) for label in labels)
    return tuple(back), tuple(unsure)


def _on_main(head: str, stand_in: StandIn | None) -> None:
    api = release.API
    if stand_in is not None:
        if stand_in.github is None:
            raise CloudError("A stand-in needs a GitHub of its own.")
        api = stand_in.github
    release.require_on_main(head, api)


def _installed(ssm: Any, seen: install.Install) -> str | None:
    """The release the worker takes at its next start, None for an install with no worker."""
    assert seen.state is not None
    if not states.worker_of(seen.state)["machine"]:
        return None
    found = worker_release.read(ssm)
    if found is None:
        raise CloudError(
            f"{worker_release.PARAMETER} is not set, so I can't tell which commit this "
            f"install runs. I changed nothing. Run `{from_checkout('cloud up')}` and then `{AGAIN}`."
        )
    return found


GONE = ("terminated", "shutting-down")


def _awake(connection: Connection, inventory: Inventory) -> str | None:
    """What the worker machine is doing when it is up or on its way up or down, None when it is
    stopped, gone or the install has no worker."""
    instance = inventory.attribute("aws_instance", "worker", "id")
    if instance is None:
        return None
    state = worker_release.machine_state(connection, instance)
    return (
        None
        if state == "stopped" or state in GONE
        else f"The worker machine {instance} is {state}."
    )


def _gone(connection: Connection, inventory: Inventory) -> str | None:
    instance = inventory.attribute("aws_instance", "worker", "id")
    if instance is None:
        return None
    try:
        state = worker_release.machine_state(connection, instance)
    except CloudError as error:
        raise CloudError(f"{error} I changed nothing. Run `{AGAIN}` again.") from None
    if state not in GONE:
        return None
    return (
        f"The worker machine {instance} is gone. Neither `update` nor `up` replaces a worker yet, "
        "so I move the rest."
    )


def _require_asleep(
    connection: Connection, inventory: Inventory, on_head: Callable[[], bool] | None = None
) -> None:
    """Refuses while the worker machine is up, unless `on_head` says its loop already runs the
    release being moved to. A machine that is up runs the release it started with and takes a new
    one only when it next starts, so a run submitted to a new API in between can carry a field it
    cannot read."""
    try:
        awake = _awake(connection, inventory)
    except CloudError as error:
        raise CloudError(f"{error} I changed nothing. Run `{AGAIN}` again.") from None
    if awake and not (on_head and on_head()):
        raise CloudError(
            f"{awake[:-1]}. It takes a new release only when it next starts, and a run with a "
            "field it doesn't know fails on it and sits parked as damaged for up to 24 hours. "
            "I changed nothing. Try again once it has stopped: it powers itself off after about "
            f"10 minutes with nothing to do, and `{from_checkout('cloud status')}` shows its state."
        )


DRAINING = (
    "The worker machine is running, so I move only what it can ignore: its release. I set it to "
    "{head}. It then stops taking new work, finishes the attempts it is running, and stops. "
    "Moving the API waits for that, because a run for the new API could reach a worker that "
    "doesn't know its fields. This can take up to {hours} hours, longer than usual if the new "
    "release needs its images built. A worker from before this change doesn't drain: it stops "
    f"only when it goes idle by itself, and `{from_checkout('cloud status')}` shows its state. When it "
    "is down I read the install again and ask you again before I move the rest. Ctrl-C is "
    "safe: the worker still drains, and when you run me again I carry on from here."
)
WAITS = 2


def _up(connection: Connection, inventory: Inventory, on_head: Callable[[], bool]) -> str | None:
    """What the worker machine is doing when it is up with a loop that is not on the release being
    moved to, None when it is stopped or its loop is on that release."""
    try:
        awake = _awake(connection, inventory)
    except CloudError as error:
        raise CloudError(f"{error} I changed nothing. Run `{AGAIN}` again.") from None
    return None if awake and on_head() else awake


def _touches_machine(plan: Plan, resize: worker_size.Resize | None) -> bool:
    return resize is not None or any(
        plan.types[a] in ("aws_instance", "aws_ebs_volume")
        for kind in ("create", "update")
        for a in plan.of(kind)
    )


def _on_head(
    connection: Connection,
    inventory: Inventory,
    table: str,
    head: str,
    plan: Plan,
    resize: worker_size.Resize | None,
) -> Callable[[], bool]:
    """Whether the loop on the running machine beats on `head`. Never when the update changes the
    machine or its volume, which needs it stopped whatever it runs."""
    instance = inventory.attribute("aws_instance", "worker", "id")
    if instance is None or _touches_machine(plan, resize):
        return lambda: False
    return lambda: drain_wait.on_release(connection, table, instance, head)


def _require_drainable(
    going_back: tuple[tuple[str, str], ...],
    unsure: tuple[tuple[str, str], ...],
    awake: str,
    waited: int,
) -> None:
    """Refuses what no order of an update with the worker up makes safe: setting an older release,
    or one that may be older, for a worker that then restarts on it under a newer API, and a
    worker that keeps starting again."""
    if waited >= WAITS:
        raise CloudError(
            f"{awake} It has started again after each of the {WAITS} times I waited for it to "
            "stop, so I stopped waiting. I changed nothing more. Run me again when it is quiet: "
            "it powers itself off after about 10 minutes with nothing to do."
        )
    if going_back or unsure:
        which = (
            "Going back to an older commit"
            if going_back
            else "Going to a commit that may be older than the install's"
        )
        raise CloudError(
            f"{which} would set the running worker's release to code the API may have moved "
            f"past, and a run the newer API accepted could then fail on it. {awake} I changed "
            "nothing. Try again once it has stopped: it powers itself off after about 10 "
            f"minutes with nothing to do, and `{from_checkout('cloud status')}` shows its state."
        )


def _drain(
    run: Run,
    inventory: Inventory,
    ssm: Any,
    head: str,
    next_start: str | None,
    table: str | None,
) -> None:
    """Sets the worker's release, then waits for the machine to stop or for its loop to beat on
    that release; `table` is None when the update changes the machine, which must stop either
    way. Raises when the wait ends with the old one still up, the release left set."""
    instance = inventory.attribute("aws_instance", "worker", "id")
    assert instance is not None
    if next_start != head:
        worker_release.write(ssm, head)
        say(f"Worker release set to {head[:12]}.")
    _stop(run, "drain")
    say("Waiting for the worker machine to stop. Ctrl-C is safe: run me again to carry on.")
    stand_in = run.stand_in
    seconds = stand_in.drain_wait_seconds if stand_in and stand_in.drain_wait_seconds else None
    poll = stand_in.drain_poll_seconds if stand_in and stand_in.drain_poll_seconds else None
    ended = drain_wait.wait_for_stop(
        run.connection,
        instance,
        say,
        table=table,
        release=head,
        seconds=seconds or drain_wait.WAIT_SECONDS,
        poll=poll or drain_wait.POLL_SECONDS,
    )
    if ended is None:
        raise CloudError(
            f"The worker machine is still up {int((seconds or drain_wait.WAIT_SECONDS) // 60)} "
            f"minutes after I set its release to {head[:12]}. It is draining and I changed "
            f"nothing else. A worker from before this change doesn't drain, and stops only when it "
            f"goes idle by itself. `{from_checkout('cloud status')}` shows its state. Run `{AGAIN}` "
            "again once it is down, and I read the install again and ask you again before I "
            "move the rest."
        )
    if ended == drain_wait.RESTARTED:
        say(
            f"The worker restarted on {head[:12]} and is running. I read the install again and carry on."
        )
    else:
        say("The worker machine has stopped. I read the install again and carry on.")


def _worker(
    seen: install.Install, connection: Connection, head: str, given: worker_size.Given
) -> tuple[Worker | None, worker_size.Resize | None]:
    """The machine the platform is planned with: the one the state holds, with the type and
    volume size the flags or the stored answers ask for. A type that is not the machine's is
    checked against the zone it is in and the account's quota, before anything is shown."""
    assert seen.state is not None
    held = states.worker_of(seen.state)
    if not held["machine"]:
        if given.any:
            raise CloudError(
                "This install has no worker machine, so there is nothing to resize. I changed "
                f"nothing. `{from_checkout('cloud up')}` adds one, and takes the same flags."
            )
        return None, None
    kind, size = worker_size.settle(given, seen.settings, held)
    zone = str(held["zone"])
    resize = worker_size.Resize(str(held["instance_type"]), kind, int(held["volume_gb"]), size)
    if resize.type_changes:
        limits.check(connection, kind, kept_zone=zone)
    return Worker(head, zone, kind, size), resize if resize.any else None


def _stop_again(run: Run, inventory: Inventory) -> str | None:
    """The apply of a new type starts the machine it stopped, and the machine was stopped just
    before the apply, so one that is awake now is the apply's doing. It is stopped again, before
    anything moves, so it never runs a release the API has left behind. Returns what went wrong,
    None when the machine is stopped."""
    instance = inventory.attribute("aws_instance", "worker", "id")
    if instance is None:
        return None
    ec2 = run.connection.client("ec2")
    try:
        if worker_release.machine_state(run.connection, instance) in ("stopped", "stopping"):
            return None
        say("The apply started the worker machine, so I stop it again.")
        ec2.stop_instances(InstanceIds=[instance])
        ec2.get_waiter("instance_stopped").wait(
            InstanceIds=[instance], WaiterConfig={"Delay": 5, "MaxAttempts": 120}
        )
    except (ClientError, BotoCoreError, WaiterError, CloudError) as error:
        return (
            f"I could not stop the worker machine {instance} again ({type(error).__name__}). It "
            "powers itself off after about 10 minutes with nothing to do; stop it yourself if "
            "it is not wanted."
        )
    return None


def _apply_resized(
    run: Run,
    uploads: Mapping[str, tuple[str, str]],
    plan: Plan,
    inventory: Inventory,
    *,
    kind: bool,
) -> tuple[dict[str, Any], str | None]:
    """The apply, with the machine stopped again after it when the type changes, whether the
    apply worked or stopped partway. Returns the outputs and what went wrong stopping it."""
    try:
        outputs = _apply_infra(run, uploads, plan)
    except CloudError as error:
        if not kind:
            raise
        problem = _stop_again(run, inventory)
        raise CloudError(f"{error} {problem or 'The worker machine is stopped again.'}") from None
    return outputs, _stop_again(run, inventory) if kind else None


def _refuse_replaced(plan: Plan, resize: worker_size.Resize | None) -> None:
    """A size change is an in-place update of the machine and the volume. A plan that deletes
    either to make it again would lose the disk, so it is refused with that said."""
    if resize is None:
        return
    hit = [a for a in plan.unsafe if plan.types[a] in ("aws_instance", "aws_ebs_volume")]
    if hit:
        raise CloudError(
            f"The plan would delete and make again {', '.join(hit)} to change the worker's size. "
            "That loses the worker's data volume and what is on it, so I never do it. I changed "
            "nothing. Look at the plan with tofu by hand before going on."
        )


def _store_size(
    connection: Connection, run: Run, stored: settings.Settings, *, asked: bool
) -> settings.Settings:
    """The size goes into the stored answers once the apply has made it, so they never say a
    size the state does not hold."""
    worker = run.worker
    if worker is None or not asked:
        return stored
    wanted = replace(
        stored,
        worker_instance_type=worker.instance_type,
        worker_data_volume_gb=worker.data_volume_gb,
    )
    if wanted != stored:
        settings.write(connection.client("s3"), run.bucket, wanted)
    return wanted


def _store_answers(
    connection: Connection, run: Run, stored: settings.Settings
) -> settings.Settings:
    """The advice settings and the token limit go into the stored answers before the apply, so a run
    that fails partway and is repeated without the flag applies them again."""
    wanted = replace(
        stored,
        advice_repositories=list(run.advice_repositories),
        broker_hourly_limit=run.hourly_limit,
    ).with_scope(run.advice_scope)
    if wanted != stored:
        settings.write(connection.client("s3"), run.bucket, wanted)
    return wanted


def _upload(
    run: Run,
    packages: Mapping[str, Path],
    seen: survey.Survey,
    plan: Plan,
    uploads: Mapping[str, tuple[str, str]],
) -> dict[str, tuple[str, str]]:
    """`uploads` with the packages some function or the plan needs and that are not in it yet,
    each uploaded once to the state bucket. The functions take their code from there, since a
    package sent in the request is more than a slow connection carries."""
    needed = {item.part.package for item in seen.functions if not item.current}
    if not plan.empty:
        needed |= set(packages)
    s3 = run.connection.client("s3", patient=True)
    found = dict(uploads)
    for kind in sorted(needed - set(found)):
        name = "relay-api" if kind == API else "relay-broker"
        found[kind] = artifacts.upload(s3, run.bucket, packages[kind], run.account, name=name)
    return found


def _apply_infra(
    run: Run, uploads: Mapping[str, tuple[str, str]], previewed: Plan
) -> dict[str, Any]:
    def where(kind: str) -> dict[str, str]:
        key, version = uploads[kind]
        return {"s3_bucket": run.bucket, "s3_key": key, "s3_object_version": version}

    runner = preview.prepare_platform(run, real=True)
    variables = run.write_json(
        "platform.tfvars.json", run.platform_variables(where(API), where(BROKER))
    )
    out = run.layout.root / "platform.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the update")
    plans.require_same(previewed, plans.summarize(shown))
    say("Applying the infrastructure changes.")
    domain_step.apply_naming_the_host(run, runner, out, AGAIN)
    run.layout.harden()
    return runner.outputs()


def _checker(lam: Any, item: survey.Function) -> Callable[[], str | None]:
    return lambda: lambdas.checked(lam, item.part.resource, item.name, None)


def _put_back(run: Run, moved: Mapping[str, tuple[lambdas.Served, str]]) -> list[str]:
    """Moves each function's alias to the version it served before this run, if nothing else has
    moved it since. Returns what it could not do."""
    failed = []
    for name, (after, before) in moved.items():
        try:
            lambdas.back(run.connection, name, before, after.revision)
        except CloudError as error:
            failed.append(str(error))
    return failed


def _release_step(run: Run, ssm: Any, head: str, write: bool) -> bool:
    if not write:
        return False
    worker_release.write(ssm, head)
    say(f"Worker release set to {head[:12]}.")
    _stop(run, "worker")
    return True


def _woke(awake: str, wrote: bool, head: str, previous: str | None) -> CloudError:
    release_now = (
        f"The worker's release is set to {head[:12]}, and I left it: a new release with the old "
        "API is the safe direction."
        if wrote
        else f"The worker's release is still {(previous or 'not set')[:12]}."
    )
    return CloudError(
        f"{awake} I stopped before moving the API, because a run submitted to the new API could "
        f"start it on a release that doesn't know the new fields. {release_now} Run `{AGAIN}` "
        "again once the worker has stopped."
    )


def _api_state(run: Run, item: survey.Function) -> str:
    """Where the API's alias stands after an error that was not a failed check, and puts it back
    on the version it had when the revision it was read at is known."""
    lam = run.connection.client("lambda")
    try:
        now = lambdas.served_or_none(lam, item.name)
    except CloudError:
        return "I couldn't read which version the API's alias serves now."
    if now is None:
        return "The API's alias is not there."
    if now.version == item.served.version:
        return f"The API's alias is still on version {now.version}."
    try:
        lambdas.back(run.connection, item.name, item.served.version, now.revision)
    except CloudError as error:
        return f"The API's alias is on version {now.version}, not the {item.served.version} it had. {error}"
    return (
        f"The API's alias was on version {now.version}; I put it back on version "
        f"{item.served.version}."
    )


def _move_functions(
    run: Run,
    current: survey.Survey,
    packages: Mapping[str, Path],
    names: Mapping[str, str],
    url: str | None,
    head: str,
    ssm: Any,
    previous: str | None,
    write_release: bool,
    awake: Callable[[], str | None],
    uploads: Mapping[str, tuple[str, str]],
) -> None:
    """The functions in order, with the worker's release just before the API. The worker is
    asked again before the release is written and before the API moves. A failed API puts the
    release and its package mates back."""
    lam = run.connection.client("lambda")
    moved: dict[str, tuple[lambdas.Served, str]] = {}
    wrote = False
    for item in current.functions:
        part = item.part
        if part.resource == "api":
            if (write_release or item.moves) and (woke := awake()):
                raise _woke(woke, False, head, previous)
            wrote = _release_step(run, ssm, head, write_release)
            if (wrote or item.moves) and (woke := awake()):
                raise _woke(woke, wrote, head, previous)
        if item.moves:
            package = None if item.current else packages[part.package]
            failure: lambdas.MoveFailedError | None = None
            with signals.Held() as held:
                try:
                    after = lambdas.move(
                        run.connection,
                        run.root,
                        item.name,
                        package,
                        url=url if part.resource == "api" else None,
                        check=None if part.resource == "api" else _checker(lam, item),
                        location=(run.bucket, *uploads[part.package]) if package else None,
                    )
                    moved[item.name] = (after, item.served.version)
                except CloudError as error:
                    unexpected = not isinstance(error, lambdas.MoveFailedError)
                    failure = lambdas.MoveFailedError(str(error))
                    if part.resource == "api":
                        group = {
                            n: v
                            for n, v in moved.items()
                            if n in (names.get("lifecycle"), names.get("notify"))
                        }
                        stuck = _put_back(run, group)
                        text = _after_api(error, group, stuck)
                        if unexpected:
                            text += (
                                f" {_api_state(run, item)} The worker's release was left at "
                                f"{head[:12]}."
                                if wrote
                                else f" {_api_state(run, item)}"
                            )
                        elif wrote and previous:
                            text += _restore_release(ssm, previous)
                        failure = lambdas.MoveFailedError(text)
            held.reraise()
            if failure is not None:
                raise failure
            say(f"{part.label} moved to {head[:12]}.")
        _stop(run, part.resource)


def _restore_release(ssm: Any, previous: str) -> str:
    try:
        worker_release.write(ssm, previous)
    except CloudError as error:
        return f" {error}"
    return f" I put the worker's release back to {previous[:12]}."


def _after_api(
    error: CloudError, group: Mapping[str, tuple[lambdas.Served, str]], stuck: list[str]
) -> str:
    """The lifecycle and notify functions are put back with the API: they run the package whose
    import the API's health check is the only proof of, and the lifecycle function starts the
    worker every five minutes, so a broken one there would stop every run."""
    if not group:
        return f"{error} The lifecycle and notify functions were not moved."
    back = ", ".join(f"{name} to version {before}" for name, (_, before) in group.items())
    text = f"{error} The lifecycle and notify functions run the same package, so I moved them back: {back}."
    if stuck:
        text += " " + " ".join(stuck)
    return f"{text} The token function stays on its new version, since it passed its check."


def _report(run: Run, again: Callable[[], survey.Survey], head: str) -> int:
    """Reads every part back and says where each stands. 0 when none is behind."""
    try:
        found = again()
    except CloudError as error:
        say(f"I couldn't read the install back to check it: {error}")
        return 1
    say("")
    for line in update_screen.readback(found, head):
        say(line)
    run.layout.harden()
    broken = update_screen.failing(found) or update_screen.unchecked(found)
    return 1 if update_screen.behind(found, head) or broken else 0


def _update(
    options: Options,
    stand_in: StandIn | None,
    environ: Mapping[str, str],
    base: Path,
    waited: int = 0,
) -> int:
    refuse_endpoint_variables(environ)
    worker_size.validate(options.size_given)
    advice.validate(options.advice_given)
    hourly_limit.parse(options.github_hourly_limit)
    plain = without_aws(environ)
    tools.require(plain)
    root = checkout.find()
    tools.check_tofu(root, plain)
    if not (stand_in and stand_in.allow_dirty_checkout):
        checkout.require_clean(root, plain)
    prefix = prompts.ask(
        "Name prefix",
        "--name-prefix",
        prompts.PREFIX,
        "3 to 12 lowercase letters, digits or hyphens, starting with a letter, "
        "without aws, amazon or cognito in it",
        given=options.name_prefix,
    )
    connection = Connection(
        options.profile, region_for(options.profile, options.region, environ), stand_in
    )
    seen = install.read(connection, prefix)
    by_stack = (
        seen.bucket.exists
        and not seen.bucket.problems
        and stack_owner.owner_of(connection.client("s3"), seen.bucket.name, seen.account)
        == stack_owner.MODULE
    )
    if by_stack and options.size_given.any:
        raise CloudError(
            "This install is looked after by your own stack, so its worker's size is set in your "
            "block. Edit worker_instance_type or worker_data_volume_gb there and apply it. I "
            "changed nothing."
        )
    if by_stack and options.advice_given.any:
        raise CloudError(
            "This install is looked after by your own stack, so its advice settings are set in "
            "your block as routing_repositories, routing_all_repositories, "
            "routing_excluded_repositories and routing_daily_limit. Edit them there and apply "
            "it. I changed nothing."
        )
    if by_stack and options.github_hourly_limit is not None:
        raise CloudError(
            "This install is looked after by your own stack, so its token limit is set in your "
            "block as broker_hourly_limit. Edit it there and apply it. I changed nothing."
        )
    if not by_stack:
        ownership.require_bucket(seen)
        if options.outputs is not None:
            raise CloudError(
                "`up` looks after this install's infrastructure itself, so --outputs does not "
                f"apply to it. Run `{AGAIN}` without it. I changed nothing."
            )
    if seen.removing:
        raise CloudError(
            f"{REMOVAL} {_way_on(connection, seen, by_stack)} I changed nothing. I don't update "
            "an install being removed."
        )
    ssm = connection.client("ssm")
    head = release.head(root, plain)
    _on_main(head, stand_in)
    basis = (
        _of_stack(options, seen, connection, ssm, root, head, plain)
        if by_stack
        else _of_state(seen, connection, ssm, head, options.size_given)
    )
    prompts.refuse_stored_month_limit(basis.month_limit, worker_screen.limit_command(prefix))
    hourly_limit.require_token_function(basis.worker, options.github_hourly_limit)
    names, inventory = basis.names, basis.inventory
    records = commits.recorded(connection, seen.bucket.name, seen.account, names)
    going_back, unsure = _require_forward(
        root, plain, _known(records, names, basis.installed), head, options.allow_older
    )
    layout = Layout.for_target(base, seen.account, connection.region, prefix)
    layout.create()
    listed = advice.settle(options.advice_given, basis.advice_repositories)
    hourly = hourly_limit.settle(options.github_hourly_limit, basis.token_limit)
    run = Run(
        root,
        base,
        connection,
        seen.identity,
        layout,
        environ,
        prefix,
        basis.email,
        basis.month_limit,
        seen.bucket.name,
        basis.worker,
        basis.dashboard_domain,
        basis.dashboard_domain_live,
        tuple(listed),
        hourly,
        advice.settle_scope(options.advice_given, basis.advice_scope),
    )
    say("Building and planning. This changes nothing in AWS.")
    reuse = bool(stand_in and stand_in.reuse_build)
    packages = {key: packager(root, plain, reuse=reuse) for key, packager in PACKAGERS.items()}
    dist = build.build_dashboard(root, plain, reuse=reuse)
    if basis.stack:
        plan = Plan({}, {})
    else:
        plan, _ = preview.plan_platform(run, packages[API], packages[BROKER], state=basis.state)
        _refuse_replaced(plan, basis.resize)
        plans.refuse_removals(plan)
    outputs = basis.outputs if basis.outputs is not None else run.tofu("platform").outputs()
    if not all(name in outputs for name in NEEDED):
        raise CloudError(
            "The platform state has no outputs for the API, the table or the dashboard, so `up` "
            f"did not finish this install. I changed nothing. Run `{from_checkout('cloud up')}`, then `{AGAIN}`."
        )

    def read(found: Mapping[str, Any], held: str, *, check: bool) -> survey.Survey:
        return survey.read(run, found, names, packages, dist, held, head, check=check)

    before = read(outputs, basis.recorded, check=True)
    facts = Facts(
        seen.account,
        connection.region,
        options.profile or environ.get("AWS_PROFILE"),
        seen.identity.caller_arn,
        head,
        plan,
        before,
        going_back,
        tuple(
            f.part.label.lower() if f.part.resource != "api" else f.part.label
            for f in before.functions
            if not f.current and f.record is None
        ),
        unsure,
        _gone(connection, inventory),
        basis.dashboard_domain,
        basis.dashboard_domain_live,
        basis.resize,
        tuple(basis.advice_deployed),
        tuple(listed),
        basis.token_limit_deployed,
        hourly,
        basis.advice_scope_deployed,
        run.advice_scope,
    )
    if not update_screen.changes(facts):
        if seen.settings is not None and not basis.stack:
            _store_answers(connection, run, seen.settings)
        _note_current(connection, run, before, packages, root, plain, head)
        if not update_screen.failing(before) and not update_screen.unchecked(before):
            say(f"Nothing to change: every part is already at {head[:12]}.")
        return _report(run, lambda: before, head)
    touches_code = (
        not plan.empty
        or before.machine.next_start != head
        or any(item.moves for item in before.functions)
    )
    on_head = _on_head(
        connection, inventory, outputs["table_name"]["value"], head, plan, basis.resize
    )
    up_now = _up(connection, inventory, on_head) if touches_code else None
    if up_now:
        _require_drainable(going_back, unsure, up_now, waited)
    say(update_screen.render(facts))
    if up_now:
        say(DRAINING.format(head=head[:12], hours=int(drain_wait.WAIT_SECONDS // 3600)))
    if not prompts.confirm():
        say("You didn't type yes, so I changed nothing.")
        return 1
    _recheck(run)
    if touches_code and (up_now := _up(connection, inventory, on_head)):
        _require_drainable(going_back, unsure, up_now, waited)
        _drain(
            run,
            inventory,
            ssm,
            head,
            before.machine.next_start,
            None if _touches_machine(plan, basis.resize) else outputs["table_name"]["value"],
        )
        return _update(options, stand_in, environ, base, waited + 1)
    if plan.empty and plan.moved:
        say(preview.MOVES_SAID)
        preview.apply_moves(run)
        plan = replace(plan, moved=0)
        _stop(run, "moves")
        say(preview.MOVES_DONE)
    recorded = basis.recorded
    answers = seen.settings
    try:
        uploads = _upload(run, packages, before, plan, {})
        _stop(run, "packages")
        _record(
            connection,
            run,
            commits.package_hashes(packages, head),
            root,
            plain,
            {f.served.sha for f in before.functions},
        )
        if not basis.stack:
            assert answers is not None
            answers = _store_answers(connection, run, answers)
        _stop(run, "advice")
        unstopped: str | None = None
        if not plan.empty:
            assert basis.state is not None
            _require_asleep(connection, inventory, on_head)
            outputs, unstopped = _apply_resized(
                run,
                uploads,
                plan,
                inventory,
                kind=basis.resize is not None and basis.resize.type_changes,
            )
        if not basis.stack:
            assert answers is not None
            answers = _store_size(
                connection, run, answers, asked=options.size_given.any or basis.resize is not None
            )
        if unstopped:
            raise CloudError(f"The apply worked. {unstopped} Run `{AGAIN}` again.")
        _stop(run, "infra")
        _recheck(run)
        current = read(outputs, recorded, check=False)
        uploads = _upload(run, packages, current, plan, uploads)
        _move_functions(
            run,
            current,
            packages,
            names,
            survey.health_url(run, outputs),
            head,
            ssm,
            before.machine.next_start,
            before.machine.next_start != head,
            lambda: None if on_head() else _awake(connection, inventory),
            uploads,
        )
        _recheck(run)
        if read(outputs, recorded, check=False).site.behind:
            _deploy_dashboard(run, outputs, dist)
        _stop(run, "dashboard")
        if recorded != head:
            if not basis.stack:
                assert answers is not None
                settings.write(
                    connection.client("s3"),
                    run.bucket,
                    replace(
                        answers,
                        worker_release=head,
                        dashboard_domain_live=basis.dashboard_domain_live,
                    ),
                )
            recorded = head
        _stop(run, "settings")
    except CloudError:
        _report(run, lambda: read(outputs, recorded, check=True), head)
        raise
    return _report(run, lambda: read(outputs, recorded, check=True), head)


def _record(
    connection: Connection,
    run: Run,
    built: Mapping[str, str],
    root: Path,
    env: Mapping[str, str],
    live: set[str],
) -> None:
    try:
        replaced = commits.add(
            connection, run.bucket, run.account, built, root=root, env=env, live=live
        )
    except CloudError as error:
        raise CloudError(f"{error} Nothing else was changed. Run `{AGAIN}` again.") from None
    if replaced:
        say(commits.DAMAGED_LINE)


def _note_current(
    connection: Connection,
    run: Run,
    before: survey.Survey,
    packages: Mapping[str, Path],
    root: Path,
    env: Mapping[str, str],
    head: str,
) -> None:
    """A function whose code is this build's but is not in the commit file gets its entry, with
    a line that says so. It is a note in the state bucket and changes nothing that runs."""
    fresh = {
        f.served.sha: head
        for f in before.functions
        if f.record is None and f.served.sha == lambdas.package_sha(packages[f.part.package])
    }
    if not fresh:
        return
    try:
        _record(connection, run, fresh, root, env, {f.served.sha for f in before.functions})
    except CloudError as error:
        say(f"Warning: {error}")
        return
    say(f"I noted in {commits.KEY} that this code is commit {head[:12]}'s.")


def _deploy_dashboard(run: Run, outputs: Mapping[str, Any], dist: Path) -> None:
    listing = run.write_json("outputs.json", dict(outputs))
    env = run.connection.dashboard_env(run.environ)
    puts, _, deleted = build.deploy_dashboard(run.root, env, listing, dist, dry_run=False)
    say(f"Dashboard: {puts} uploaded, {deleted} removed.")
