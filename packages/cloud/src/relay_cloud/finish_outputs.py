"""The outputs the owner's stack printed, read as if nothing in them could be trusted: each value
has the form this install's names give it, and each thing it names is in this account, is made
by the block `module` recorded, and runs the packages `module` uploaded."""

import base64
import contextlib
import json
import re
import sys
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import existing, finish_command, sentences
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.module_block import FINISH_OUTPUTS
from relay_cloud.module_record import Record

LIST_OUTPUTS = ("worker_ssm_parameters", "api_scopes", "bucket_names")
DIGEST = re.compile(r"-([0-9a-f]{12})\.zip$")


def how_to_get_them(**given: Any) -> str:
    return (
        "I read the outputs of your stack from a file or from standard input, and never run "
        f"Terraform or OpenTofu myself. Run this{sentences.where_to_run()}:\n"
        f"  {finish_command.command(**given)}\n"
        "with `tofu` in place of `terraform` if that is what you use, and the folder of your "
        "stack in place of PATH_TO_YOUR_STACK. If your stack calls the output something else, "
        "use that name."
    )


def read_source(source: str) -> str:
    """The outputs, from the file or from standard input. After standard input, the terminal is
    asked for answers if there is one."""
    if source != "-":
        try:
            return Path(source).read_text()
        except (OSError, UnicodeDecodeError) as error:
            raise CloudError(
                f"I couldn't read {source}: {getattr(error, 'strerror', None) or 'not text'}. "
                "I changed nothing."
            ) from None
    text = sys.stdin.read()
    with contextlib.suppress(OSError):
        sys.stdin = open("/dev/tty")  # noqa: SIM115
    return text


def _bad(why: str) -> CloudError:
    return CloudError(f"{why} I changed nothing.")


def parse(text: str) -> dict[str, Any]:
    """The JSON object `terraform output -json relay` prints."""
    if not text.strip():
        raise _bad(
            "There is nothing in the outputs, which is what a stack prints when the block is "
            "not applied yet, or has no output of that name. Apply the block, then run me again."
        )
    try:
        found = json.loads(text)
    except ValueError:
        raise _bad(
            "The outputs are not JSON. They are what `terraform output -json relay` prints."
        ) from None
    if not isinstance(found, dict):
        raise _bad(
            "The outputs are not an object. They are what `terraform output -json relay` prints."
        )
    if "value" in found and set(found) <= {"value", "type", "sensitive"}:
        raise _bad(
            "These look like the whole of `terraform output -json`. I need the one output the "
            "block adds: `terraform output -json relay`."
        )
    return found


def _string(values: dict[str, Any], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"The output {name} is missing, empty or not text.")
    if name != "cli_env" and any(char.isspace() for char in value):
        raise _bad(f"The output {name} has white space in it.")
    return value


def _matches(name: str, value: str, pattern: str) -> None:
    if not re.fullmatch(pattern, value):
        raise _bad(f"The output {name} is {value!r}, which is not the form this install gives it.")


def _https(name: str, value: str, host: str) -> str:
    try:
        parts = urlsplit(value)
        port = parts.port
        hostname = parts.hostname or ""
    except ValueError:
        raise _bad(f"The output {name} is {value!r}, which is not an address.") from None
    if port is not None:
        raise _bad(
            f"The output {name} is {value!r}, which has a port, and this install's has none."
        )
    if (
        parts.scheme != "https"
        or not re.fullmatch(host, hostname)
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username
    ):
        raise _bad(f"The output {name} is {value!r}, which is not an address this install has.")
    return hostname


