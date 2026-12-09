"""The real CLI starts from its unreadable file in every sandbox image and runs one attempt."""

from collections.abc import Callable
from dataclasses import replace

import pytest
from container_gateway import gateway as gateway
from sandbox_fixtures import net_mode as net_mode
from scripted import agent_answers

from relay_controller.container import DockerSandbox
from relay_controller.dockerio import build_image, docker, image_exists, image_tag
from relay_controller.environments import ENVIRONMENTS
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus
from relay_gateway.fake_provider import FakeUpstream
from relay_worker import SdkWorker

pytestmark = pytest.mark.docker

REPORT = {
    "status": "candidate",
    "summary": "Added the reach notes.",
    "checks_claimed": [],
    "uncertainties": [],
    "proposed_decisions": [],
    "next_context": "",
}
NAMES = ["generic@1", "go@1.27", "node@26", "rust@1.100", "lean@4.36.0"]


def built(name: str) -> str:
    """The image of an environment. The Lean image is built without its compiled libraries, which
    the CLI does not touch and which take hours to fetch."""
    spec = ENVIRONMENTS[name]
    dockerfile = spec.image_dir / "Dockerfile"
    if not name.startswith("lean"):
        return build_image(dockerfile, spec.image_name, spec.build_seconds)
    tag = image_tag(dockerfile, "relay-lean-bare")
    if not image_exists(tag):
        docker(
            *("build", "--quiet", "--build-arg", "LIBS=bare", "--tag", tag),
            *("--file", str(dockerfile), str(dockerfile.parent)),
            timeout=spec.build_seconds,
        )
    return tag


@pytest.mark.parametrize("name", NAMES)
def test_the_cli_runs_an_attempt_from_an_unreadable_file(
    name: str,
    upstream: tuple[FakeUpstream, str],
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    net_mode: str,
) -> None:
    fake, _ = upstream
    fake.requests.clear()
    fake.responder = agent_answers("true", REPORT)
    image = built(name)
    assignment = replace(assignment, attempt_id=f"api-cli-{name.split('@')[0]}-{net_mode}")
    try:
        result = make_worker(DockerSandbox(image)).work(assignment)
    finally:
        fake.responder = None
    assert result.status is ResultStatus.CANDIDATE
    assert len(fake.sent()) == 2
