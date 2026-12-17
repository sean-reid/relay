"""The real CLI starts from its unreadable file in every sandbox image and runs one attempt."""

import re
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
NAMES = [
    "shell@project",
    "generic@1",
    "go@1.27",
    "node@26",
    "rust@1.100",
    "ops@1",
    "tofu@1",
    "lean@4.36.0",
    "lean@4.37.0",
]


def built(name: str) -> str:
    """The image of an environment. The Lean image is built without its compiled libraries, which
    the CLI does not touch and which take hours to fetch."""
    spec = ENVIRONMENTS[name]
    dockerfile = spec.image_dir / "Dockerfile"
    if not name.startswith("lean"):
        return build_image(dockerfile, spec.image_name, spec.build_seconds)
    args = {**spec.build_args, "LIBS": "bare"}
    tag = image_tag(dockerfile, "relay-lean-bare", args)
    if not image_exists(tag):
        docker(
            *("build", "--quiet", *(f"--build-arg={k}={v}" for k, v in args.items())),
            *("--build-arg=RELAY_BASE_REGISTRY", "--tag", tag),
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


@pytest.mark.parametrize("name", NAMES)
def test_the_dockerfile_makes_unreadable_the_file_agent_main_starts(name: str) -> None:
    dockerfile = ENVIRONMENTS[name].image_dir / "Dockerfile"
    (literal,) = re.findall(r"chmod 0711 (\S+)", dockerfile.read_text())
    code = (
        "import claude_agent_sdk, os, pathlib\n"
        "p = pathlib.Path(claude_agent_sdk.__file__).parent / '_bundled' / 'claude'\n"
        "s = os.stat(p)\n"
        "print(p, oct(s.st_mode & 0o777), s.st_uid, os.access(p, os.R_OK))"
    )
    found = docker("run", "--rm", "--entrypoint", "python", built(name), "-c", code).split()
    assert found == [literal, "0o711", "0", "False"]