def check_forms(values: dict[str, Any], record: Record) -> dict[str, dict[str, Any]]:
    """Every output the block adds is there and has the form it has for this install. The
    result has the shape `tofu output -json` has: each name maps to {"value": ...}."""
    missing = [name for name in FINISH_OUTPUTS if name not in values]
    if missing:
        raise _bad(f"The outputs lack {', '.join(missing)}. Are they from this block?")
    prefix, region = re.escape(record.name_prefix), re.escape(record.region)
    text = {name: _string(values, name) for name in FINISH_OUTPUTS if name not in LIST_OUTPUTS}
    _https("api_url", text["api_url"], rf"[a-z0-9]+\.execute-api\.{region}\.amazonaws\.com")
    _https("auth_url", text["auth_url"], rf"[a-z0-9-]+\.auth\.{region}\.amazoncognito\.com")
    _https("dashboard_url", text["dashboard_url"], r"[A-Za-z0-9.-]+")
    _matches("user_pool_id", text["user_pool_id"], rf"{region}_[A-Za-z0-9]+")
    expected_issuer = f"https://cognito-idp.{record.region}.amazonaws.com/{text['user_pool_id']}"
    if text["issuer_url"] != expected_issuer:
        raise _bad(f"The output issuer_url is {text['issuer_url']!r}, not {expected_issuer}.")
    _matches("dashboard_bucket", text["dashboard_bucket"], rf"{prefix}-dashboard-[0-9a-f]{{8}}")
    _matches("dashboard_distribution_id", text["dashboard_distribution_id"], r"[A-Z0-9]{8,20}")
    for name in ("dashboard_client_id", "cli_client_id"):
        _matches(name, text[name], r"[a-z0-9]{10,40}")
    for name, wanted in (
        ("api_function_name", f"{record.name_prefix}-api"),
        ("lifecycle_function_name", f"{record.name_prefix}-lifecycle"),
        ("notify_function_name", f"{record.name_prefix}-notify"),
        ("github_token_function_name", f"{record.name_prefix}-github-token"),
        ("table_name", f"{record.name_prefix}-main"),
    ):
        if text[name] != wanted:
            raise _bad(f"The output {name} is {text[name]!r}, and this install has {wanted!r}.")
    _matches("module_digest", text["module_digest"], r"[0-9a-f]{64}")
    _matches("worker_instance_id", text["worker_instance_id"], r"i-[0-9a-f]{8,17}")
    _matches("worker_data_volume_id", text["worker_data_volume_id"], r"vol-[0-9a-f]{8,17}")
    _matches("worker_zone", text["worker_zone"], rf"{region}[a-z]")
    names = values["bucket_names"]
    suffix = text["dashboard_bucket"].rsplit("-", 1)[1]
    if not isinstance(names, dict) or set(names) != {"inputs", "evidence", "reports"}:
        raise _bad("The output bucket_names is not the three data buckets by purpose.")
    for key, name in names.items():
        if name != f"{record.name_prefix}-{key}-{suffix}":
            raise _bad(f"The {key} bucket in the outputs is {name!r}, not this install's.")
    parameters = values["worker_ssm_parameters"]
    if not isinstance(parameters, list) or not all(
        isinstance(p, str) and p.startswith("/relay/secrets/") for p in parameters
    ):
        raise _bad("The output worker_ssm_parameters is not a list of parameter names.")
    scopes = values["api_scopes"]
    scopes = list(scopes.values()) if isinstance(scopes, dict) else scopes
    if (
        not isinstance(scopes, list)
        or not scopes
        or not all(isinstance(s, str) and s for s in scopes)
    ):
        raise _bad("The output api_scopes is not a list of scopes.")
    if text["cli_env"] != settings_text({**text, "api_scopes": scopes}):
        raise _bad(
            "The output cli_env is not what the other outputs make: it has a line they do not "
            "give, or lacks one."
        )
    return {name: {"value": values[name]} for name in FINISH_OUTPUTS}


def settings_text(values: dict[str, Any]) -> str:
    """The CLI's settings file, made from the checked values and not copied from cli_env."""
    scopes = " ".join(["openid", "email", *values["api_scopes"]])
    return "\n".join(
        [
            f"RELAY_API_URL={values['api_url']}",
            f"RELAY_AUTH_URL={values['auth_url']}",
            f"RELAY_AUTH_ISSUER={values['issuer_url']}",
            f"RELAY_CLI_CLIENT_ID={values['cli_client_id']}",
            f"RELAY_AUTH_SCOPES={scopes}",
            "",
        ]
    )


def _digest(key: str) -> str:
    found = DIGEST.search(key)
    return found.group(1) if found else ""


DENIED = {
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "UnauthorizedAccess",
    "403",
}
NOT_FOUND = {
    "ResourceNotFoundException",
    "404",
    "NoSuchBucket",
    "NotFound",
    "NoSuchDistribution",
    "InvalidInstanceID.NotFound",
    "InvalidVolume.NotFound",
}


