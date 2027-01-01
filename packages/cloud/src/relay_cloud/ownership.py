"""Proof that an install is the one `up` made here, before `status` describes it or `down` removes
it. Every check reads, and a failed one names what it found.

Names alone prove nothing: a deployment made by hand in another account has the same ones, and so
can a second install in this account. The state bucket's name is derived from the account, region
and prefix, the state must say it was made in this account and region, and everything found by
name in the account must be recorded in that state.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import existing, sentences
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.install import Install
from relay_cloud.inventory import Inventory, parse
from relay_cloud.source import Source
from relay_domain.commandline import from_checkout, relay_command

CONFIG_TABLE = "/relay/config/table_name"
CONFIG_INPUTS = "/relay/config/inputs_bucket"
GONE = existing.MISSING | {"NotFoundException", "NoSuchDistribution", "InvalidInstanceID.NotFound"}


def _nothing(install: Install, why: str) -> CloudError:
    others = f" The account does have {install.found.describe()}." if install.found else ""
    return CloudError(
        f"Nothing here was set up by {relay_command('cloud up')}: {why}.{others} "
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


def _expected(prefix: str) -> list[tuple[str, str, str]]:
    """(type, attribute, the pattern it must match) for every resource of the type, whatever its
    address. A bucket's pattern names its own key, so a foreign bucket imported at a declared
    address does not pass as the declared one."""
    quoted = re.escape(prefix)
    return [
        ("aws_dynamodb_table", "name", f"{quoted}-main"),
        ("aws_cloudwatch_event_rule", "name", f"{quoted}-(lifecycle-schedule|images)"),
        ("aws_lambda_function", "function_name", f"{quoted}-[a-z0-9-]+"),
        ("aws_iam_role", "name", f"{quoted}-[a-z0-9-]+"),
        ("aws_ecr_repository", "name", f"{quoted}-[a-z0-9-]+"),
        ("aws_codebuild_project", "name", f"{quoted}-images"),
        ("aws_sns_topic", "name", f"{quoted}-owner(-alarms)?"),
        ("aws_cognito_user_pool", "name", f"{quoted}-owner"),
        ("aws_apigatewayv2_api", "name", f"{quoted}-api"),
        ("aws_cloudfront_distribution", "comment", f"{quoted} dashboard"),
    ]


def _bucket_pattern(prefix: str) -> str:
    return f"{re.escape(prefix)}-(inputs|evidence|reports|dashboard)-[0-9a-f]{{8}}"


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
    named = [
        (found, attribute, pattern)
        for kind, attribute, pattern in _expected(install.prefix)
        for found in inventory.of(kind)
    ] + [(found, "id", _bucket_pattern(install.prefix)) for found in inventory.of("aws_s3_bucket")]
    for found, attribute, pattern in named:
        value = str(found.attributes.get(attribute) or "")
        if not re.fullmatch(pattern, value):
            raise _nothing(
                install,
                f"the platform state in {name} records {found.address} as {value or '(no name)'}, "
                f"which is not named for the prefix {install.prefix}. It looks like another "
                "install's, or something added to this one",
            )


def _names(install: Install, state: str, accepted: frozenset[tuple[str, str]]) -> None:
    held = existing.recorded(state) | accepted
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


def verify(install: Install, listed: frozenset[tuple[str, str]] = frozenset()) -> Inventory:
    """The inventory of the install's state when every check passes, else a CloudError."""
    require_bucket(install)
    if install.state is None:
        raise CloudError(
            f"The state bucket {install.bucket.name} is there, but it holds no platform state, so "
            f"{relay_command('cloud up')} didn't get as far as creating the platform. Run "
            f"`{from_checkout('cloud up')}` to finish it. I changed nothing."
        )
    inventory = parse(install.state)
    _state(install, inventory)
    _names(install, install.state, frozenset() if inventory.resources else listed)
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
        if expected is not None and value is not None and value != expected:
            raise CloudError(
                f"{name} says {value}, and this install's state records {expected}. "
                "Another install in this account wrote the settings under /relay/, so the "
                "parameters there are not this install's to remove. I changed nothing."
            )


def _live(read: Callable[[str], Any], what: str, ident: str, wanted: str) -> None:
    """A recorded id whose live thing carries another name is not what the state says it is."""
    try:
        name = read(ident)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in GONE:
            return
        raise CloudError(
            f"I couldn't read {what} {ident} to check its name. I changed nothing."
        ) from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach AWS to check the name of {what} {ident}.") from None
    if name != wanted:
        raise CloudError(
            f"The state records {what} {ident}, and in the account it is called {name!r}, not "
            f"{wanted!r}. The state does not describe what is there, so I won't remove it. "
            "I changed nothing."
        )


def _tag(found: dict[str, Any]) -> str | None:
    tags = found["Reservations"][0]["Instances"][0].get("Tags", [])
    return next((t["Value"] for t in tags if t["Key"] == "Name"), None)


def verify_live(connection: Connection, inventory: Inventory, prefix: str) -> None:
    """The things recorded by an id alone, which carry no prefix, must be called what this
    prefix calls them in the account."""
    pools, gateway = connection.client("cognito-idp"), connection.client("apigatewayv2")
    cloudfront, ec2 = connection.client("cloudfront"), connection.client("ec2")
    for pool in inventory.of("aws_cognito_user_pool"):
        _live(
            lambda i: pools.describe_user_pool(UserPoolId=i)["UserPool"]["Name"],
            "the user pool",
            pool.id,
            f"{prefix}-owner",
        )
    for api in inventory.of("aws_apigatewayv2_api"):
        _live(lambda i: gateway.get_api(ApiId=i)["Name"], "the HTTP API", api.id, f"{prefix}-api")
    for dist in inventory.of("aws_cloudfront_distribution"):
        _live(
            lambda i: cloudfront.get_distribution(Id=i)["Distribution"]["DistributionConfig"][
                "Comment"
            ],
            "the distribution",
            dist.id,
            f"{prefix} dashboard",
        )
    for machine in inventory.of("aws_instance"):
        _live(
            lambda i: _tag(ec2.describe_instances(InstanceIds=[i])),
            "the worker machine",
            machine.id,
            f"{prefix}-worker",
        )


