"""`update`, in order. Brings an install to this checkout's commit, every part to the same one,
and changes nothing in AWS before the owner types yes."""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from relay_cloud import (
    ancestry,
    artifacts,
    build,
    checkout,
    commits,
    identity,
    install,
    lambdas,
    ownership,
    plans,
    preview,
    prompts,
    release,
    settings,
    signals,
    states,
    survey,
    tools,
    update_screen,
    worker_release,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables, without_aws
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.layout import Layout, home_directory
from relay_cloud.parts import API, BROKER, FUNCTIONS
from relay_cloud.plans import Plan
from relay_cloud.prices import Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.standin import StandIn
from relay_cloud.target import region_for
from relay_cloud.update_screen import Facts

AGAIN = "uv run relay-cloud update"
PACKAGERS = {API: build.package_api, BROKER: build.package_broker}
NEEDED = ("api_url", "table_name", "dashboard_bucket", "dashboard_distribution_id")


@dataclass(frozen=True)
class Options:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    allow_older: bool = False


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


def _refuse_unfinished(seen: install.Install, inventory: Inventory) -> dict[str, str]:
    """The function names of an install that `up` finished, else the refusal that says to finish it."""
    assert seen.state is not None
    left = states.tainted(seen.state)
    if left:
        raise CloudError(
            f"An earlier `uv run relay-cloud up` left {', '.join(left)} half made. I changed "
            "nothing. Run `uv run relay-cloud up` to finish it, then run "
            f"`{AGAIN}`."
        )
    names = commits.function_names(inventory)
    machine = bool(states.worker_of(seen.state)["machine"])
    needed = FUNCTIONS if machine else FUNCTIONS[-1:]
    missing = [p.label.lower() for p in needed if p.resource not in names]
    if missing:
        raise CloudError(
            f"The state does not hold the {', '.join(missing)}, so `up` did not finish this "
            "install. I changed nothing. Run `uv run relay-cloud up` to finish it, then run "
            f"`{AGAIN}`."
        )
    return names


def _require_forward(
    root: Path, env: Mapping[str, str], installed: str, head: str, allow_older: bool
) -> None:
    found = ancestry.relation(root, env, installed, head)
    if found in (ancestry.SAME, ancestry.NEWER) or allow_older:
        return
    again = f"To go to {head[:12]} anyway, run `{AGAIN} --allow-older`."
    if found == ancestry.UNKNOWN:
        raise CloudError(
            f"This install runs {installed[:12]}, which this checkout does not hold, so I can't "
            f"tell whether {head[:12]} is newer. I changed nothing. Fetch it with `git fetch` "
            f"and run `{AGAIN}` again. {again}"
        )
    how = "older than" if found == ancestry.OLDER else "on another line from"
    raise CloudError(
        f"This checkout is at {head[:12]}, which is {how} {installed[:12]}, the commit this "
        f"install runs. I changed nothing. Check out a commit that contains {installed[:12]}. "
        f"{again}"
    )


def _on_main(head: str, stand_in: StandIn | None) -> None:
    api = release.API
    if stand_in is not None:
        if stand_in.github is None:
            raise CloudError("A stand-in needs a GitHub of its own.")
        api = stand_in.github
    release.require_on_main(head, api)


def _installed(
    ssm: Any, seen: install.Install, names: Mapping[str, str], connection: Connection
) -> str | None:
    """The commit the install says it runs: the worker's release, or for an install with no
    worker the commit recorded on its API."""
    assert seen.state is not None
    if states.worker_of(seen.state)["machine"]:
        found = worker_release.read(ssm)
        if found is None:
            raise CloudError(
                f"{worker_release.PARAMETER} is not set, so I can't tell which commit this "
                f"install runs. I changed nothing. Run `uv run relay-cloud up` and then `{AGAIN}`."
            )
        return found
    return commits.recorded(connection, {"api": names["api"]})["api"]


def _worker(seen: install.Install, head: str) -> Worker | None:
    assert seen.state is not None
    held = states.worker_of(seen.state)
    if not held["machine"]:
        return None
    return Worker(head, str(held["zone"]), str(held["instance_type"]), int(held["volume_gb"]))


def _apply_infra(
    run: Run, packages: Mapping[str, Path], previewed: Plan, s3: Any
) -> dict[str, Any]:
    say("Uploading the API package and the token function's package.")
    key, version = artifacts.upload(s3, run.bucket, packages[API], run.account)
    broker_key, broker_version = artifacts.upload(
        s3, run.bucket, packages[BROKER], run.account, name="relay-broker"
    )
    runner = preview.prepare_platform(run, real=True)
    variables = run.write_json(
        "platform.tfvars.json",
        run.platform_variables(
            {"s3_bucket": run.bucket, "s3_key": key, "s3_object_version": version},
            {"s3_bucket": run.bucket, "s3_key": broker_key, "s3_object_version": broker_version},
        ),
    )
    out = run.layout.root / "platform.tfplan"
    shown = runner.plan(variables, out, lock=True, what="planning the update")
    plans.require_same(previewed, plans.summarize(shown))
    say("Applying the plan.")
    runner.apply(out, what="applying the plan")
    run.layout.harden()
    return runner.outputs()


def _checks(run: Run, names: Mapping[str, str]) -> dict[str, Callable[[], str | None]]:
    lam = run.connection.client("lambda")
    return {
        "broker": lambda: lambdas.token_answers(lam, names["broker"]),
        "lifecycle": lambda: lambdas.settled(lam, names["lifecycle"]),
        "notify": lambda: lambdas.settled(lam, names["notify"]),
    }


def _put_back(run: Run, moved: Mapping[str, tuple[str, str]]) -> list[str]:
    """Moves each function's alias to the version it served before this run. Returns what it
    could not do."""
    failed = []
    for name, (_, before) in moved.items():
        try:
            lambdas.back(run.connection, name, before)
        except CloudError as error:
            failed.append(str(error))
    return failed


def _move_functions(
    run: Run,
    current: survey.Survey,
    packages: Mapping[str, Path],
    names: Mapping[str, str],
    url: str | None,
) -> None:
    checks = _checks(run, names)
    moved: dict[str, tuple[str, str]] = {}
    for item in current.functions:
        part = item.part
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
                        check=checks.get(part.resource),
                        description=commits.label(run.worker.release) if run.worker else None,
                    )
                    moved[item.name] = (after, item.served.version)
                except lambdas.MoveFailedError as error:
                    failure = error
                    if part.resource == "api":
                        group = {
                            n: v
                            for n, v in moved.items()
                            if n in (names.get("lifecycle"), names.get("notify"))
                        }
                        stuck = _put_back(run, group)
                        failure = lambdas.MoveFailedError(_after_api(error, group, stuck))
            held.reraise()
            if failure is not None:
                raise failure
            say(f"{part.label} {item.name}: now serves version {moved[item.name][0]}.")
        _stop(run, part.resource)


