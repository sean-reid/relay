"""The block `module` prints: the providers to use if the stack has none, the module call and the
outputs `finish` reads.

It is made from the record alone, so it is the same every time, and holds no secret.
"""

from typing import Any

from relay_cloud import finish_command, sentences
from relay_cloud.errors import CloudError
from relay_cloud.module_record import Record
from relay_cloud.prices import Worker
from relay_cloud.release import REPOSITORY
from relay_cloud.run import platform_values
from relay_domain.commandline import relay_command

FINISH_OUTPUTS = (
    "api_url",
    "auth_url",
    "issuer_url",
    "cli_env",
    "dashboard_url",
    "dashboard_bucket",
    "dashboard_distribution_id",
    "user_pool_id",
    "dashboard_client_id",
    "cli_client_id",
    "api_scopes",
    "api_function_name",
    "table_name",
    "bucket_names",
    "github_token_function_name",
    "lifecycle_function_name",
    "notify_function_name",
    "module_digest",
    "worker_instance_id",
    "worker_data_volume_id",
    "worker_zone",
    "worker_ssm_parameters",
)
OPTIONAL = (
    "  # Routing advice. A repository asked about has its brief and task goals sent to a",
    "  # classification service when a run is submitted, and none is unless you say so:",
    '  # routing_repositories          = ["owner/name"]',
    "  # routing_all_repositories      = true",
    '  # routing_excluded_repositories = ["owner/name"]',
    "  # routing_daily_limit           = 500",
    "",
    "  # The worker makes its own network unless you give it one. If you do, remove",
    "  # worker_availability_zone above, since the zone is the subnet's:",
    '  # worker_network = { subnet_id = "subnet-...", security_group_id = "sg-..." }',
    "",
    '  # tags = { team = "..." }',
    '  # permissions_boundary_arn = "arn:aws:iam::...:policy/..."',
    '  # alarm_topic = { arn = "arn:aws:sns:...:..." }',
)


def source(release: str) -> str:
    return f"git::https://github.com/{REPOSITORY}.git//infra/relay?ref={release}"


class Reference(str):
    """An expression, printed as it is."""


def _text(value: str) -> str:
    """A quoted HCL string: quotes, backslashes, line breaks and everything outside printable
    ASCII are escaped, and a `${` or `%{` is written so it is not a template."""
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise CloudError("An answer holds a character that is half of a pair, which I can't write.")
    escaped = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
    out = []
    for index, char in enumerate(value):
        code = ord(char)
        following = value[index + 1 : index + 2]
        if char in escaped:
            out.append(escaped[char])
        elif code < 0x20 or 0x7F <= code <= 0xFFFF:
            out.append(f"\\u{code:04X}")
        elif code > 0xFFFF:
            out.append(f"\\U{code:08X}")
        elif char in "$%" and following == "{":
            out.append(char * 2)
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _value(value: Any, indent: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Reference):
        return str(value)
    if isinstance(value, str):
        return _text(value)
    inner = indent + "  "
    return "{\n" + _rows(value, inner) + f"\n{indent}}}"


def _rows(values: dict[str, Any], indent: str) -> str:
    """One `key = value` per line. A value that spans lines ends the group of lines above it, as
    `tofu fmt` aligns them: each group to its own longest name."""
    out: list[str] = []
    group: list[tuple[str, str]] = []

    def flush() -> None:
        width = max((len(key) for key, _ in group), default=0)
        out.extend(f"{indent}{key.ljust(width)} = {text}" for key, text in group)
        group.clear()

    for key, item in values.items():
        text = _value(item, indent)
        if "\n" in text:
            flush()
            out.append(f"{indent}{key} = {text}")
        else:
            group.append((key, text))
    flush()
    return "\n".join(out)


def render(record: Record) -> str:
    worker = Worker(record.release, record.zone, record.instance_type, record.data_volume_gb)
    values = platform_values(
        region=record.region,
        prefix=record.name_prefix,
        email=record.owner_email,
        principal_arn=record.controller_principal_arn,
        month_limit=record.month_limit_usd,
        worker=worker,
        artifact=record.api_artifact,
        broker=record.broker_artifact,
        budget_usd=record.budget_usd,
        lifecycle_schedule_enabled=record.lifecycle_schedule_enabled,
    )
    del values["region"]
    values = {"expected_account_id": record.account, "expected_region": record.region, **values}
    arguments = _rows(values, "  ")
    outputs = _rows({name: Reference(f"module.relay.{name}") for name in FINISH_OUTPUTS}, "    ")
    region = record.region
    then = finish_command.command(region=record.region, prefix=record.name_prefix)
    return f"""# Apply this as usual, then run this{sentences.where_to_run()}, adding --profile if you used one:
#   {then}
# An account and region hold one relay. The prevent_destroy guards on the worker's data volume
# and the data buckets last only while this module block exists.
#
# If your stack already has a module or an output called "relay", give these another name.
# `finish` reads whichever output you pass it with --outputs.

# Use these two providers only if your stack has none for {region} and none for us-east-1.
# provider "aws" {{
#   region = {_text(region)}
# }}
#
# provider "aws" {{
#   alias  = "us_east_1"
#   region = "us-east-1"
# }}

module "relay" {{
  source = {_text(source(record.release))}

  # These are your stack's own provider names. The default one must be in {region}, and the
  # module refuses another region. The us_east_1 one must be in us-east-1. A stack locked to an
  # older AWS provider than 6.74 needs `init -upgrade`.
  providers = {{
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }}

{arguments}

{chr(10).join(OPTIONAL)}
}}

output "relay" {{
  description = "What `{relay_command("cloud finish")}` reads."
  value = {{
{outputs}
  }}
}}
"""
