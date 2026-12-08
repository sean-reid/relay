"""Putting a stand-in and a home directory back to a finished install, in well under a second."""

import dataclasses
import shutil
import urllib.error
import urllib.request
from pathlib import Path

from aws_sandbox import Sandbox
from stand_in_world import Moto, Result

CONTROL_FILES = ("hold-", "held-", "drop-", "abandon-", "quota")
STANDARD = "installed"
_beaten: dict[str, set[tuple[str, str]]] = {}


def _call(moto: Moto, action: str, name: str) -> str:
    request = urllib.request.Request(
        f"{moto.endpoint}/relay-stand-in/{action}?name={name}", method="POST"
    )
    try:
        return str(urllib.request.urlopen(request, timeout=120).read().decode())
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{action} {name}: {error.read().decode()}") from None


def snapshot(moto: Moto, home: Path, name: str, keep: Path) -> None:
    """Keeps the server's state under `name` and copies `home` to `keep`."""
    _call(moto, "snapshot", name)
    _beaten[name] = set(moto._beaten)
    shutil.copytree(home, keep, symlinks=True)


def restore(moto: Moto, home: Path, name: str, keep: Path) -> None:
    """Puts the server and `home` back as snapshot left them. The home keeps its path, since what
    OpenTofu wrote there names it."""
    moto.beats = False
    shutil.rmtree(home)
    shutil.copytree(keep, home, symlinks=True)
    for path in moto.control.iterdir():
        if path.name.startswith(CONTROL_FILES):
            path.unlink()
    _call(moto, "restore", name)
    moto._beaten.clear()
    moto._beaten.update(_beaten[name])
    moto.beats = True


@dataclasses.dataclass
class Standard:
    """The one complete install a test session makes, kept so that a test can start from it.

    Restoring puts the stand-in and the home directory back exactly as the install left them, so
    a test never sees what another test did to them."""

    moto: Moto
    sandbox: Sandbox
    first: Result
    screen: str
    keep: Path

    def restore(self) -> None:
        restore(self.moto, self.sandbox.home, STANDARD, self.keep)


def without_key(sandbox: Sandbox) -> Sandbox:
    """The environment of someone who has not named a variable, so the command must ask."""
    env = {k: v for k, v in sandbox.env.items() if not k.startswith("RELAY_TEST_KEY")}
    env.pop("RELAY_TEST_PROVIDER_KEY")
    return dataclasses.replace(sandbox, env=env)
