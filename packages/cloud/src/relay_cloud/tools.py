"""The programs the command runs, and the install line for each one that is missing."""

import json
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from relay_cloud import constraint
from relay_cloud.errors import CloudError

if TYPE_CHECKING:
    from relay_cloud.source import Source

INSTALL = {
    "tofu": "brew install opentofu (other systems: https://opentofu.org/docs/intro/install/)",
    "node": "brew install node (other systems: https://nodejs.org/en/download)",
    "npm": "it comes with node",
    "zip": "brew install zip, or apt install zip",
    "git": "brew install git, or apt install git",
    "uv": "brew install uv (other systems: https://docs.astral.sh/uv/getting-started/installation/)",
}
PURPOSE = {
    "tofu": "OpenTofu, which makes and changes the AWS resources",
    "uv": "what builds the Lambda packages",
}


def require(environ: Mapping[str, str], names: Iterable[str] | None = None) -> None:
    """Every program in INSTALL, or only the named ones."""
    path = environ.get("PATH")
    wanted = INSTALL if names is None else {name: INSTALL[name] for name in names}
    missing = [name for name in wanted if shutil.which(name, path=path) is None]
    if missing:
        lines = "".join(_line(name) for name in missing)
        raise CloudError(f"These programs are missing, and I need all of them:{lines}")


def _line(name: str) -> str:
    purpose = f". It is {PURPOSE[name]}" if name in PURPOSE else ""
    return f"\n  {name}: {INSTALL[name]}{purpose}"


def tofu_version(environ: Mapping[str, str]) -> str:
    try:
        done = subprocess.run(
            ["tofu", "version", "-json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env=dict(environ),
        )
        return str(json.loads(done.stdout)["terraform_version"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        raise CloudError(
            "I couldn't read the OpenTofu version from `tofu version -json`. "
            f"Reinstall it: {INSTALL['tofu']}."
        ) from None


def check_tofu(source: "Source", environ: Mapping[str, str]) -> str:
    """The installed version, which every infra directory must accept."""
    found = tofu_version(environ)
    for name in ("bootstrap", "relay", "platform"):
        wanted = constraint.required(source.infra(name))
        if not constraint.satisfies(found, wanted):
            raise CloudError(
                f"OpenTofu {found} is installed, and infra/{name} accepts {wanted}. "
                f"Install a version in that range: {INSTALL['tofu']}."
            )
    return found
