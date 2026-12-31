"""`limit`. Shows the month's limit on model spend and what the month has spent, and with a new
figure sets it everywhere the limit is kept and reads each place back. It changes nothing before
the owner types yes."""

import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import (
    checkout,
    commits,
    envfile,
    identity,
    install,
    module_record,
    ownership,
    prompts,
    removal,
    republish,
    settings,
    signals,
    stack_owner,
    status_read,
)
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.layout import home_directory
from relay_cloud.limit_places import API, STORED, WORKER, Places, Unreadable, Value
from relay_cloud.prompts import say
from relay_cloud.standin import StandIn
from relay_cloud.status import REMOVAL
from relay_cloud.status_screen import dollars
from relay_cloud.target import region_for
from relay_domain.commandline import from_checkout, relay_command

AGAIN = f"{from_checkout('cloud limit')} --month-usd"
FLAG = "--allow-below-spent"


@dataclass(frozen=True)
class LimitOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    month_usd: str | None = None
    allow_below_spent: bool = False


@dataclass(frozen=True)
class Spend:
    month: str
    settled: Decimal
    held: Decimal
    unusable: int


@dataclass(frozen=True)
class Target:
    places: Places
    who: identity.Identity
    has_worker: bool
    api_url: str
    sign_in: Inventory

    @property
    def names(self) -> list[str]:
        return [WORKER, STORED, API] if self.has_worker else [STORED, API]

    def read(self) -> dict[str, Value]:
        readers = {WORKER: self.places.worker, API: self.places.api, STORED: self.places.stored}
        return {name: readers[name]() for name in self.names}


