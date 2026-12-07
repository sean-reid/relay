"""The worker's part of `up`: which machine to ask for, and the key."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from relay_cloud import limits, provider_key, release
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.prices import DATA_VOLUME_GB, INSTANCE_TYPE, Worker
from relay_cloud.prompts import say
from relay_cloud.run import Run
from relay_cloud.settings import Settings
from relay_cloud.standin import StandIn
from relay_cloud.states import worker_of


@dataclass(frozen=True)
class Chosen:
    worker: Worker
    kept: bool
    head: str
    quota: Decimal | None = None
    in_use: int = 0


def choose(
    connection: Connection,
    root: Path,
    environ: Mapping[str, str],
    stored: Settings | None,
    platform_state: str | None,
    stand_in: StandIn | None,
) -> Chosen:
    """A worker the state already holds keeps its zone and release. For a new one, the commit
    must be on the public repository's main and the account must have room, which is read here,
    before anything is shown."""
    head = release.head(root, environ)
    held = worker_of(platform_state) if platform_state is not None else {"zone": None}
    zone = held["zone"]
    if held.get("machine"):
        installed = stored.worker_release if stored else ""
        made = Worker(
            installed if release.SHA.match(installed) else head,
            str(zone),
            held["instance_type"] or INSTANCE_TYPE,
            int(held["volume_gb"] or DATA_VOLUME_GB),
        )
        return Chosen(made, True, head)
    api = release.API
    if stand_in is not None:
        if stand_in.github is None:
            raise CloudError("A stand-in needs a GitHub of its own.")
        api = stand_in.github
    release.require_on_main(head, api)
    placement = limits.check(connection, INSTANCE_TYPE, kept_zone=zone)
    size = int(held.get("volume_gb") or DATA_VOLUME_GB)
    return Chosen(
        Worker(head, placement.zone, data_volume_gb=size),
        False,
        head,
        placement.quota,
        placement.in_use,
    )


def say_kept(chosen: Chosen) -> None:
    """What `up` does with a worker that is already there, when this checkout is not its release."""
    if chosen.kept and chosen.worker.release != chosen.head:
        say(
            f"Worker: it keeps release {chosen.worker.release[:12]}; this checkout is at "
            f"{chosen.head[:12]}. `up` does not update a worker yet, and leaves its machine, "
            "disks and release alone."
        )


def first_boot_note(run: Run, instance: str) -> list[str]:
    """What to say about a first boot that is not watched."""
    profile = f" --profile {run.connection.profile}" if run.connection.profile else ""
    return [
        f"Worker: the machine {instance} is installing relay on its first boot, which I do not "
        "watch. If that setup fails, the machine powers itself off 45 minutes after it starts. "
        "Once you have fixed the cause, start the machine and the setup runs again by itself. "
        "To read the setup's output:",
        f"  aws ec2 get-console-output --instance-id {instance} --latest --output text{profile} "
        f"--region {run.region}",
    ]


def store_key(run: Run, secret: provider_key.Secret | None, *, replace: bool) -> None:
    if secret is not None:
        say("Storing the provider key.")
        if not provider_key.store(run.connection.client("ssm"), secret, replace=replace):
            say(
                "A provider key appeared in Parameter Store while I was working, so I kept it "
                "and did not store yours. To replace it, run me again with "
                "--replace-provider-key."
            )
