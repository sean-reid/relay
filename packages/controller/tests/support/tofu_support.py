"""The tofu image through its real sandbox, a toy module to check in it, and a provider mirror."""

import base64
import fcntl
import functools
import hashlib
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pytest
from box_support import copy_of, sandbox_for
from box_support import run as run
from node_support import cache_root

from relay_controller.container import DockerSandbox, build_image
from relay_controller.environments import ENVIRONMENTS

TOFU = "tofu@1"
TOY = Path(__file__).parent / "tofu_toy"
NULL_VERSION = "3.3.2"
MIRROR_FORMAT = "1"
MIRROR_CONFIG = f"""terraform {{
  required_providers {{
    null = {{
      source  = "hashicorp/null"
      version = "{NULL_VERSION}"
    }}
  }}
}}
"""


@pytest.fixture(scope="module")
def tofu_box() -> DockerSandbox:
    return sandbox_for(TOFU)


def toy_tree(tmp_path: Path) -> Path:
    """A copy of the toy project: a module on the built-in provider, its test, and tflint's
    configuration."""
    return copy_of(TOY / "tree", tmp_path)


def fetch_mirror(target: Path) -> None:
    """Fill `target` with the hashicorp/null provider for linux arm64 and amd64, through the
    image's own tofu with the network on, as `tofu providers mirror` writes it."""
    spec = ENVIRONMENTS[TOFU]
    image = build_image(spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds)
    with tempfile.TemporaryDirectory() as work:
        config = Path(work) / "config"
        config.mkdir()
        (config / "main.tf").write_text(MIRROR_CONFIG)
        target.mkdir()
        script = "tofu providers mirror -platform=linux_arm64 -platform=linux_amd64 /out"
        subprocess.run(
            [
                "docker", "run", "--rm", "--user", "1000", "--workdir", "/work",
                "--tmpfs", "/tmp:uid=1000", "--tmpfs", "/home/sandbox:uid=1000",
                "-e", "TF_DATA_DIR=/tmp/data",
                "-v", f"{config}:/work:ro", "-v", f"{target}:/out",
                "--entrypoint", "sh", image, "-c", script,
            ],
            check=True, capture_output=True, text=True, timeout=600,
        )  # fmt: skip


@functools.cache
def null_mirror() -> Path:
    """A filesystem mirror holding hashicorp/null, kept per user under the test cache and shared
    by every session; the sandbox reads it offline."""
    root = cache_root() / "tofu-mirror"
    root.mkdir(parents=True, exist_ok=True)
    final = root / f"null-{NULL_VERSION}-{MIRROR_FORMAT}"
    with (root / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if final.is_dir():
            return final
        partial = root / "partial"
        shutil.rmtree(partial, ignore_errors=True)
        try:
            fetch_mirror(partial)
        except (OSError, subprocess.SubprocessError) as error:
            shutil.rmtree(partial, ignore_errors=True)
            detail = getattr(error, "stderr", "") or str(error)
            pytest.skip(f"the null provider could not be fetched: {detail.strip()[-400:]}")
        partial.rename(final)
    return final


REAL = pytest.mark.skipif(
    os.environ.get("RELAY_REAL_TOFU_REGISTRY") != "1", reason="set RELAY_REAL_TOFU_REGISTRY=1"
)
PACKAGE_FILES = {
    "terraform-provider-null_v3.3.2_x5": b"not a real provider\n",
    "LICENSE.txt": b"x\n",
}
NULL_RESOURCE = 'resource "null_resource" "marker" {\n  triggers = {\n    a = "b"\n  }\n}\n'


def fake_package(files: dict[str, bytes] = PACKAGE_FILES) -> bytes:
    """A provider archive with fixed timestamps, so the same files give the same bytes."""
    path = Path(tempfile.mkdtemp()) / "p.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            archive.writestr(info, data)
    data = path.read_bytes()
    shutil.rmtree(path.parent)
    return data


def h1_of(files: dict[str, bytes]) -> str:
    lines = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    )
    return "h1:" + base64.b64encode(hashlib.sha256(lines.encode()).digest()).decode()


