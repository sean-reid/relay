"""relay-worker images pull and prune against a real daemon and a throwaway local registry."""

import json
import random
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import image_tag
from relay_controller.environments import Environment
from relay_worker import images_hygiene, images_registry
from relay_worker.images_registry import NOT_PUBLISHED, Published, pull_images

pytestmark = pytest.mark.docker

REGISTRY_IMAGE = "registry:2"


def sh(*args: str) -> str:
    return dockerio.docker(*args, check=False).strip()


def quiet(line: str) -> None:
    pass


def wait_for_listening(name: str) -> None:
    deadline = time.monotonic() + 60
    while (
        "listening on"
        not in sh("logs", name)
        + subprocess.run(
            ["docker", "logs", name], capture_output=True, text=True, check=False
        ).stderr
    ):
        assert time.monotonic() < deadline, "the registry did not start"
        time.sleep(0.5)


@pytest.fixture
def registry() -> Iterator[str]:
    """A registry on the daemon's own loopback, which the daemon reaches over plain HTTP whether
    it runs here or in a VM."""
    name = f"relay-registry-test-{uuid.uuid4().hex[:8]}"
    address = f"127.0.0.1:{random.randint(20000, 60000)}"
    dockerio.docker("run", "--detach", "--name", name, "--network", "host", "--env",
                    f"REGISTRY_HTTP_ADDR={address}", REGISTRY_IMAGE, timeout=600)  # fmt: skip
    try:
        wait_for_listening(name)
        yield address
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", name], capture_output=True)


@pytest.fixture
def name() -> Iterator[str]:
    unique = f"relay-pull-test-{uuid.uuid4().hex[:8]}"
    yield unique
    rows = sh("image", "ls", "--all", "--format", "{{.Repository}} {{.ID}}").splitlines()
    for ident in {row.split()[1] for row in rows if unique in row.split()[0]}:
        subprocess.run(["docker", "image", "rm", "--force", ident], capture_output=True)


def image_dir(root: Path, label: str) -> Path:
    path = root / label
    path.mkdir()
    (path / "payload").write_text(label)
    (path / "Dockerfile").write_text(
        f"FROM scratch\nCOPY payload /payload\nLABEL version={label}\n"
    )
    return path


def publish(registry: str, repository: str, directory: Path, name: str) -> tuple[str, str]:
    """Builds the image, pushes it by its content tag and returns the tag and `repo@digest`."""
    tag = dockerio.build_image(directory / "Dockerfile", name)
    remote = f"{registry}/{repository}:{tag.split(':')[1]}"
    dockerio.docker("tag", tag, remote)
    dockerio.docker("push", "--quiet", remote)
    digests = json.loads(sh("image", "inspect", "--format", "{{json .RepoDigests}}", remote))
    (digest,) = [d for d in digests if d.startswith(f"{registry}/{repository}@sha256:")]
    for ref in (tag, remote):
        dockerio.docker("image", "rm", ref)
    return tag, digest


class Parameters:
    def __init__(self, held: dict[str, str]) -> None:
        self.held = held

    def __call__(self, *args: str, check: bool = True) -> str:
        assert args[:2] == ("ssm", "get-parameter")
        return self.held[args[args.index("--name") + 1]]


def test_a_pulled_image_is_removed_when_its_tag_is_pruned(
    registry: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = image_dir(tmp_path, "older")
    newer = image_dir(tmp_path, "newer")
    old_tag, old_ref = publish(registry, name, older, name)
    spec = Environment(older, name, "1g", "1m", "1m")
    monkeypatch.setattr(images_registry, "ENVIRONMENTS", {"test@only": spec})
    monkeypatch.setattr(images_registry, "make_room", lambda out, err: None)
    monkeypatch.setattr(images_registry, "_login", lambda registry, run: None)
    monkeypatch.setattr(images_registry, "_logout", lambda registry: None)
    held = {images_registry.parameter_name(spec): Published(old_tag, old_ref).encode()}

    problems: list[str] = []
    assert pull_images(quiet, problems.append, Parameters(held)) == 0, problems
    old_id = sh("image", "inspect", "--format", "{{.Id}}", old_tag)
    assert old_id
    assert sh("image", "inspect", old_ref) in ("", "[]")

    current = dockerio.build_image(newer / "Dockerfile", name)
    superseding = Environment(newer, name, "1g", "1m", "1m")
    monkeypatch.setattr(images_hygiene, "ENVIRONMENTS", {"test@only": superseding})
    assert image_tag(newer / "Dockerfile", name) == current
    assert images_hygiene.prune_images(quiet, quiet) == 0

    assert sh("image", "inspect", "--format", "{{.Id}}", old_tag) == ""
    assert old_id not in sh("image", "ls", "--all", "--no-trunc", "--format", "{{.ID}}").split()


def test_a_digest_the_registry_does_not_hold_is_not_published_yet(
    registry: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = image_dir(tmp_path, "only")
    tag = image_tag(directory / "Dockerfile", name)
    spec = Environment(directory, name, "1g", "1m", "1m")
    monkeypatch.setattr(images_registry, "ENVIRONMENTS", {"test@only": spec})
    monkeypatch.setattr(images_registry, "make_room", lambda out, err: None)
    monkeypatch.setattr(images_registry, "_login", lambda registry, run: None)
    monkeypatch.setattr(images_registry, "_logout", lambda registry: None)
    missing = f"{registry}/{name}@sha256:{'0' * 64}"
    held = {images_registry.parameter_name(spec): Published(tag, missing).encode()}
    problems: list[str] = []
    assert pull_images(quiet, problems.append, Parameters(held)) == NOT_PUBLISHED, problems
    assert sh("image", "inspect", "--format", "{{.Id}}", tag) == ""