def asked[T](action: str, call: Callable[[], T]) -> T:
    """One call the checks make. A denied one names the permission that is missing, and one that
    finds nothing says the outputs name something this account does not have."""
    try:
        return call()
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in DENIED:
            raise CloudError(
                f"The profile may not call {action}, which I need to check the outputs against "
                f"the account. I changed nothing. Allow {action} and run me again."
            ) from None
        if code in NOT_FOUND:
            raise _bad(
                f"Something the outputs name is not in this account ({code} from {action}). "
                "They are from another install."
            ) from None
        raise CloudError(
            f"I couldn't check the outputs: {action} answered {code or 'an error'}. "
            "I changed nothing. Run me again."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach AWS for {action} ({type(error).__name__}). I changed nothing. "
            "Run me again."
        ) from None


def _code(lam: Any, function: str) -> str:
    code = asked(
        "lambda:GetFunctionConfiguration",
        lambda: lam.get_function_configuration(FunctionName=function)["CodeSha256"],
    )
    return str(code)


def check_account(
    connection: Connection,
    outputs: dict[str, dict[str, Any]],
    record: Record,
    known: Mapping[str, str] | None = None,
) -> None:
    """The things the outputs name are this account's, this prefix's, made by this block, and
    running the packages that were recorded, or code the commit file records."""
    found = existing.look(connection, record.name_prefix)
    if not found.owned():
        raise _bad(
            f"Account {record.account} has none of relay's functions, tables or roles in "
            f"{record.region}, so the block is not applied here yet, or these outputs are from "
            "another account. Apply it with the profile you gave me, then run me again."
        )
    check_found(connection, outputs, record, found, known or {})


def _field(answer: Any, *path: str | int) -> Any:
    """A field of an answer from AWS. One that is not there is a sentence that names it."""
    here = answer
    for step in path:
        try:
            here = here[step]
        except (KeyError, IndexError, TypeError):
            raise _bad(
                f"AWS answered without the field {'.'.join(str(s) for s in path)}, so I can't "
                "check the outputs. Run me again, and if it keeps happening, check that the "
                "outputs are from this install."
            ) from None
    return here


def _head_bucket(s3: Any, name: str, account: str) -> None:
    try:
        s3.head_bucket(Bucket=name, ExpectedBucketOwner=account)
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code")) in {"403", "Forbidden"}:
            raise _bad(
                f"AWS refused the dashboard bucket {name}. Either it is not account {account}'s, "
                "so the outputs are from another install, or the profile may not call "
                "s3:ListBucket on it. Check which, and run me again."
            ) from None
        raise


