"""The configuration that destroys an install: the platform's backend and providers and no
resources.

`prevent_destroy` guards a resource only while the resource is in the configuration, so a state
destroyed through this one meets none of the checkout's protections, and nothing in the checkout
is edited. The aliases come from what the state records, since the checkout may be at another
commit than the one that made the install.
"""

import re
from pathlib import Path

from relay_cloud import tofu
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory
from relay_cloud.source import Source
from relay_cloud.standin import StandIn

VERSIONS_FILE = "versions.tf"
PROVIDERS = ("aws", "random")
REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")


def provider_versions(source: Source) -> dict[str, tuple[str, str]]:
    """(source, version) of the aws and random providers, as infra/platform pins them. The state
    records no version and the platform keeps no lock file, so the pin is the source's."""
    path = source.infra("platform") / VERSIONS_FILE
    text = path.read_text()
    found: dict[str, tuple[str, str]] = {}
    for name in PROVIDERS:
        match = re.search(
            rf'^\s*{name}\s*=\s*\{{[^}}]*?source\s*=\s*"([^"]+)"[^}}]*?version\s*=\s*"([^"]+)"',
            text,
            re.MULTILINE,
        )
        if match is None:
            raise CloudError(
                f"I can't read which version of the {name} provider infra/platform pins, so I "
                "can't set up the configuration that removes it. I changed nothing."
            )
        found[name] = (match.group(1), match.group(2))
    return found


def regions(aliases: list[str], default: str) -> dict[str, str]:
    """The region of each provider: the install's own, and for an alias its name read back, as in
    us_east_1."""
    found = {"": default}
    for alias in aliases:
        region = alias.replace("_", "-")
        if not REGION.match(region):
            raise CloudError(
                f"The state records a provider alias {alias}, which is not a region name I can "
                "read, so I can't set up the configuration that removes it. I changed nothing."
            )
        found[alias] = region
    return found


def text(
    source: Source, inventory: Inventory, account: str, region: str, stand_in: StandIn | None
) -> str:
    versions = provider_versions(source)
    required = "".join(
        f'    {name} = {{\n      source  = "{versions[name][0]}"\n'
        f'      version = "{versions[name][1]}"\n    }}\n'
        for name in PROVIDERS
    )
    aliases = inventory.aliases()
    pinned = tofu.provider_override(
        account, stand_in, tuple(aliases), regions=regions(aliases, region)
    )
    return (
        "terraform {\n  required_providers {\n"
        + required
        + '  }\n\n  backend "s3" {\n    use_lockfile = true\n    encrypt      = true\n  }\n}\n\n'
        + pinned
    )


def write(
    directory: Path,
    source: Source,
    inventory: Inventory,
    account: str,
    region: str,
    stand_in: StandIn | None,
) -> None:
    """A fresh directory holding only the stub."""
    for old in directory.glob("*.tf"):
        old.unlink()
    (directory / "main.tf").write_text(text(source, inventory, account, region, stand_in))