def _not_these_parameters(places: Places, table: str) -> None:
    """One set of parameters per account and region, so another install may have written them."""
    try:
        ssm = places.connection.client("ssm")
        found = str(ssm.get_parameter(Name=ownership.CONFIG_TABLE)["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return
        raise CloudError(f"I couldn't read {ownership.CONFIG_TABLE}. I changed nothing.") from None
    except BotoCoreError:
        raise CloudError("I couldn't reach Parameter Store. I changed nothing.") from None
    if found != table:
        raise CloudError(
            f"{ownership.CONFIG_TABLE} says {found}, not {table}. The parameters under /relay/ "
            "belong to another install in this account. I changed nothing."
        )


def _of_state(seen: install.Install) -> Target:
    ownership.require_bucket(seen)
    inventory = ownership.verify(seen)
    stored = seen.settings
    assert stored is not None
    function = commits.function_names(inventory).get("api")
    api_url = inventory.output("api_url")
    if not function or not api_url or commits.unfinished(seen.connection, {"api": function}):
        raise CloudError(
            "`up` did not finish this install, so there is no API to set. I changed nothing. "
            f"Run `{from_checkout('cloud up')}` first."
        )
    places = Places(seen.connection, function, seen.bucket.name, stored)
    has_worker = stored.worker_enabled or bool(
        inventory.output("worker_instance_id") or inventory.of("aws_instance")
    )
    if has_worker:
        _not_these_parameters(places, str(inventory.output("table_name") or ""))
    return Target(places, seen.identity, has_worker, str(api_url), inventory)


def _api_address(connection: Connection, name: str) -> str:
    try:
        pages = connection.client("apigatewayv2").get_paginator("get_apis").paginate()
        found = next((a for page in pages for a in page["Items"] if a["Name"] == name), None)
    except (ClientError, BotoCoreError):
        raise CloudError("I couldn't read your API's address. I changed nothing.") from None
    if found is None:
        raise CloudError(
            f"There is no HTTP API called {name}, so your stack has not applied the block yet. "
            "Until then the limit is month_limit_usd in the block. I changed nothing."
        )
    return str(found["ApiEndpoint"])


def _of_stack(seen: install.Install, base: Path) -> Target:
    s3 = seen.connection.client("s3")
    scope = (seen.account, seen.region, seen.prefix)
    record = module_record.read(s3, seen.bucket.name, scope)
    if record is None:
        raise CloudError(
            f"The prefix {seen.prefix} in account {seen.account} is claimed by `module`, which "
            f"has not recorded its answers. Run `{from_checkout('cloud module')}` again. I changed nothing."
        )
    api_url = _api_address(seen.connection, f"{seen.prefix}-api")
    places = Places(seen.connection, f"{seen.prefix}-api", seen.bucket.name, record)
    _not_these_parameters(places, f"{seen.prefix}-main")
    tag = f"{seen.account}-{seen.region}-{seen.prefix}"
    text = envfile.for_api(base, tag, api_url)
    outputs = {"api_url": {"value": api_url}}
    if text is not None:
        outputs["cli_env"] = {"value": text}
    return Target(places, seen.identity, True, api_url, Inventory((), seen.account, outputs))


def _spend(target: Target, environ: Mapping[str, str], stand_in: StandIn | None) -> Spend | str:
    """This month's spend from the API, else why it could not be read."""
    if target.sign_in.output("cli_env") is None:
        return "no saved sign-in settings on this computer point at this API"
    api = status_read.sign_in(target.sign_in, environ, stand_in)
    found = status_read.budget(status_read.ask(api, "/budget", status_read.Budget()))
    if isinstance(found, status_read.SignedOut):
        return f"{found.reason}; sign in with `{from_checkout('login')}`"
    if isinstance(found, status_read.Unread):
        return found.why
    return Spend(
        str(found.get("month") or f"{datetime.now(UTC):%Y-%m}"),
        Decimal(found["settled_usd"]),
        Decimal(found.get("held_usd") or "0"),
        int(found.get("unusable") or 0),
    )


def _figure(value: Value) -> str:
    if isinstance(value, Unreadable):
        return f"couldn't be read ({value.why})"
    return "not set" if value is None else f"${value}"


def _number(value: Value) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _table(target: Target, values: Mapping[str, Value]) -> list[str]:
    return [f"  {target.places.label(name)}: {_figure(values[name])}" for name in values]


def _current_screen(target: Target, values: Mapping[str, Value], spend: Spend | str) -> str:
    out = [
        f"relay in account {target.who.account}, {target.places.connection.region} "
        f"(prefix {target.places.answers.name_prefix})",
        "",
        "Limit on model spend a month",
        *_table(target, values),
    ]
    if len(set(values.values())) > 1:
        out.append(
            "These differ. Setting a figure sets all but the API's, which your stack's block sets."
            if target.places.stack
            else "These differ. Setting a figure sets them all."
        )
    if isinstance(spend, str):
        out += ["", f"Couldn't read this month's spend: {spend}."]
    else:
        held = (
            f", and {dollars(str(spend.held))} is held for work in progress" if spend.held else ""
        )
        out += ["", f"Spent in {spend.month}: {dollars(str(spend.settled))}{held}."]
        if spend.unusable:
            out.append("Some spend records couldn't be read, so the total may be low.")
    if not target.has_worker:
        out += [
            "",
            f"This install has no worker machine. A `{relay_command('loop')}` you start yourself takes "
            "--month-limit-usd.",
        ]
    return "\n".join(out)


def _refuse_below_spent(
    new: Decimal, spend: Spend | str, enforced: Value, allowed: bool, figure: str, has_worker: bool
) -> None:
    if allowed:
        return
    if isinstance(spend, Spend):
        if new < spend.settled:
            effect = (
                " With it, the worker holds every run until next month, once its machine has "
                "booted again."
                if has_worker
                else ""
            )
            raise CloudError(
                f"${figure} is below the {dollars(str(spend.settled))} already spent in "
                f"{spend.month}.{effect} Pass {FLAG} if that is what you want. I changed nothing."
            )
        return
    held = _number(enforced)
    if held is None or new < held:
        raise CloudError(
            f"I couldn't read this month's spend ({spend}), so I can't tell whether ${figure} is "
            f"below it. Sign in and run me again, or pass {FLAG}. I changed nothing."
        )


def _plan_screen(target: Target, figure: str, spend: Spend | str) -> str:
    out = ["", f"New limit: ${figure} a month, set in each place above."]
    if target.has_worker and isinstance(spend, Spend) and Decimal(figure) <= spend.settled:
        out.append(
            f"The {dollars(str(spend.settled))} spent in {spend.month} uses it all, so the worker "
            "holds every run until next month."
        )
    if isinstance(spend, str):
        out.append("Without this month's spend I can't say whether the new figure clears it.")
    if target.has_worker:
        out.append(
            "A worker machine that is up keeps the old limit until it boots again, even if the "
            f"loop restarts. To apply it now, reboot {target.places.answers.name_prefix}-worker "
            "in the EC2 console, which interrupts what it is running. If runs are held for this month and the new limit is larger, the "
            "machine is started within about five minutes of being down. Runs stay held when "
            "what is left can't cover the largest cost of the smallest request."
        )
    if target.places.stack:
        out.append(
            "Your stack sets the API's figure, so I leave it alone. Set "
            f'month_limit_usd = "{figure}" in your block and apply it.'
        )
    else:
        out.append(
            "The API's new setting goes live by publishing its current code again, and it is "
            "checked with /health."
        )
    return "\n".join(out)


def _apply(target: Target, root: Path, figure: str, health_url: str | None) -> None:
    """The worker first, since it is what spends. When that write fails nothing has changed."""
    places = target.places
    if target.has_worker:
        places.write_worker(figure)
    places.write_stored(figure)
    if places.stack:
        return
    places.write_api(figure)
    if republish.pending(places.connection, places.function):
        say("Putting the API's new setting live.")
        stands = "The new setting is on the function and is not published."
        say(f"  {republish.run(places.connection, root, places.function, health_url, stands)}")


def _old(target: Target, values: Mapping[str, Value], figure: str) -> list[str]:
    out = []
    for name, value in values.items():
        if value == figure or (name == API and target.places.stack):
            continue
        label = target.places.label(name)
        if isinstance(value, Unreadable):
            out.append(f"I couldn't read back {label}, so I don't know which figure it holds")
        else:
            out.append(f"{label} is still {_figure(value)}")
    return out


def _set(target: Target, root: Path, figure: str, health_url: str | None, again: str) -> int:
    failure: CloudError | None = None
    with signals.Held() as held:
        try:
            _apply(target, root, figure, health_url)
        except CloudError as error:
            failure = error
    values = target.read()
    say("")
    say("Read back")
    for line in _table(target, values):
        say(line)
    old = _old(target, values, figure)
    stands = f" {'. '.join(old)}." if old else " Every place holds the new figure."
    if failure is not None or old:
        problem = (
            f"{failure or 'A place did not take the new figure.'}{stands} Run `{again}` again."
        )
        if held.signum is not None:
            say(problem)
        held.reraise()
        raise CloudError(problem)
    held.reraise()
    if target.places.stack and values[API] != figure:
        say("")
        say(_apply_the_block(figure))
    return 0


def _apply_the_block(figure: str) -> str:
    return (
        "The API and dashboard keep their figure until your block says "
        f'month_limit_usd = "{figure}" and you apply it.'
    )


def _again(options: LimitOptions, figure: str) -> str:
    """The command to repeat, pointed at the same install."""
    words = [AGAIN, figure]
    for flag, value in (("--profile", options.profile), ("--region", options.region)):
        if value:
            words += [flag, shlex.quote(value)]
    if options.name_prefix != "relay":
        words += ["--name-prefix", options.name_prefix]
    if options.allow_below_spent:
        words.append(FLAG)
    return " ".join(words)


def refuse_figure(figure: str) -> None:
    """A figure the worker's loop can't start with must never reach the parameter."""
    if not prompts.MONEY.match(figure):
        raise CloudError(
            f"--month-usd {figure!r} is not valid: an amount in dollars such as 60 or 12.50."
        )
    if Decimal(figure) <= 0:
        raise CloudError(
            f"--month-usd {figure} is not above zero, and the worker's loop can't start with it. "
            f"To stop runs, use `{from_checkout('pause')} --all`, and `{from_checkout('resume')} --all` "
            "to go on. I changed nothing."
        )


def _limit(
    options: LimitOptions, stand_in: StandIn | None, environ: Mapping[str, str], base: Path
) -> int:
    refuse_endpoint_variables(environ)
    figure = options.month_usd
    if figure is not None:
        refuse_figure(figure)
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
    if not by_stack:
        ownership.require_bucket(seen)
    if seen.removing:
        marker = removal.peek(connection.client("s3"), seen.bucket.name, seen.account)
        raise CloudError(f"{REMOVAL} {removal.way_on(marker, stack=by_stack)} I changed nothing.")
    target = _of_stack(seen, base) if by_stack else _of_state(seen)
    values = target.read()
    spend = _spend(target, environ, stand_in)
    say(_current_screen(target, values, spend))
    if figure is None:
        return 0
    wanted = [name for name in target.names if not (name == API and by_stack)]
    if all(values[name] == figure for name in wanted):
        say(f"\nNothing to change: the limit is ${figure}.")
        if by_stack and values[API] != figure:
            say(_apply_the_block(figure))
        return 0
    enforced = values[WORKER if target.has_worker else API]
    if target.has_worker and enforced is None:
        raise CloudError(
            "I found no parameter that holds the worker's limit, so the install is not all "
            "there. I changed nothing. "
            + ("Apply your stack." if by_stack else f"Run `{from_checkout('cloud up')}` first.")
        )
    _refuse_below_spent(
        Decimal(figure), spend, enforced, options.allow_below_spent, figure, target.has_worker
    )
    root = checkout.find()
    if not by_stack:
        try:
            target.places.api_settings()
        except CloudError as error:
            raise CloudError(f"{error} I changed nothing.") from None
        republish.require_sound(connection, target.places.function)
    say(_plan_screen(target, figure, spend))
    if not prompts.confirm():
        say("You didn't type yes, so I changed nothing.")
        return 1
    again = identity.current_account(connection)
    if again != seen.account:
        raise CloudError(
            f"The profile now answers as account {again}, and you read account {seen.account} "
            "on the screen. I changed nothing."
        )
    if settings.removal_started(connection.client("s3"), seen.bucket.name, seen.account):
        raise CloudError("A removal of this install began while you answered. I changed nothing.")
    health_url = stand_in.health_url if stand_in else f"{target.api_url.rstrip('/')}/health"
    return _set(target, root, figure, health_url, _again(options, figure))


def limit(
    options: LimitOptions,
    *,
    stand_in: StandIn | None = None,
    environ: Mapping[str, str] | None = None,
    base: Path | None = None,
) -> int:
    given = dict(os.environ) if environ is None else environ
    with signals.ending_on_hangup():
        return _limit(options, stand_in, given, base or home_directory())
