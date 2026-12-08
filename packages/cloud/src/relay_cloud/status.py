"""`status`: what is running in the account, read from AWS and, when the owner is signed in, from
the API. It changes nothing.

Exit codes: 0 when every line was read and none needs the owner, 1 when there is nothing of
relay here or the install can't be proved to be this command's, 3 when a line needs the owner or
could not be read.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from relay_cloud import commits, ownership, prompts, removal, status_read, status_screen
from relay_cloud import install as reading
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.prompts import say
from relay_cloud.standin import StandIn
from relay_cloud.status_read import Unread
from relay_cloud.status_screen import Facts
from relay_cloud.target import region_for

REMOVAL = "A removal of this install is half done."


@dataclass(frozen=True)
class StatusOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"


def _parameters_are_ours(ssm: Any, inventory: Inventory) -> Unread | None:
    """Parameters are one set per account and region. With two installs in one account the ones
    under /relay/ may be the other's, and then nothing read from them is this install's."""
    try:
        ownership.verify_parameters(ssm, inventory)
    except CloudError:
        return Unread(
            "the parameters under /relay/ name another install's table or bucket, or could not "
            "be read, so they may not be this install's"
        )
    return None


def _recorded(
    connection: Connection, bucket: str, account: str, inventory: Inventory
) -> dict[str, str | None] | Unread:
    try:
        return commits.recorded(connection, bucket, account, commits.function_names(inventory))
    except CloudError as error:
        return Unread(str(error))


def _facts(
    found: reading.Install,
    environ: Mapping[str, str],
    stand_in: StandIn | None,
    now: datetime,
) -> Facts:
    inventory = ownership.verify(found)
    if not inventory.resources:
        raise CloudError("Nothing of relay is left in the platform's state.")
    connection = found.connection
    ssm = connection.client("ssm")
    spent = status_read.Budget()
    other = _parameters_are_ours(ssm, inventory)
    stored = found.settings
    assert stored is not None
    off = not stored.worker_enabled and not (
        inventory.output("worker_instance_id") or inventory.of("aws_instance")
    )
    api = status_read.sign_in(inventory, environ, stand_in)
    told: Any = None if off else status_read.worker(status_read.ask(api, "/worker", spent))
    if isinstance(told, Unread) and told.transport:
        money: Any = told
    else:
        money = status_read.budget(status_read.ask(api, "/budget", spent))
    release = (
        None
        if off
        else other or status_read.commit(status_read.plain(ssm, status_read.RELEASE_PARAMETER))
    )
    recorded = _recorded(connection, found.bucket.name, found.account, inventory)
    reference = release if isinstance(release, str) else None
    if reference is None and isinstance(recorded, dict):
        reference = recorded.get("api")
    distribution = inventory.output("dashboard_distribution_id")
    return Facts(
        account=found.account,
        region=found.region,
        prefix=found.prefix,
        now=now,
        owner_email=stored.owner_email,
        month_limit=stored.month_limit_usd,
        machine=None if off else status_read.machine(connection, inventory),
        worker_off=off,
        worker=told,
        api_version=status_read.health(status_read.api_base(inventory, stand_in), spent),
        newest=status_read.newest(stand_in, spent),
        release=release,
        behind=status_read.behind(reference, stand_in, spent) if reference else None,
        recorded=recorded,
        dashboard=inventory.output("dashboard_url"),
        dashboard_present=(
            None if not distribution else str(distribution) in found.found.distributions
        ),
        notices=status_read.notices(connection.client("sns"), inventory),
        app=other or status_read.app_parameters(ssm),
        repositories=other
        or status_read.repositories(status_read.plain(ssm, status_read.REPOSITORIES_PARAMETER)),
        spend=money,
    )


def status(
    options: StatusOptions,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    environ = os.environ if environ is None else environ
    refuse_endpoint_variables(environ)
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
    found = reading.read(connection, prefix)
    ownership.require_bucket(found)
    if found.removing:
        marker = removal.peek(connection.client("s3"), found.bucket.name, found.account)
        if marker is not None and marker.cancelled_at:
            say(
                f"A removal of this install was cancelled on {marker.cancelled_at[:10]}. Run "
                "`uv run relay-cloud up` to put back what it turned off."
            )
            return 3
        say(f"{REMOVAL} {removal.way_on(marker)}")
        return 3
    facts = _facts(found, environ, stand_in, datetime.now(UTC))
    screen, attention = status_screen.render(facts)
    say(screen)
    return 3 if attention else 0
