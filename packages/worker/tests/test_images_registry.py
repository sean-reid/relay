"""publish writes what pull reads: one parameter and one repository per image directory, through
the same Aws and Docker the real commands use."""

import dataclasses
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError
from relay_controller.environments import ENVIRONMENTS
from relay_worker import images_registry
from relay_worker.images_registry import (
    BUILD_PARAMETER,
    NOT_PUBLISHED,
    PLACEHOLDER,
    RELEASE_ENV,
    RELEASE_PARAMETER,
    REPOSITORIES_ENV,
    Failure,
    Published,
    parameter_name,
    publish_images,
    pull_images,
)

REGISTRY = "123456789012.dkr.ecr.eu-west-2.amazonaws.com"


def dirs() -> list[str]:
    return sorted({spec.repository for spec in ENVIRONMENTS.values()})


class FakeAws:
    """ECR and SSM as the aws command line answers them, and Docker's local images."""

    def __init__(self) -> None:
        self.parameters: dict[str, str] = {}
        self.pushed: dict[str, str] = {}
        self.local: set[str] = set()
        self.calls: list[tuple[str, ...]] = []
        self.builds: list[tuple[str, ...]] = []
        self.failing: set[str] = set()
        self.unpublished: set[str] = set()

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
            self.builds.append(args)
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
            if args[-1] in self.unpublished:
                raise SandboxError("docker pull failed: manifest unknown")
            self.local.add(args[-1])
        elif args[:2] == ("image", "rm"):
            self.local.discard(args[-1])
        return ""


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeAws:
    fake = FakeAws()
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
    return {name: spec.tag for name, spec in ENVIRONMENTS.items()}


def quiet(line: str) -> None:
    pass


def test_publish_pushes_each_image_and_pull_takes_it_back_under_its_tag(fake: FakeAws) -> None:
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert sorted(fake.parameters) == sorted(f"/relay/images/{name}" for name in dirs())
    for name, spec in ENVIRONMENTS.items():
        held = Published.decode(fake.parameters[parameter_name(spec)])
        assert held.tag == tags()[name]
        assert held.image.startswith(f"{REGISTRY}/relay-{spec.repository}@sha256:")

    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0
    assert set(tags().values()) <= fake.local


def test_the_two_lean_images_have_their_own_repositories_parameters_and_tags(
    fake: FakeAws,
) -> None:
    old, new = ENVIRONMENTS["lean@4.36.0"], ENVIRONMENTS["lean@4.37.0"]
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert parameter_name(old) != parameter_name(new)
    held_old = Published.decode(fake.parameters[parameter_name(old)])
    held_new = Published.decode(fake.parameters[parameter_name(new)])
    assert held_old.tag == old.tag
    assert held_new.tag == new.tag
    assert held_old.image.startswith(f"{REGISTRY}/relay-lean@")
    assert held_new.image.startswith(f"{REGISTRY}/relay-lean-core@")
    (core,) = [call for call in fake.builds if new.image_name in call[call.index("--tag") + 1]]
    assert {"--build-arg=LIBS=bare", "--build-arg=LEAN_VERSION=4.37.0"} <= set(core)
    (full,) = [call for call in fake.builds if old.image_name in call[call.index("--tag") + 1]]
    args = [word for word in full if word.startswith("--build-arg")]
    assert set(args) <= {"--build-arg=RELAY_BASE_REGISTRY"}
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0
    assert {old.tag, new.tag} <= fake.local


def test_an_image_ecr_already_holds_is_not_built_again(fake: FakeAws) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    fake.failing = {spec.image_name for spec in ENVIRONMENTS.values()}
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert fake.local == set()


