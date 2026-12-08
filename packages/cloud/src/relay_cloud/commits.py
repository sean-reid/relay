"""The commit each Lambda function was made from, kept in the description of its published
version, which is written when `update` publishes it and read without building anything.

The description belongs to one version, so it can never claim more than was published: a deploy
that sets none leaves the live version with no record, which reads as an unknown commit. OpenTofu
does not track a version's description, so a record changes no plan.
"""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import lambdas, republish, settings
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory, parse
from relay_cloud.parts import FUNCTIONS, Part

RECORD = re.compile(r"^relay ([0-9a-f]{40})$")


def label(commit: str) -> str:
    return f"relay {commit}"


def function_names(inventory: Inventory) -> dict[str, str]:
    """The function name of each part, from the state. A part the state lacks is left out."""
    found = {}
    for part in FUNCTIONS:
        name = inventory.attribute("aws_lambda_function", part.resource, "function_name")
        if name:
            found[part.resource] = name
    return found


def recorded(connection: Connection, names: Mapping[str, str]) -> dict[str, str | None]:
    """The commit recorded on the version each function's live alias serves, by the same keys as
    `names` (the part's resource: broker, lifecycle, notify, api). None where the version has
    no record."""
    lam = connection.client("lambda")
    found: dict[str, str | None] = {}
    for key, function in names.items():
        try:
            version = lam.get_alias(FunctionName=function, Name=republish.ALIAS)["FunctionVersion"]
            text = lam.get_function_configuration(FunctionName=function, Qualifier=version)
        except (ClientError, BotoCoreError, KeyError):
            raise CloudError(
                f"I couldn't read which commit {function} was made from. I changed nothing. Run "
                "the command again to look again."
            ) from None
        match = RECORD.match(str(text.get("Description") or ""))
        found[key] = match.group(1) if match else None
    return found


def is_current(served_sha: str, built_sha: str, record: str | None, head: str) -> bool:
    """Whether a function runs this checkout's commit: its code is this build's, or its version
    says it was made from this commit, which holds when another machine built the same commit
    into other bytes."""
    return served_sha == built_sha or record == head


def behind(
    connection: Connection,
    names: Mapping[str, str],
    packages: Mapping[str, Path],
    head: str,
) -> list[Part]:
    """The functions that exist and run another commit than this checkout's, in update's order."""
    records = recorded(connection, names)
    lam = connection.client("lambda")
    late = []
    for part in FUNCTIONS:
        if part.resource not in names:
            continue
        served = lambdas.served(lam, names[part.resource])
        built = lambdas.package_sha(packages[part.package])
        if not is_current(served.sha, built, records[part.resource], head):
            late.append(part)
    return late


def record_built(
    connection: Connection,
    names: Mapping[str, str],
    packages: Mapping[str, Path],
    head: str,
) -> list[str]:
    """Writes the record for each function whose live code is exactly this build's and that has
    none, by publishing that code again with the description and moving the alias to it. It is the
    same code, so nothing is checked. A function with settings not yet live is left alone, since
    publishing would put them live. Returns the functions it recorded."""
    records = recorded(connection, names)
    lam = connection.client("lambda")
    done = []
    for part in FUNCTIONS:
        function = names.get(part.resource)
        if function is None or records[part.resource] == head:
            continue
        served = lambdas.served(lam, function)
        if served.sha != lambdas.package_sha(packages[part.package]):
            continue
        if republish.pending(connection, function):
            continue
        try:
            version = lam.publish_version(
                FunctionName=function, CodeSha256=served.sha, Description=label(head)
            )["Version"]
            lam.update_alias(FunctionName=function, Name=republish.ALIAS, FunctionVersion=version)
        except (ClientError, BotoCoreError):
            raise CloudError(
                f"I couldn't record the commit on {function}. Nothing else is wrong with it. "
                "Run `uv run relay-cloud update` to record it."
            ) from None
        done.append(function)
    return done


def late_in_state(
    connection: Connection, state: str, packages: Mapping[str, Path], head: str
) -> list[Part]:
    """The functions an install's state holds that run another commit than this checkout's."""
    return behind(connection, function_names(parse(state)), packages, head)


def _say(late: list[Part], head: str) -> str:
    names = [p.label if p.resource == "api" else p.label.lower() for p in late]
    who = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{who} {'runs' if len(names) == 1 else 'run'} another commit than {head[:12]}"


def say_late(late: list[Part], head: str, url: str) -> str:
    return (
        f"relay is set up at {url}, but the {_say(late, head)}, which is the commit this "
        "checkout is at. I changed nothing. Run `uv run relay-cloud update` to bring every part "
        "to it."
    )


def note_late(late: list[Part], head: str) -> str:
    return (
        f"The {_say(late, head)}. `up` leaves it as it is. When it is done, run "
        "`uv run relay-cloud update` to bring every part to this commit."
    )


def refuse_adding_a_worker(late: list[Part], head: str) -> CloudError:
    return CloudError(
        f"This install's {_say(late, head)}, which is the commit this checkout is at, and `up` "
        "would add the worker and the functions around it at that commit. They would meet "
        "code that does not know what they know. I changed nothing. Run "
        "`uv run relay-cloud update` first, then run `uv run relay-cloud up` again."
    )


def record_after_install(
    connection: Connection,
    s3: Any,
    bucket: str,
    account: str,
    packages: Mapping[str, Path],
    head: str,
) -> str | None:
    """Records the commit on each function `up` has just made. A failure is returned as text, since
    the install itself is whole."""
    state = settings.state_text(s3, bucket, account)
    if state is None:
        return None
    try:
        record_built(connection, function_names(parse(state)), packages, head)
    except CloudError as error:
        return str(error)
    return None
