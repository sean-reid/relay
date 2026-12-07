"""The image id a sandbox reads from its tag is the one a container created from that tag reports."""

import os
import uuid
from pathlib import Path

import pytest
from sandbox_fixtures import sandbox_image

from relay_controller.container import DockerSandbox
from relay_controller.container_start import _image
from relay_controller.dockerio import docker

pytestmark = pytest.mark.docker

os.environ.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))


def test_the_id_of_a_tag_is_what_a_container_made_from_it_reports() -> None:
    tag = sandbox_image()
    name = f"relay-image-id-{uuid.uuid4().hex[:12]}"
    try:
        docker("create", "--name", name, tag, "true")
        reported = docker("inspect", "--format", "{{.Image}}", name).strip()
        assert _image(name) == reported
    finally:
        docker("rm", "--force", "--volumes", name, check=False)
    assert reported.startswith("sha256:")
    assert DockerSandbox(tag).image_id() == reported


def test_a_tag_that_does_not_exist_has_no_id() -> None:
    sandbox_image()
    assert DockerSandbox("relay-no-such-image:0").image_id() is None
