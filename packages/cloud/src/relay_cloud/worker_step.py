"""The worker's part of `up`: which machine to ask for, the key, and the wait for its first beat."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from relay_cloud import beat, limits, provider_key, release, republish, sentences, worker_size
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.prices import DATA_VOLUME_GB, INSTANCE_TYPE, Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.settings import Settings
from relay_cloud.source import Source
from relay_cloud.standin import StandIn
from relay_cloud.states import worker_of
from relay_domain.commandline import from_checkout


@dataclass(frozen=True)
class Chosen:
    worker: Worker
    kept: bool
    head: str
    quota: Decimal | None = None
    in_use: int = 0
    vcpus: int = 2


def choose(
    connection: Connection,
    source: Source,
    environ: Mapping[str, str],
    stored: Settings | None,
    platform_state: str | None,
    stand_in: StandIn | None,
    given: worker_size.Given | None = None,
) -> Chosen:
    """A worker the state already holds keeps its zone, release and size. For a new one, the
    commit must be on the public repository's main and the account must have room for the
    machine the flags or the stored answers ask for, which is read here, before anything is
    shown."""
    head = source.head(environ)
    held = worker_of(platform_state) if platform_state is not None else {"zone": None}
    zone = held["zone"]
    given = given or worker_size.Given()
    kind, size = worker_size.settle(given, stored, held)
    if held.get("machine"):
        installed = stored.worker_release if stored else ""
        made = Worker(
            installed if release.SHA.match(installed) else head,
            str(zone),
            held["instance_type"] or INSTANCE_TYPE,
            int(held["volume_gb"] or DATA_VOLUME_GB),
        )
        _refuse_resize(made, given, kind, size)
        return Chosen(made, True, head)
    api = release.API
    if stand_in is not None:
        if stand_in.github is None:
            raise CloudError("A stand-in needs a GitHub of its own.")
        api = stand_in.github
    source.require_published(head, api)
    placement = limits.check(connection, kind, kept_zone=zone)
    return Chosen(
        Worker(head, placement.zone, kind, size),
        False,
        head,
        placement.quota,
        placement.in_use,
        placement.vcpus,
    )


def _refuse_resize(made: Worker, given: worker_size.Given, kind: str, size: int) -> None:
    """`up` leaves a machine that is there alone, so a flag that asks for another size is
    pointed at `update`, which resizes it while it is stopped."""
    asked = []
    if given.instance_type is not None and kind != made.instance_type:
        asked.append(f"{worker_size.TYPE_FLAG} {kind}")
    if given.volume_gb is not None and size != made.data_volume_gb:
        asked.append(f"{worker_size.VOLUME_FLAG} {size}")
    if asked:
        raise CloudError(
            f"The worker is already a {made.instance_type} with a {made.data_volume_gb} GB data "
            f"volume, and `up` leaves its machine alone. I changed nothing. To resize it, run "
            f"`{from_checkout('cloud update')} {' '.join(asked)}`."
        )


def say_kept(chosen: Chosen) -> None:
    """What `up` does with a worker that is already there, when its release is another commit."""
    if chosen.kept and chosen.worker.release != chosen.head:
        say(
            f"Worker: it keeps release {chosen.worker.release[:12]}; {sentences.here()} is at "
            f"{chosen.head[:12]}. `up` leaves its machine, "
            f"disks and release alone. To move it to this commit, run `{from_checkout('cloud update')}`."
        )


def store_key(run: Run, secret: provider_key.Secret | None, *, replace: bool) -> None:
    if secret is not None:
        say("Storing the provider key.")
        if not provider_key.store(run.connection.client("ssm"), secret, replace=replace):
            say(
                "A provider key appeared in Parameter Store while I was working, so I kept it "
                "and did not store yours. To replace it, run me again with "
                "--replace-provider-key."
            )


def put_settings_live(run: Run, outputs: Mapping[str, Any]) -> None:
    """Publishes the API function again when the live alias serves an older environment."""
    function = outputs["api_function_name"]["value"]
    if not republish.pending(run.connection, function):
        return
    say("Putting the API's new settings live.")
    url = (
        run.stand_in.health_url
        if run.stand_in
        else f"{outputs['api_url']['value'].rstrip('/')}/health"
    )
    say(f"  {republish.run(run.connection, run.source, function, url)}")


def wait_for_beat(run: Run, outputs: Mapping[str, Any]) -> bool:
    """False when the owner pressed Ctrl-C while looking or waiting."""
    try:
        return _watch(run, outputs)
    except KeyboardInterrupt:
        say(
            "Stopped waiting. The machine keeps starting up. Run me again to look at it again; "
            "it takes a moment when nothing has changed."
        )
        return False


def _watch(run: Run, outputs: Mapping[str, Any]) -> bool:
    instance = outputs.get("worker_instance_id", {}).get("value")
    if not instance:
        return True
    table = outputs["table_name"]["value"]
    try:
        seen = beat.look(run.connection, table, instance)
    except beat.ReadError as error:
        if error.expired:
            raise
        say(f"{error} I will keep trying while I wait.")
        seen = None
    if seen is not None and seen.last is not None:
        failure = beat.problem(seen, run.connection, instance)
        if failure:
            raise CloudError(failure)
        say(f"Worker: it last beat at {seen.last:%Y-%m-%d %H:%M} UTC, and is {seen.state}.")
        return True
    stand_in = run.stand_in
    seconds = stand_in.beat_wait_seconds if stand_in and stand_in.beat_wait_seconds else None
    poll = stand_in.beat_poll_seconds if stand_in and stand_in.beat_poll_seconds else None
    if seen is None or seen.state not in beat.ENDED:
        say(
            f"Waiting for the worker's first beat, for up to {int((seconds or beat.WAIT_SECONDS) // 60)} "
            "minutes. The machine is installing relay on its first boot; the loop beats once a "
            "minute when it is running. Ctrl-C is safe: nothing is undone, and when you run me "
            "again I look at the machine again."
        )
    at = beat.wait(
        run.connection,
        table,
        instance,
        lambda line: say(line),
        volume_id=outputs.get("worker_data_volume_id", {}).get("value"),
        seconds=seconds or beat.WAIT_SECONDS,
        poll=poll or beat.POLL_SECONDS,
    )
    say(f"Worker: the first beat came at {at:%Y-%m-%d %H:%M} UTC. It is running.")
    return True


def say_state(run: Run, outputs: Mapping[str, Any]) -> None:
    """Where the worker stands, read once, for a run that does not wait."""
    instance = outputs.get("worker_instance_id", {}).get("value")
    if not instance:
        return
    try:
        seen = beat.look(run.connection, outputs["table_name"]["value"], instance)
    except beat.ReadError:
        say("Worker: I couldn't read its state. Run me again to look again.")
        return
    if seen.last is None:
        say(f"Worker: no beat yet, and the machine is {seen.state}.")
    else:
        say(f"Worker: it last beat at {seen.last:%Y-%m-%d %H:%M} UTC, and is {seen.state}.")
