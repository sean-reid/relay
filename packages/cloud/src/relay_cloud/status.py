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

from relay_cloud import install as reading
from relay_cloud import ownership, prompts, status_read, status_screen
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.prompts import say
from relay_cloud.standin import StandIn
from relay_cloud.status_screen import Facts
from relay_cloud.target import region_for

REMOVAL = "A removal of this install is half done."


@dataclass(frozen=True)
class StatusOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"


def _facts(
    found: reading.Install,
    environ: Mapping[str, str],
    stand_in: StandIn | None,
    now: datetime,
) -> Facts:
    inventory = ownership.verify(found)
    connection = found.connection
    ssm = connection.client("ssm")
    api = status_read.sign_in(inventory, environ, stand_in)
    release = status_read.plain(ssm, status_read.RELEASE_PARAMETER)
    distribution = inventory.output("dashboard_distribution_id")
    stored = found.settings
    assert stored is not None
    return Facts(
        account=found.account,
        region=found.region,
        prefix=found.prefix,
        now=now,
        owner_email=stored.owner_email,
        month_limit=stored.month_limit_usd,
        machine=status_read.machine(connection, inventory),
        worker=status_read.ask(api, "/worker"),
        api_version=status_read.health(status_read.api_base(inventory, stand_in)),
        newest=status_read.newest(stand_in),
        release=release,
        behind=status_read.behind(release, stand_in) if isinstance(release, str) else None,
        dashboard=inventory.output("dashboard_url"),
        dashboard_present=str(distribution) in found.found.distributions,
        notices=status_read.notices(connection.client("sns"), inventory),
        app=status_read.app_parameters(ssm),
        repositories=status_read.plain(ssm, status_read.REPOSITORIES_PARAMETER),
        spend=status_read.ask(api, "/budget"),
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
        say(REMOVAL)
        return 3
    facts = _facts(found, environ, stand_in, datetime.now(UTC))
    screen, attention = status_screen.render(facts)
    say(screen)
    return 3 if attention else 0
