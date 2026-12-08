"""Proof that an install is the one `up` made here, before `status` describes it or `down` removes
it. Every check reads, and a failed one names what it found.

Names alone prove nothing: a deployment made by hand in another account has the same ones, and so
can a second install in this account. The state bucket's name is derived from the account, region
and prefix, the state must say it was made in this account and region, and everything found by
name in the account must be recorded in that state.
"""

import re
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import existing
from relay_cloud.errors import CloudError
from relay_cloud.install import Install
from relay_cloud.inventory import Inventory, parse

CONFIG_TABLE = "/relay/config/table_name"
CONFIG_INPUTS = "/relay/config/inputs_bucket"


def _nothing(install: Install, why: str) -> CloudError:
    others = f" The account does have {install.found.describe()}." if install.found else ""
    return CloudError(
        f"Nothing here was set up by relay-cloud up: {why}.{others} "
        "I changed nothing. If relay is somewhere else, check --profile, --region and "
        "--name-prefix."
    )


def require_bucket(install: Install) -> None:
    name, state = install.bucket.name, install.bucket
    where = f"account {install.account}, region {install.region}, prefix {install.prefix}"
    if not state.exists:
        raise _nothing(install, f"there is no state bucket {name} for {where}")
    if state.problems:
        raise _nothing(install, f"the bucket {name} exists, but {'; '.join(state.problems)}")
    if install.location != install.region:
        raise _nothing(
            install, f"the bucket {name} is in {install.location}, not in {install.region}"
        )
    stored = install.settings
    if stored is None:
        raise _nothing(install, f"the bucket {name} holds no settings from this command")
    if not existing.made_here(stored, install.account, install.region, install.prefix):
        raise _nothing(
            install,
            f"the settings in {name} say {stored.created_by}, account {stored.account}, region "
            f"{stored.region}, prefix {stored.name_prefix}, which is not {where}",
        )


def _expected(prefix: str) -> list[tuple[str, str, str, str]]:
    """(type, resource name, attribute, the pattern the attribute must match)."""
    quoted = re.escape(prefix)
    return [
        ("aws_dynamodb_table", "main", "name", f"{quoted}-main"),
        ("aws_lambda_function", "api", "function_name", f"{quoted}-api"),
        ("aws_iam_role", "api", "name", f"{quoted}-api"),
        ("aws_s3_bucket", "data", "id", f"{quoted}-(inputs|evidence|reports)-[0-9a-f]{{8}}"),
        ("aws_s3_bucket", "dashboard", "id", f"{quoted}-dashboard-[0-9a-f]{{8}}"),
    ]


def _state(install: Install, inventory: Inventory) -> None:
    name = install.bucket.name
    accounts = inventory.accounts()
    if inventory.resources and accounts != {install.account}:
        shown = ", ".join(sorted(accounts)) or "no account"
        raise _nothing(
            install,
            f"the platform state in {name} was made in {shown}, not only in {install.account}. "
            "It looks copied from another account",
        )
    foreign = sorted(inventory.regions() - {install.region})
    if foreign:
        raise _nothing(
            install,
            f"the platform state in {name} records resources in {', '.join(foreign)}, and this "
            f"is {install.region}. It looks copied from another region",
        )
    for kind, resource, attribute, pattern in _expected(install.prefix):
        for found in inventory.of(kind):
            value = str(found.attributes.get(attribute) or "")
            if found.name == resource and not re.fullmatch(pattern, value):
                raise _nothing(
                    install,
                    f"the platform state in {name} records {kind} {value or '(no name)'}, which "
                    f"is not named for the prefix {install.prefix}. It looks like another "
                    "install's",
                )


def _names(install: Install, state: str) -> None:
    held = existing.recorded(state)
    unrecorded = [label for kind, key, label in install.found.owned() if (kind, key) not in held]
    if unrecorded:
        raise CloudError(
            f"{', '.join(unrecorded)} {'is' if len(unrecorded) == 1 else 'are'} in account "
            f"{install.account} under the names this install uses, and the platform state does "
            "not record "
            f"{'it' if len(unrecorded) == 1 else 'them'}. Something else made "
            f"{'it' if len(unrecorded) == 1 else 'them'}, so I won't count "
            f"{'it' if len(unrecorded) == 1 else 'them'} as relay's. I changed nothing."
        )


def verify(install: Install) -> Inventory:
    """The inventory of the install's state when every check passes, else a CloudError."""
    require_bucket(install)
    if install.state is None:
        raise CloudError(
            f"The state bucket {install.bucket.name} is there, but it holds no platform state, so "
            "relay-cloud up didn't get as far as creating the platform. Run "
            "`uv run relay-cloud up` to finish it. I changed nothing."
        )
    inventory = parse(install.state)
    _state(install, inventory)
    _names(install, install.state)
    return inventory


def _plain(ssm: Any, name: str) -> str | None:
    try:
        return str(ssm.get_parameter(Name=name)["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise CloudError(f"I couldn't read {name}. I changed nothing.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach Parameter Store to read {name}.") from None


def verify_parameters(ssm: Any, inventory: Inventory) -> None:
    """Parameters are one set per account and region, so another install may have written them.
    The two plain ones that name this install's table and bucket must match the state's."""
    table = inventory.attribute("aws_dynamodb_table", "main", "name")
    inputs = next((r.id for r in inventory.of("aws_s3_bucket") if r.index == "inputs"), None)
    for name, expected in ((CONFIG_TABLE, table), (CONFIG_INPUTS, inputs)):
        value = _plain(ssm, name)
        if value is not None and value != expected:
            raise CloudError(
                f"{name} says {value}, and this install's state records {expected}. "
                "Another install in this account wrote the settings under /relay/, so the "
                "parameters there are not this install's to remove. I changed nothing."
            )
