"""publish writes what pull reads: one parameter and one repository per image directory, through
the same Aws and Docker the real commands use."""

import json
import subprocess

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError, image_tag
from relay_controller.environments import ENVIRONMENTS
from relay_worker import images_registry
from relay_worker.images_registry import (
    NOT_PUBLISHED,
    REPOSITORIES_ENV,
    Published,
    parameter_name,
    publish_images,
    pull_images,
)

REGISTRY = "123456789012.dkr.ecr.eu-west-2.amazonaws.com"


def dirs() -> list[str]:
    return sorted({spec.image_dir.name for spec in ENVIRONMENTS.values()})


class Cloud:
    """ECR and SSM as the aws command line answers them, and Docker's local images."""

    def __init__(self) -> None:
        self.parameters: dict[str, str] = {}
        self.pushed: dict[str, str] = {}
        self.local: set[str] = set()
        self.calls: list[tuple[str, ...]] = []
        self.failing: set[str] = set()

    def aws(self, *args: str, check: bool = True) -> str:
        self.calls.append(args)
        if args[:2] == ("ssm", "get-parameter"):
            name = args[args.index("--name") + 1]
            if name not in self.parameters:
                raise images_registry.RegistryError("aws ssm failed: ParameterNotFound")
            return self.parameters[name]
        if args[:2] == ("ssm", "put-parameter"):
            self.parameters[args[args.index("--name") + 1]] = args[args.index("--value") + 1]
            return ""
        if args[:2] == ("ecr", "describe-images"):
            repository = args[args.index("--repository-name") + 1]
            content = args[args.index("--image-ids") + 1].removeprefix("imageTag=")
            return self.pushed.get(f"{repository}:{content}", "")
        if args[:2] == ("ecr", "get-login-password"):
            return "secret"
        raise AssertionError(args)

    def docker(self, *args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[:2] == ("image", "inspect"):
            return "sha256:1\n" if args[-1] in self.local else ""
        if args[0] == "build":
            tag = args[args.index("--tag") + 1]
            if tag.split(":")[0] in self.failing:
                raise SandboxError("docker build failed: step 3 returned 1")
            self.local.add(tag)
        elif args[0] == "tag":
            self.local.add(args[2])
        elif args[0] == "push":
            repository, content = args[-1].split("/", 1)[1].split(":")
            self.pushed[f"{repository}:{content}"] = f"sha256:{content}"
        elif args[0] == "pull":
            self.local.add(args[-1])
        return ""


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Cloud:
    fake = Cloud()
    monkeypatch.setattr(dockerio, "docker", fake.docker)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""),
    )
    monkeypatch.setenv(
        REPOSITORIES_ENV, json.dumps({name: f"{REGISTRY}/relay-{name}" for name in dirs()})
    )
    return fake


def tags() -> dict[str, str]:
    return {
        name: image_tag(spec.image_dir / "Dockerfile", spec.image_name)
        for name, spec in ENVIRONMENTS.items()
    }


def quiet(line: str) -> None:
    pass


def test_publish_pushes_each_image_and_pull_takes_it_back_under_its_tag(cloud: Cloud) -> None:
    assert publish_images(quiet, quiet, cloud.aws) == 0
    assert sorted(cloud.parameters) == sorted(f"/relay/images/{name}" for name in dirs())
    for name, spec in ENVIRONMENTS.items():
        held = Published.decode(cloud.parameters[parameter_name(spec)])
        assert held.tag == tags()[name]
        assert held.image.startswith(f"{REGISTRY}/relay-{spec.image_dir.name}@sha256:")

    cloud.local.clear()
    assert pull_images(quiet, quiet, cloud.aws) == 0
    assert set(tags().values()) <= cloud.local


def test_an_image_ecr_already_holds_is_not_built_again(cloud: Cloud) -> None:
    publish_images(quiet, quiet, cloud.aws)
    cloud.local.clear()
    cloud.failing = {spec.image_name for spec in ENVIRONMENTS.values()}
    assert publish_images(quiet, quiet, cloud.aws) == 0
    assert cloud.local == set()


def test_a_build_for_a_release_that_has_moved_on_writes_nothing(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud.parameters["/relay/host/release"] = "b" * 40
    monkeypatch.setenv(images_registry.RELEASE_ENV, "a" * 40)
    assert publish_images(quiet, quiet, cloud.aws) == 0
    assert list(cloud.parameters) == ["/relay/host/release"]
    monkeypatch.setenv(images_registry.RELEASE_ENV, "b" * 40)
    assert publish_images(quiet, quiet, cloud.aws) == 0
    assert len(cloud.parameters) == len(dirs()) + 1


def test_a_push_that_loses_a_race_for_the_tag_is_taken_as_pushed(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = cloud.docker

    def racing(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "push":
            plain(*args)
            raise SandboxError("docker push failed: tag invalid: already exists")
        return plain(*args, check=check, timeout=timeout)

    monkeypatch.setattr(dockerio, "docker", racing)
    assert publish_images(quiet, quiet, cloud.aws) == 0
    assert len(cloud.parameters) == len(dirs())


def test_one_failed_build_fails_the_run_and_the_others_are_published(cloud: Cloud) -> None:
    cloud.failing = {"relay-lean-sandbox"}
    assert publish_images(quiet, quiet, cloud.aws) == 1
    assert "/relay/images/lean" not in cloud.parameters
    assert len(cloud.parameters) == len(dirs()) - 1


def test_pull_waits_when_a_parameter_is_missing_or_is_for_another_release(cloud: Cloud) -> None:
    assert pull_images(quiet, quiet, cloud.aws) == NOT_PUBLISHED
    publish_images(quiet, quiet, cloud.aws)
    cloud.local.clear()
    stale = Published("relay-python:0000000000000000", "x/y@sha256:1").encode()
    cloud.parameters["/relay/images/python"] = stale
    assert pull_images(quiet, quiet, cloud.aws) == NOT_PUBLISHED
    pulled = {tag for tag in cloud.local if tag in tags().values()}
    assert tags()["shell@project"] not in pulled
    assert len(pulled) == len(dirs()) - 1


def test_pull_takes_nothing_when_every_tag_is_present(cloud: Cloud) -> None:
    cloud.local.update(tags().values())
    assert pull_images(quiet, quiet, cloud.aws) == 0
    assert cloud.calls == []


def test_a_parameter_that_is_not_a_tag_and_an_image_fails_the_pull(cloud: Cloud) -> None:
    for spec in ENVIRONMENTS.values():
        cloud.parameters[parameter_name(spec)] = "sha256:abc"
    errors: list[str] = []
    assert pull_images(quiet, errors.append, cloud.aws) == 1
    assert errors
    assert "does not hold a tag and an image" in errors[0]