def fake_lock(package: bytes | None = None) -> bytes:
    """A lock that records the h1 and zh hashes of the fake package."""
    data = fake_package() if package is None else package
    zh = hashlib.sha256(data).hexdigest()
    return (
        'provider "registry.opentofu.org/hashicorp/null" {\n'
        f'  version     = "{NULL_VERSION}"\n  constraints = "{NULL_VERSION}"\n  hashes = [\n'
        f'    "{h1_of(PACKAGE_FILES)}",\n    "zh:{zh}",\n  ]\n}}\n'
    ).encode()


def fake_mirror(root: Path, package: bytes | None = None) -> Path:
    """A packed mirror holding the fake package for both platforms."""
    data = fake_package() if package is None else package
    folder = root / "registry.opentofu.org" / "hashicorp" / "null"
    folder.mkdir(parents=True)
    for arch in ("arm64", "amd64"):
        (folder / f"terraform-provider-null_{NULL_VERSION}_linux_{arch}.zip").write_bytes(data)
    return root


def with_null(tree: Path, mirror: Path) -> Path:
    """`tree` with `mirror` as .tofu-mirror and a module that needs null."""
    shutil.copytree(mirror, tree / ".tofu-mirror")
    (tree / "null.tf").write_text(MIRROR_CONFIG + NULL_RESOURCE)
    return tree


def fake_tree(tmp_path: Path) -> Path:
    """The toy project with a committed mirror and lock for the fake null provider."""
    tree = with_null(toy_tree(tmp_path), fake_mirror(tmp_path / "mirror"))
    (tree / ".terraform.lock.hcl").write_bytes(fake_lock())
    return tree


def real_tree(tmp_path: Path) -> Path:
    """The toy project with a committed mirror holding the real null provider, and a test that
    mocks it."""
    tree = with_null(toy_tree(tmp_path), null_mirror())
    (tree / "tests" / "null.tftest.hcl").write_text(
        'mock_provider "null" {}\n\nrun "marker" {\n  command = plan\n\n'
        '  assert {\n    condition     = null_resource.marker.triggers.a == "b"\n'
        '    error_message = "the marker lost its trigger"\n  }\n}\n'
    )
    return tree


def fetch_lock() -> bytes:
    """The lock `tofu providers lock` writes for null on linux arm64 and amd64, with the network on."""
    spec = ENVIRONMENTS[TOFU]
    image = build_image(spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds)
    with tempfile.TemporaryDirectory() as work:
        config = Path(work)
        (config / "main.tf").write_text(MIRROR_CONFIG)
        config.chmod(0o777)
        script = "tofu providers lock -platform=linux_arm64 -platform=linux_amd64"
        subprocess.run(
            [
                "docker", "run", "--rm", "--user", "1000", "--workdir", "/work",
                "--tmpfs", "/tmp:uid=1000", "--tmpfs", "/home/sandbox:uid=1000",
                "-e", "TF_DATA_DIR=/tmp/data", "-v", f"{config}:/work",
                "--entrypoint", "sh", image, "-c", script,
            ],
            check=True, capture_output=True, text=True, timeout=600,
        )  # fmt: skip
        return (config / ".terraform.lock.hcl").read_bytes()


@functools.cache
def null_lock() -> bytes:
    """A real lock for the null provider, kept per user under the test cache."""
    root = cache_root() / "tofu-mirror"
    root.mkdir(parents=True, exist_ok=True)
    final = root / f"null-{NULL_VERSION}-{MIRROR_FORMAT}.lock.hcl"
    with (root / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not final.is_file():
            try:
                data = fetch_lock()
            except (OSError, subprocess.SubprocessError) as error:
                detail = getattr(error, "stderr", "") or str(error)
                pytest.skip(f"the null lock could not be made: {detail.strip()[-400:]}")
            final.write_bytes(data)
        return final.read_bytes()