DECLARED = re.compile(r'^\s*resource\s+"([a-z0-9_]+)"\s+"([A-Za-z0-9_-]+)"', re.MULTILINE)
MOVED = re.compile(r"^\s*moved\s*\{(.*?)\}", re.MULTILINE | re.DOTALL)
FROM = re.compile(r"\bfrom\s*=\s*([^\s}]+)")
BUCKET_KEYS = re.compile(r"data_buckets\s*=\s*toset\(\[([^\]]*)\]\)")
SOURCES = ("infra/platform", "infra/relay")
PARAMETER_MAPS = {"worker_config": "/relay/config/", "worker_hand_edited": ""}


@dataclass(frozen=True)
class Declared:
    """What the checkout's platform configuration makes: its resources, the addresses its moved
    blocks say things were renamed from, and the keys it gives its for_each resources."""

    resources: set[tuple[str, str]]
    renamed_from: set[tuple[str, str]]
    keys: dict[tuple[str, str], set[str]]


def _block(text: str, name: str) -> str | None:
    """The body of `name = { ... }`, found by matching braces."""
    found = re.search(rf"\b{name}\s*=\s*\{{", text)
    if found is None:
        return None
    depth, index = 1, found.end()
    while depth and index < len(text):
        depth += {"{": 1, "}": -1}.get(text[index], 0)
        index += 1
    return text[found.end() : index - 1]


def _top_keys(body: str) -> set[str]:
    keys, depth = set(), 0
    for line in body.splitlines():
        if depth == 0:
            match = re.match(r'\s*"?([A-Za-z0-9_/.-]+)"?\s*=', line)
            if match:
                keys.add(match.group(1))
        depth += line.count("{") - line.count("}")
    return keys


def declared(source: Source) -> Declared:
    """Read from infra/platform and, where it exists, infra/relay."""
    resources: set[tuple[str, str]] = set()
    renamed: set[tuple[str, str]] = set()
    keys: dict[tuple[str, str], set[str]] = {}
    for relative in SOURCES:
        folder = source.root / relative
        for path in sorted(folder.rglob("*.tf")) if folder.is_dir() else []:
            if ".terraform" in path.parts:
                continue
            text = path.read_text()
            resources |= {(m.group(1), m.group(2)) for m in DECLARED.finditer(text)}
            for moved in MOVED.finditer(text):
                origin = FROM.search(moved.group(1))
                if origin:
                    parts = re.sub(r"\[[^\]]*\]", "", origin.group(1)).split(".")
                    if len(parts) >= 2:
                        renamed.add((parts[-2], parts[-1]))
            buckets = BUCKET_KEYS.search(text)
            if buckets:
                keys[("aws_s3_bucket", "data")] = set(re.findall(r'"([^"]+)"', buckets.group(1)))
            for name in PARAMETER_MAPS:
                body = _block(text, name)
                if body is not None:
                    keys[("aws_ssm_parameter", name)] = _top_keys(body)
    if not resources:
        raise CloudError(
            f"I can't read which resources {sentences.here()}'s infra declares, so I can't tell "
            "whether the state holds anything the owner added. I changed nothing."
        )
    return Declared(resources, renamed, keys)


def verify_declared(inventory: Inventory, source: Source, prefix: str) -> None:
    """Everything the state records must be something the checkout's configuration makes, or
    something it renamed, since a removal deletes everything recorded and empties buckets first. A
    resource added to the state by hand or by an import is named and stops the run, and so is a
    for_each key the infra does not have: the key is never taken from the state."""
    known = declared(source)
    allowed = known.resources | known.renamed_from
    extra = [r.address for r in inventory.resources if (r.type, r.name) not in allowed]
    if extra:
        shown = ", ".join(extra[:5]) + (", ..." if len(extra) > 5 else "")
        raise CloudError(
            f"The platform state records {shown}, which {sentences.here()}'s infra does not declare. "
            f"Something was added to this state, or {sentences.here()} is not the one that made it: a "
            "state from before a rename needs a relay that still names the old address in a "
            f"`moved` block. {sentences.get_the_release()} that made the install, or take what was added "
            "out of the state, because a removal deletes everything the state records. I "
            "changed nothing."
        )
    for found in inventory.resources:
        wanted = known.keys.get((found.type, found.name))
        if wanted is None or not isinstance(found.index, str):
            continue
        if found.index not in wanted:
            raise CloudError(
                f"The platform state records {found.address}, and {sentences.here()}'s infra has no "
                f"{found.index!r} for it. I changed nothing."
            )
        expected = {
            ("aws_s3_bucket", "data"): f"{prefix}-{found.index}-",
            ("aws_ssm_parameter", "worker_config"): f"/relay/config/{found.index}",
            ("aws_ssm_parameter", "worker_hand_edited"): found.index,
        }[(found.type, found.name)]
        if not found.id.startswith(expected) or (
            found.type == "aws_ssm_parameter" and found.id != expected
        ):
            raise CloudError(
                f"The platform state records {found.address} as {found.id}, which is not what "
                f"{sentences.here()}'s infra names it. I changed nothing."
            )
