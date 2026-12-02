"""relay-worker images prune against a real daemon, with images under a name no sandbox uses."""

import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.environments import Environment
from relay_worker import images_hygiene
from relay_worker.main import main

pytestmark = pytest.mark.docker


def refs(name: str) -> set[str]:
    out = dockerio.docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", name)
    return set(out.split())


@pytest.fixture
def name() -> Iterator[str]:
    unique = f"relay-prune-test-{uuid.uuid4().hex[:8]}"
    yield unique
    for ref in refs(unique):
        subprocess.run(["docker", "image", "rm", ref], capture_output=True, check=False)


def test_prune_removes_exactly_the_superseded_tag(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = tmp_path / "older"
    older.mkdir()
    (older / "Dockerfile").write_text("FROM scratch\nLABEL version=older\n")
    (tmp_path / "Dockerfile").write_text("FROM scratch\nLABEL version=current\n")
    superseded = dockerio.build_image(older / "Dockerfile", name)
    current = dockerio.build_image(tmp_path / "Dockerfile", name)
    assert refs(name) == {current, superseded}
    spec = Environment(tmp_path, name, "1g", "1m", "1m")
    monkeypatch.setattr(images_hygiene, "ENVIRONMENTS", {"test@only": spec})
    assert main(["images", "prune"]) == 0
    assert refs(name) == {current}