def check_found(
    connection: Connection,
    outputs: dict[str, dict[str, Any]],
    record: Record,
    found: existing.Found,
    known: Mapping[str, str],
) -> None:
    value = {name: outputs[name]["value"] for name in outputs}
    api_id = (urlsplit(value["api_url"]).hostname or "").split(".")[0]
    for kind, ident, held in (
        ("user pool", value["user_pool_id"], found.pools),
        ("HTTP API", api_id, found.apis),
        ("dashboard distribution", value["dashboard_distribution_id"], found.distributions),
    ):
        if ident not in held:
            raise _bad(
                f"The {kind} {ident} in the outputs is not one of this account's relay "
                f"{record.name_prefix} resources. The outputs are from another install."
            )
    if found.function != value["api_function_name"] or found.table != value["table_name"]:
        raise _bad("The function or the table in the outputs is not in this account.")
    api, broker = _digest(record.api_artifact["s3_key"]), _digest(record.broker_artifact["s3_key"])
    lam, s3, ec2 = (connection.client(name) for name in ("lambda", "s3", "ec2"))
    cognito, cloudfront = connection.client("cognito-idp"), connection.client("cloudfront")
    for name, wanted in (
        ("api_function_name", api),
        ("lifecycle_function_name", api),
        ("notify_function_name", api),
        ("github_token_function_name", broker),
    ):
        code = _code(lam, value[name])
        if base64.b64decode(code).hex()[:12] != wanted and code not in known:
            raise _bad(
                f"{value[name]} does not run a package `module` uploaded or code the commit file "
                "records. It was changed since, or the block was applied with other packages."
            )
    for name in (value["dashboard_bucket"], *value["bucket_names"].values()):
        asked("s3:ListBucket", partial(_head_bucket, s3, name, record.account))
    named = asked(
        "lambda:GetFunctionConfiguration",
        lambda: lam.get_function_configuration(FunctionName=value["api_function_name"]),
    )
    variables = (named.get("Environment") or {}).get("Variables") or {}
    for key, variable in (
        ("inputs", "RELAY_INPUTS_BUCKET"),
        ("evidence", "RELAY_EVIDENCE_BUCKET"),
        ("reports", "RELAY_REPORTS_BUCKET"),
    ):
        if variables.get(variable) != value["bucket_names"][key]:
            raise _bad(
                f"The function {value['api_function_name']} does not name the {key} bucket the "
                "outputs give, so the outputs are not from this install."
            )
    machine = asked(
        "ec2:DescribeInstances",
        lambda: ec2.describe_instances(InstanceIds=[value["worker_instance_id"]]),
    )
    instance = _field(machine, "Reservations", 0, "Instances", 0)
    zone = _field(instance, "Placement", "AvailabilityZone")
    names = {t.get("Key"): t.get("Value") for t in instance.get("Tags") or []}
    disk = asked(
        "ec2:DescribeVolumes",
        lambda: ec2.describe_volumes(VolumeIds=[value["worker_data_volume_id"]]),
    )
    disk = _field(disk, "Volumes", 0)
    if zone != value["worker_zone"] or _field(disk, "AvailabilityZone") != zone:
        raise _bad(
            f"The worker is in {zone} and its disk in {_field(disk, 'AvailabilityZone')}, and the "
            f"outputs say {value['worker_zone']}. They are from another install."
        )
    if names.get("Name") != f"{record.name_prefix}-worker":
        raise _bad(f"The machine {value['worker_instance_id']} is not this install's worker.")
    held_by = [a.get("InstanceId") for a in disk.get("Attachments") or []]
    tags = {t.get("Key"): t.get("Value") for t in disk.get("Tags") or []}
    if value["worker_instance_id"] not in held_by and (
        held_by or tags.get("Name") != f"{record.name_prefix}-worker-data"
    ):
        raise _bad(
            f"The disk {value['worker_data_volume_id']} is not attached to this install's worker "
            "and does not carry its name. The outputs are from another install."
        )
    pool_id = value["user_pool_id"]
    pool = asked(
        "cognito-idp:DescribeUserPool", lambda: cognito.describe_user_pool(UserPoolId=pool_id)
    )
    pool = _field(pool, "UserPool")
    auth_host = urlsplit(value["auth_url"]).hostname or ""
    if auth_host != f"{pool.get('Domain')}.auth.{record.region}.amazoncognito.com":
        raise _bad("The output auth_url is not the sign-in address of this install's user pool.")
    for name, client_name in (
        ("dashboard_client_id", f"{record.name_prefix}-dashboard"),
        ("cli_client_id", f"{record.name_prefix}-cli"),
    ):
        client = asked(
            "cognito-idp:DescribeUserPoolClient",
            partial(cognito.describe_user_pool_client, UserPoolId=pool_id, ClientId=value[name]),
        )
        client = _field(client, "UserPoolClient")
        if client.get("ClientName") != client_name:
            raise _bad(f"The output {name} is not this install's {client_name} app client.")
    servers = asked(
        "cognito-idp:ListResourceServers",
        lambda: cognito.list_resource_servers(UserPoolId=pool_id, MaxResults=50),
    )
    servers = _field(servers, "ResourceServers")
    wanted_scopes = sorted(
        f"{server.get('Identifier')}/{scope.get('ScopeName')}"
        for server in servers
        if server.get("Identifier") == f"{record.name_prefix}-api"
        for scope in server.get("Scopes") or []
    )
    given = value["api_scopes"]
    given = sorted(given.values() if isinstance(given, dict) else given)
    if not wanted_scopes or given != wanted_scopes:
        raise _bad(
            "The output api_scopes are not the scopes of this install's own resource server: "
            f"{', '.join(wanted_scopes) or 'it has none'}."
        )
    shown = asked(
        "cloudfront:GetDistribution",
        lambda: cloudfront.get_distribution(Id=value["dashboard_distribution_id"]),
    )
    shown = _field(shown, "Distribution")
    aliases = _field(shown, "DistributionConfig").get("Aliases", {}).get("Items", [])
    if (urlsplit(value["dashboard_url"]).hostname or "") not in [
        _field(shown, "DomainName"),
        *aliases,
    ]:
        raise _bad(
            "The output dashboard_url is not an address of this install's dashboard distribution."
        )
    origins = [
        o.get("DomainName", "") for o in _field(shown, "DistributionConfig", "Origins", "Items")
    ]
    if not any(origin.startswith(f"{value['dashboard_bucket']}.s3") for origin in origins):
        raise _bad(
            "The output dashboard_bucket is not the bucket this install's dashboard distribution "
            "serves."
        )
