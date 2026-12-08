"""One unpacked filesystem mirror of the OpenTofu and Terraform providers the cloud tests use.

    python3 scripts/ci_provider_mirror.py DIRECTORY

Reads the providers and versions from the committed lock files, downloads each provider from the
registry with `tofu providers mirror` (and `terraform providers mirror`), checks the packages against
the lock's `zh:` and `h1:` hashes, and unpacks them to DIRECTORY/HOST/NAMESPACE/TYPE/VERSION/PLATFORM
so that an init links them instead of copying a zip's worth of provider into every unit. The
directory is made read-only. The packages from OpenTofu's registry must match the lock files;
Terraform's registry builds its own packages, which `terraform providers mirror` checks itself.
"""

import base64
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCKS = (
    ROOT / "infra" / "platform" / ".terraform.lock.hcl",
    ROOT / "infra" / "bootstrap" / ".terraform.lock.hcl",
)
HOSTS = {"tofu": "registry.opentofu.org", "terraform": "registry.terraform.io"}
PLATFORMS = {
    ("Linux", "x86_64"): "linux_amd64",
    ("Linux", "aarch64"): "linux_arm64",
    ("Darwin", "arm64"): "darwin_arm64",
    ("Darwin", "x86_64"): "darwin_amd64",
}
ATTEMPTS = 4
PAUSE = 3.0
BLOCK = re.compile(r'provider "([^"]+)" \{\s*version\s*=\s*"([^"]+)".*?hashes = \[(.*?)\]', re.S)
ZIP = re.compile(
    r"terraform-provider-(?P<type>[a-z0-9]+)_(?P<version>[^_]+)_(?P<target>\w+_\w+)\.zip"
)


class MirrorError(Exception):
    pass


def current_platform() -> str:
    key = (platform.system(), platform.machine())
    if key not in PLATFORMS:
        raise MirrorError(f"no provider mirror for {key[0]} on {key[1]}")
    return PLATFORMS[key]


def read_locks(locks: Sequence[Path] = LOCKS) -> dict[tuple[str, str], tuple[str, set[str]]]:
    """(namespace/type) -> (version, hashes), from the lock files, which must agree."""
    found: dict[tuple[str, str], tuple[str, set[str]]] = {}
    for lock in locks:
        for source, version, hashes in BLOCK.findall(lock.read_text("utf-8")):
            _, namespace, kind = source.split("/")
            entries = set(re.findall(r'"((?:h1|zh):[^"]+)"', hashes))
            key = (namespace, kind)
            if key in found and found[key][0] != version:
                raise MirrorError(
                    f"{namespace}/{kind} is {found[key][0]} and {version} in the locks"
                )
            found[key] = (version, found.get(key, (version, set()))[1] | entries)
    if not found:
        raise MirrorError("the lock files name no providers")
    return found


def dirhash(directory: Path) -> str:
    """The `h1:` hash OpenTofu and Terraform give a provider package's files."""
    lines = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        name = path.relative_to(directory).as_posix()
        lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n")
    digest = hashlib.sha256("".join(lines).encode()).digest()
    return "h1:" + base64.b64encode(digest).decode()


def unpack(archive: Path, target: Path) -> None:
    with zipfile.ZipFile(archive) as opened:
        for info in opened.infolist():
            opened.extract(info, target)
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                (target / info.filename).chmod(mode | stat.S_IRUSR)


def download(binary: str, directory: Path, target: str, out: Path) -> None:
    """`providers mirror` with a few tries, because the registry sometimes times out."""
    for attempt in range(1, ATTEMPTS + 1):
        done = subprocess.run(
            [binary, "providers", "mirror", f"-platform={target}", str(out)],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode == 0:
            return
        print(f"{binary} providers mirror failed ({attempt} of {ATTEMPTS}): {done.stderr[-300:]}")
        shutil.rmtree(out, ignore_errors=True)
        if attempt < ATTEMPTS:
            time.sleep(PAUSE * attempt)
    raise MirrorError(f"{binary} could not download the providers")


def tools(environ: Mapping[str, str] = os.environ) -> list[str]:
    found = []
    for binary in HOSTS:
        if shutil.which(binary):
            found.append(binary)
        elif binary == "tofu" or environ.get("RELAY_REQUIRE_TERRAFORM") == "1":
            raise MirrorError(f"{binary} is not installed")
    return found


def build(
    mirror: Path,
    locks: dict[tuple[str, str], tuple[str, set[str]]] | None = None,
    get: Callable[[str, Path, str, Path], None] = download,
    binaries: Sequence[str] | None = None,
) -> Path:
    """Fill `mirror` with every provider of the locks for this platform, checked and unpacked."""
    wanted = locks or read_locks()
    target = current_platform()
    mirror.mkdir(parents=True, exist_ok=True)
    constraints = "\n".join(
        f'    {kind} = {{ source = "{namespace}/{kind}", version = "= {version}" }}'
        for (namespace, kind), (version, _) in sorted(wanted.items())
    )
    for binary in binaries if binaries is not None else tools():
        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch)
            (work / "versions.tf").write_text(
                f"terraform {{\n  required_providers {{\n{constraints}\n  }}\n}}\n"
            )
            get(binary, work, target, work / "mirror")
            for archive in sorted((work / "mirror").rglob("*.zip")):
                fit = ZIP.fullmatch(archive.name)
                if fit is None or fit["target"] != target:
                    raise MirrorError(f"unexpected package {archive.name}")
                place(archive, fit["type"], fit["version"], mirror / HOSTS[binary], wanted, target)
    if not any(path.is_dir() for path in mirror.iterdir()):
        raise MirrorError("the mirror is empty")
    seal(mirror)
    return mirror


def place(
    archive: Path,
    kind: str,
    version: str,
    host: Path,
    wanted: dict[tuple[str, str], tuple[str, set[str]]],
    target: str,
) -> None:
    owners = [key for key in wanted if key[1] == kind]
    if len(owners) != 1 or wanted[owners[0]][0] != version:
        raise MirrorError(f"{archive.name} is not a provider in the lock files")
    namespace = owners[0][0]
    hashes = wanted[owners[0]][1]
    destination = host / namespace / kind / version / target
    unpack(archive, destination)
    if host.name != HOSTS["tofu"]:
        return
    zipped = "zh:" + hashlib.sha256(archive.read_bytes()).hexdigest()
    unpacked = dirhash(destination)
    if unpacked not in hashes:
        raise MirrorError(f"{archive.name} unpacks to {unpacked}, which the lock files do not list")
    if zipped not in hashes:
        raise MirrorError(f"{archive.name} is {zipped}, which the lock files do not list")


def seal(mirror: Path) -> None:
    """Make the mirror read-only, so no unit can change what the others link to."""
    for path in sorted(mirror.rglob("*"), reverse=True):
        mode = path.stat().st_mode
        path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
    mirror.chmod(mirror.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def unseal(mirror: Path) -> None:
    for path in [mirror, *mirror.rglob("*")]:
        path.chmod(path.stat().st_mode | stat.S_IWUSR)


def config(mirror: Path) -> str:
    """A CLI configuration that installs every provider from the mirror and from nowhere else."""
    return f'provider_installation {{\n  filesystem_mirror {{\n    path = "{mirror}"\n  }}\n}}\n'


def main(argv: Sequence[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        build(Path(argv[0]))
    except MirrorError as error:
        print(f"provider mirror: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
