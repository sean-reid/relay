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

from relay_cloud import (
    commits,
    dns_check,
    domain_step,
    existing,
    module_record,
    ownership,
    prompts,
    removal,
    stack_owner,
    status_read,
    status_screen,
)
from relay_cloud import install as reading
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.prompts import say
from relay_cloud.standin import StandIn
from relay_cloud.status_read import Unread
from relay_cloud.status_screen import Facts
from relay_cloud.target import region_for
from relay_domain.commandline import from_checkout, relay_command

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


def _cname_found(
    stored: Any, found: reading.Install, cname: str, stand_in: StandIn | None
) -> str | Unread | None:
    """Where the host name's CNAME points now, asked only when a record is to be named. A
    stand-in makes no lookup."""
    if not (cname and stored.dashboard_domain and domain_step.is_live(stored, found.state)):
        return None
    if stand_in is not None:
        return Unread("no lookups are made under a stand-in")
    return dns_check.cname_of(stored.dashboard_domain, cname)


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
    ran = status_read.worker_ran(connection, inventory, ssm) if isinstance(release, str) else None
    images = status_read.image_build(ssm, release) if isinstance(release, str) and not off else None
    recorded = _recorded(connection, found.bucket.name, found.account, inventory)
    reference = release if isinstance(release, str) else None
    if reference is None and isinstance(recorded, dict):
        reference = recorded.get("api")
    distribution = inventory.output("dashboard_distribution_id")
    cname = str(inventory.output("dashboard_cname_target") or "")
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
        ran=ran,
        image_build=images,
        behind=status_read.behind(reference, stand_in, spent) if reference else None,
        recorded=recorded,
        dashboard=inventory.output("dashboard_url"),
        domain=stored.dashboard_domain,
        domain_live=domain_step.is_live(stored, found.state),
        cname_target=cname,
        cname_found=_cname_found(stored, found, cname, stand_in),
        dashboard_present=(
            None if not distribution else str(distribution) in found.found.distributions
        ),
        notices=status_read.notices(connection.client("sns"), inventory),
        app=other or status_read.app_parameters(ssm),
        repositories=other
        or status_read.repositories(status_read.plain(ssm, status_read.REPOSITORIES_PARAMETER)),
        spend=money,
    )


def _stack_owns(found: reading.Install) -> int | None:
    """Says what is known of an install the owner's own stack looks after, and whether it is one."""
    s3 = found.connection.client("s3")
    name = found.bucket.name
    if stack_owner.owner_of(s3, name, found.account) != stack_owner.MODULE:
        return None
    target = (found.account, found.region, found.prefix)
    record = module_record.read(s3, name, target)
    say("Your own Terraform or OpenTofu stack looks after this install.")
    say(
        "`status` reads an install from the state `up` keeps, and this one has none there, so it "
        "can tell you only this:"
    )
    if record is not None:
        say(
            f"  Recorded by `{relay_command('cloud module')}`: release {record.release[:12]} in "
            f"{record.zone}, for {record.owner_email}, with a ${record.month_limit_usd} a month "
            "limit on model spend."
        )
    half = found.removing
    if half:
        marker = removal.peek(s3, name, found.account)
        say(f"  {REMOVAL} {removal.way_on(marker, stack=True)}")
    kinds = {kind for kind, _, _ in found.found.owned()}
    if kinds:
        say(f"  In the account, under relay's names: {found.found.describe()}.")
        return 0 if len(kinds) == len(existing.KEYS) and not half else 3
    say(
        "  I found none of its functions, tables, roles, user pools, APIs or distributions under "
        f"the prefix {found.prefix} in {found.region}."
    )
    return 3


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
    if found.bucket.exists:
        told = _stack_owns(found)
        if told is not None:
            return told
    ownership.require_bucket(found)
    if found.removing:
        marker = removal.peek(connection.client("s3"), found.bucket.name, found.account)
        if marker is not None and marker.cancelled_at:
            say(
                f"A removal of this install was cancelled on {marker.cancelled_at[:10]}. Run "
                f"`{from_checkout('cloud up')}` to put back what it turned off."
            )
            return 3
        say(f"{REMOVAL} {removal.way_on(marker)}")
        return 3
    facts = _facts(found, environ, stand_in, datetime.now(UTC))
    screen, attention = status_screen.render(facts)
    say(screen)
    return 3 if attention else 0