def test_a_build_for_a_release_that_has_moved_on_writes_nothing(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.parameters["/relay/host/release"] = "b" * 40
    monkeypatch.setenv(images_registry.RELEASE_ENV, "a" * 40)
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert list(fake.parameters) == ["/relay/host/release"]
    monkeypatch.setenv(images_registry.RELEASE_ENV, "b" * 40)
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert len(fake.parameters) == len(dirs()) + 1


def test_a_push_that_loses_a_race_for_the_tag_is_taken_as_pushed(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = fake.docker

    def racing(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "push":
            plain(*args)
            raise SandboxError("docker push failed: tag invalid: already exists")
        return plain(*args, check=check, timeout=timeout)

    monkeypatch.setattr(dockerio, "docker", racing)
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert len(fake.parameters) == len(dirs())


def test_one_failed_build_fails_the_run_and_the_others_are_published(fake: FakeAws) -> None:
    fake.failing = {"relay-lean-sandbox"}
    assert publish_images(quiet, quiet, fake.aws) == 1
    assert "/relay/images/lean" not in fake.parameters
    assert len(fake.parameters) == len(dirs()) - 1


def break_build_args(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """Points the lean-core environment at a build-args file with a bad line; returns its name."""
    args = tmp_path / "lean-core"
    args.mkdir()
    (args / "build-args").write_text("not a pair\n")
    (tmp_path / "lean").mkdir()
    (tmp_path / "lean" / "Dockerfile").write_text("FROM scratch\n")
    table = dict(ENVIRONMENTS)
    table["lean@4.37.0"] = dataclasses.replace(
        table["lean@4.37.0"], image_dir=tmp_path / "lean", args_dir=args
    )
    monkeypatch.setattr(images_registry, "ENVIRONMENTS", table)
    return "lean@4.37.0"


def test_a_tag_that_cannot_be_computed_fails_its_publish_and_the_others_go(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    name = break_build_args(monkeypatch, tmp_path)
    errors: list[str] = []
    assert publish_images(quiet, errors.append, fake.aws) == 1
    assert len(fake.parameters) == len(dirs()) - 1
    assert any(line.startswith(f"{name} failed") and "not a pair" in line for line in errors)
    assert not [value for value in fake.parameters.values() if "failed" in value]


def test_a_tag_that_cannot_be_computed_fails_its_pull_and_the_others_come(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    name = break_build_args(monkeypatch, tmp_path)
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == 1
    assert any(line.startswith(f"{name} failed") and "not a pair" in line for line in errors)
    assert len({tag for tag in fake.local if tag in tags().values()}) == len(dirs()) - 1


def test_a_tag_that_cannot_be_computed_fails_a_pull_that_has_nothing_else_to_fetch(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0
    name = break_build_args(monkeypatch, tmp_path)
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == 1
    assert any(line.startswith(f"{name} failed") for line in errors)


def test_no_image_parameter_is_the_whole_build_record() -> None:
    assert BUILD_PARAMETER not in {parameter_name(spec) for spec in ENVIRONMENTS.values()}


def test_pull_waits_when_a_parameter_is_missing_or_is_for_another_release(fake: FakeAws) -> None:
    assert pull_images(quiet, quiet, fake.aws) == NOT_PUBLISHED
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    stale = Published("relay-python:0000000000000000", "x/y@sha256:1").encode()
    fake.parameters["/relay/images/python"] = stale
    assert pull_images(quiet, quiet, fake.aws) == NOT_PUBLISHED
    pulled = {tag for tag in fake.local if tag in tags().values()}
    assert tags()["shell@project"] not in pulled
    assert len(pulled) == len(dirs()) - 1


def test_pull_takes_nothing_when_every_tag_is_present(fake: FakeAws) -> None:
    fake.local.update(tags().values())
    assert pull_images(quiet, quiet, fake.aws) == 0
    assert fake.calls == []


def test_a_parameter_that_is_not_a_tag_and_an_image_fails_the_pull(fake: FakeAws) -> None:
    for spec in ENVIRONMENTS.values():
        fake.parameters[parameter_name(spec)] = "sha256:abc"
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == 1
    assert errors
    assert "does not hold a tag and an image" in errors[0]


def test_pull_drops_the_digest_reference_and_keeps_the_tag(fake: FakeAws) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0
    assert fake.local == set(tags().values())


def test_the_placeholder_tofu_declares_means_not_published(fake: FakeAws) -> None:
    for spec in ENVIRONMENTS.values():
        fake.parameters[parameter_name(spec)] = PLACEHOLDER
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == NOT_PUBLISHED
    assert all("not published yet" in line for line in errors)


def test_a_digest_the_registry_does_not_hold_means_not_published(fake: FakeAws) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    held = Published.decode(fake.parameters["/relay/images/lean"])
    fake.unpublished = {held.image}
    assert pull_images(quiet, quiet, fake.aws) == NOT_PUBLISHED
    assert held.image not in fake.local
    assert tags()["shell@project"] in fake.local


def test_a_pull_that_fails_otherwise_still_fails(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    plain = fake.docker

    def broken(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "pull":
            raise SandboxError("docker pull failed: connection reset")
        return plain(*args, check=check, timeout=timeout)

    monkeypatch.setattr(dockerio, "docker", broken)
    assert pull_images(quiet, quiet, fake.aws) == 1


def test_a_failed_publish_ends_the_wait_of_its_release(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = "a" * 40
    fake.parameters[RELEASE_PARAMETER] = release
    monkeypatch.setenv(RELEASE_ENV, release)
    fake.failing = {"relay-lean-sandbox"}
    assert publish_images(quiet, quiet, fake.aws) == 1
    failure = images_registry.parse(fake.parameters["/relay/images/lean"])
    assert isinstance(failure, Failure)
    assert failure.release == release
    assert "step 3 returned 1" in failure.reason
    fake.local.clear()
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == 1
    assert any("the build failed to publish it: " in line for line in errors)


def test_a_failure_of_an_earlier_release_does_not_end_the_wait(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.parameters[RELEASE_PARAMETER] = "a" * 40
    monkeypatch.setenv(RELEASE_ENV, "a" * 40)
    fake.failing = {"relay-lean-sandbox"}
    publish_images(quiet, quiet, fake.aws)
    fake.parameters[RELEASE_PARAMETER] = "b" * 40
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == NOT_PUBLISHED


def test_a_rebuild_of_the_same_release_recovers_from_its_failure(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = "a" * 40
    fake.parameters[RELEASE_PARAMETER] = release
    monkeypatch.setenv(RELEASE_ENV, release)
    fake.failing = {"relay-lean-sandbox"}
    publish_images(quiet, quiet, fake.aws)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 1

    fake.failing = set()
    fake.pushed.clear()
    seen: list[str] = []
    plain = fake.aws

    def watching(*args: str, check: bool = True) -> str:
        if args[:2] == ("ssm", "put-parameter") and args[args.index("--name") + 1].endswith("lean"):
            seen.append(args[args.index("--value") + 1])
        return plain(*args, check=check)

    assert publish_images(quiet, quiet, watching) == 0
    assert seen[0] == PLACEHOLDER
    assert isinstance(images_registry.parse(seen[-1]), Published)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0


def test_a_failure_for_a_release_moved_on_or_unnamed_is_not_recorded(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.failing = {"relay-lean-sandbox"}
    publish_images(quiet, quiet, fake.aws)
    assert "/relay/images/lean" not in fake.parameters
    fake.parameters[RELEASE_PARAMETER] = "b" * 40
    monkeypatch.setenv(RELEASE_ENV, "a" * 40)
    publish_images(quiet, quiet, fake.aws)
    assert "/relay/images/lean" not in fake.parameters


def whole_failure(release: str) -> str:
    return Failure("", "the build failed before publish", release).encode()


def test_a_whole_build_failure_ends_the_wait_for_its_release(fake: FakeAws) -> None:
    fake.parameters[RELEASE_PARAMETER] = "a" * 40
    fake.parameters[BUILD_PARAMETER] = whole_failure("a" * 40)
    errors: list[str] = []
    assert pull_images(quiet, errors.append, fake.aws) == 1
    assert any("the image build failed: the build failed before publish" in e for e in errors)


def test_a_whole_build_failure_of_an_earlier_release_does_not_end_the_wait(fake: FakeAws) -> None:
    fake.parameters[RELEASE_PARAMETER] = "b" * 40
    fake.parameters[BUILD_PARAMETER] = whole_failure("a" * 40)
    assert pull_images(quiet, quiet, fake.aws) == NOT_PUBLISHED


def test_an_image_published_before_the_build_failed_is_still_pulled(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = "a" * 40
    fake.parameters[RELEASE_PARAMETER] = release
    monkeypatch.setenv(RELEASE_ENV, release)
    assert publish_images(quiet, quiet, fake.aws) == 0
    fake.parameters[BUILD_PARAMETER] = whole_failure(release)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0


def test_a_build_that_reaches_publish_clears_a_whole_build_failure(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = "a" * 40
    fake.parameters[RELEASE_PARAMETER] = release
    monkeypatch.setenv(RELEASE_ENV, release)
    fake.parameters[BUILD_PARAMETER] = whole_failure(release)
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 1
    assert publish_images(quiet, quiet, fake.aws) == 0
    assert fake.parameters[BUILD_PARAMETER] == PLACEHOLDER
    fake.local.clear()
    assert pull_images(quiet, quiet, fake.aws) == 0


def test_pull_makes_room_unless_told_not_to(fake: FakeAws, monkeypatch: pytest.MonkeyPatch) -> None:
    rooms: list[int] = []
    monkeypatch.setattr(images_registry, "make_room", lambda out, err: rooms.append(1))
    pull_images(quiet, quiet, fake.aws)
    pull_images(quiet, quiet, fake.aws, room=False)
    assert rooms == [1]


def test_an_image_is_built_after_the_image_it_starts_from_with_that_images_tag() -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def record(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        calls.append((name, dict(args)))
        return f"{name}:built"

    images_registry._build_with_base(ENVIRONMENTS["node@26-browser"], record)
    assert [name for name, _ in calls] == ["relay-node", "relay-node-browser"]
    assert calls[0][1] == {}
    assert calls[1][1] == {"BASE_IMAGE": ENVIRONMENTS["node@26"].tag}


def test_an_image_whose_base_failed_to_build_is_skipped_and_its_failure_recorded(
    fake: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = "a" * 40
    fake.parameters[RELEASE_PARAMETER] = release
    monkeypatch.setenv(RELEASE_ENV, release)
    fake.failing = {"relay-node"}
    errors: list[str] = []
    assert publish_images(quiet, errors.append, fake.aws) == 1
    assert not [call for call in fake.builds if "relay-node-browser" in " ".join(call)]
    assert isinstance(images_registry.parse(fake.parameters["/relay/images/node"]), Failure)
    browser = images_registry.parse(fake.parameters["/relay/images/node-browser"])
    assert isinstance(browser, Failure)
    assert "node@26, failed" in browser.reason
    assert any("node@26 did not publish" in line for line in errors)
    assert len(fake.parameters) == len(dirs()) + 1