def _after_api(error: CloudError, group: Mapping[str, tuple[str, str]], stuck: list[str]) -> str:
    if not group:
        return f"{error} The lifecycle and notify functions were not moved. Nothing after the API was changed."
    back = ", ".join(f"{name} to version {before}" for name, (_, before) in group.items())
    text = f"{error} The lifecycle and notify functions run the same package, so I moved them back: {back}."
    if stuck:
        text += " " + " ".join(stuck)
    return f"{text} The token function stays on its new version, since it passed its check. Nothing after the API was changed."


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
    return 1 if update_screen.behind(found, head) or any(f.problem for f in found.functions) else 0


@dataclass(frozen=True)
class Reader:
    run: Run
    names: Mapping[str, str]
    packages: Mapping[str, Path]
    dist: Path
    head: str

    def read(self, outputs: Mapping[str, Any], recorded: str, *, check: bool) -> survey.Survey:
        return survey.read(
            self.run,
            outputs,
            self.names,
            self.packages,
            self.dist,
            recorded,
            self.head,
            check=check,
        )


def _update(
    options: Options, stand_in: StandIn | None, environ: Mapping[str, str], base: Path
) -> int:
    refuse_endpoint_variables(environ)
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
    ownership.require_bucket(seen)
    if seen.removing:
        raise CloudError(
            f"A removal of this install is half done: {settings.REMOVING_KEY} is in "
            f"{seen.bucket.name}. I changed nothing. Run `uv run relay-cloud down` to finish it. "
            "I don't update an install that is being removed."
        )
    inventory = ownership.verify(seen)
    ssm = connection.client("ssm")
    ownership.verify_parameters(ssm, inventory)
    names = _refuse_unfinished(seen, inventory)
    stored = seen.settings
    assert stored is not None
    assert seen.state is not None
    head = release.head(root, plain)
    _on_main(head, stand_in)
    installed = _installed(ssm, seen, names, connection)
    if installed is not None:
        _require_forward(root, plain, installed, head, options.allow_older)
    layout = Layout.for_target(base, seen.account, connection.region, prefix)
    layout.create()
    run = Run(
        root,
        base,
        connection,
        seen.identity,
        layout,
        environ,
        prefix,
        stored.owner_email,
        stored.month_limit_usd,
        seen.bucket.name,
        _worker(seen, head),
    )
    say(
        "Building the API package, the token function's package and the dashboard. "
        "This changes nothing in AWS."
    )
    reuse = bool(stand_in and stand_in.reuse_build)
    packages = {key: packager(root, plain, reuse=reuse) for key, packager in PACKAGERS.items()}
    dist = build.build_dashboard(root, plain, reuse=reuse)
    say("Planning. This only reads.")
    plan, _ = preview.plan_platform(run, packages[API], packages[BROKER], state=seen.state)
    plans.refuse_removals(plan)
    outputs = run.tofu("platform").outputs()
    if not all(name in outputs for name in NEEDED):
        raise CloudError(
            "The platform state has no outputs for the API, the table or the dashboard, so `up` "
            f"did not finish this install. I changed nothing. Run `uv run relay-cloud up`, then `{AGAIN}`."
        )
    reader = Reader(run, names, packages, dist, head)
    before = reader.read(outputs, stored.worker_release, check=False)
    facts = Facts(
        seen.account,
        connection.region,
        options.profile or environ.get("AWS_PROFILE"),
        seen.identity.caller_arn,
        head,
        installed,
        plan,
        before,
        {k: p.stat().st_size for k, p in packages.items()},
    )
    if not update_screen.changes(facts):
        say(f"Nothing to change: every part is already at {head[:12]}.")
        return _report(run, lambda: reader.read(outputs, stored.worker_release, check=True), head)
    say(update_screen.render(facts))
    if not prompts.confirm():
        say("You didn't type yes, so I changed nothing.")
        return 1
    _recheck(run)
    recorded = stored.worker_release
    try:
        if not plan.empty:
            outputs = _apply_infra(run, packages, plan, connection.client("s3"))
        _stop(run, "infra")
        _recheck(run)
        current = reader.read(outputs, recorded, check=False)
        _move_functions(run, current, packages, names, survey.health_url(run, outputs))
        _recheck(run)
        if reader.read(outputs, recorded, check=False).site.behind:
            _deploy_dashboard(run, outputs, dist)
        _stop(run, "dashboard")
        if before.machine.next_start != head:
            worker_release.write(ssm, head)
            say(f"Worker: {worker_release.PARAMETER} is now {head[:12]}.")
        _stop(run, "worker")
        if recorded != head:
            settings.write(
                connection.client("s3"), run.bucket, replace(stored, worker_release=head)
            )
            recorded = head
        _stop(run, "settings")
    except CloudError:
        _report(run, lambda: reader.read(outputs, recorded, check=True), head)
        raise
    return _report(run, lambda: reader.read(outputs, recorded, check=True), head)


def _deploy_dashboard(run: Run, outputs: Mapping[str, Any], dist: Path) -> None:
    listing = run.write_json("outputs.json", dict(outputs))
    env = run.connection.dashboard_env(run.environ)
    puts, _, deleted = build.deploy_dashboard(run.root, env, listing, dist, dry_run=False)
    say(f"Dashboard: {puts} uploaded, {deleted} removed.")
