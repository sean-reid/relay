"""`relay-worker images publish` and `images pull`: sandbox images through the install's ECR
repositories, one per image directory, with the pushed digest of each in SSM."""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from relay_controller import dockerio
from relay_controller.container import available, build_image
from relay_controller.dockerio import SandboxError, image_exists, image_tag
from relay_controller.environments import ENVIRONMENTS, Environment
from relay_worker.images_space import make_room, space_note

PARAMETER_PREFIX = "/relay/images"
REPOSITORIES_ENV = "RELAY_IMAGE_REPOSITORIES"
RELEASE_ENV = "RELAY_RELEASE"
RELEASE_PARAMETER = "/relay/host/release"
NOT_PUBLISHED = 3
AWS_SECONDS = 60
PULL_SECONDS = 1800

Aws = Callable[..., str]


class RegistryError(Exception):
    pass


@dataclass(frozen=True)
class Published:
    """What the parameter of one image directory says: the content tag the release computes and
    the pullable `repository@digest` pushed for it."""

    tag: str
    image: str

    def encode(self) -> str:
        return json.dumps({"tag": self.tag, "image": self.image}, sort_keys=True)

    @classmethod
    def decode(cls, text: str) -> "Published":
        try:
            loaded = json.loads(text)
            return cls(str(loaded["tag"]), str(loaded["image"]))
        except (ValueError, KeyError, TypeError):
            raise RegistryError("an image parameter does not hold a tag and an image") from None


def parameter_name(spec: Environment) -> str:
    return f"{PARAMETER_PREFIX}/{spec.image_dir.name}"


def aws(*args: str, check: bool = True) -> str:
    """The aws command line. A failure raises RegistryError with the last line it printed; with
    check off it returns the empty string instead."""
    try:
        done = subprocess.run(
            ["aws", *args, "--cli-connect-timeout", "10", "--cli-read-timeout", "30"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AWS_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RegistryError(f"aws {args[0]} {args[1]} failed: {error}") from error
    if done.returncode != 0:
        if not check:
            return ""
        lines = done.stderr.strip().splitlines()
        raise RegistryError(
            f"aws {args[0]} {args[1]} failed: {lines[-1] if lines else done.returncode}"
        )
    return done.stdout.strip()


def _read(spec: Environment, run: Aws) -> Published | None:
    name = parameter_name(spec)
    try:
        text = run("ssm", "get-parameter", "--name", name, "--query", "Parameter.Value",
                   "--output", "text")  # fmt: skip
    except RegistryError as error:
        if "ParameterNotFound" in str(error):
            return None
        raise
    return Published.decode(text)


def _login(registry: str, run: Aws) -> None:
    password = run("ecr", "get-login-password")
    try:
        done = subprocess.run(
            ["docker", "login", "--username", "AWS", "--password-stdin", registry],
            input=password,
            capture_output=True,
            text=True,
            timeout=AWS_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RegistryError(f"docker login failed: {error}") from error
    if done.returncode != 0:
        raise RegistryError(f"docker login failed: {done.stderr.strip().splitlines()[-1:]}")


def _logout(registry: str) -> None:
    subprocess.run(
        ["docker", "logout", registry],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=AWS_SECONDS,
    )


def _out(line: str) -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def pull_images(
    out: Callable[[str], None] = _out,
    err: Callable[[str], None] = _err,
    run: Aws = aws,
) -> int:
    """Pull each environment's image at the digest its parameter holds and tag it as the release
    computes, unless that tag exists. Returns 3 when an image is not published for this release
    yet and nothing else failed, 1 when Docker does not answer or a pull fails, 0 otherwise."""
    if not available():
        err("Docker is not answering, so no image was pulled")
        return 1
    wanted = []
    for name, spec in sorted(ENVIRONMENTS.items()):
        tag = image_tag(spec.image_dir / "Dockerfile", spec.image_name)
        if image_exists(tag):
            out(f"{tag} present")
        else:
            wanted.append((name, spec, tag))
    if not wanted:
        return 0
    make_room(out, err)
    status = 0
    waiting = 0
    logged_in = ""
    try:
        for _, spec, tag in wanted:
            try:
                published = _read(spec, run)
                if published is None or published.tag != tag:
                    err(f"{tag} is not published yet")
                    waiting += 1
                    continue
                if not logged_in:
                    _login(published.image.split("/", 1)[0], run)
                    logged_in = published.image.split("/", 1)[0]
                dockerio.docker("pull", "--quiet", published.image, timeout=PULL_SECONDS)
                dockerio.docker("tag", published.image, tag)
            except (RegistryError, SandboxError) as error:
                err(f"{tag} failed: {error}{space_note(error)}")
                status = 1
                continue
            out(f"{tag} pulled")
    finally:
        if logged_in:
            _logout(logged_in)
    if status:
        return 1
    return NOT_PUBLISHED if waiting else 0


def repositories(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """The repository URI of each image directory, from the JSON the build project is given."""
    try:
        loaded = json.loads(environ[REPOSITORIES_ENV])
        return {str(key): str(value) for key, value in loaded.items()}
    except (KeyError, ValueError, AttributeError):
        raise RegistryError(f"{REPOSITORIES_ENV} is not a JSON object of repository URIs") from None


def _digest(repository: str, content: str, run: Aws) -> str:
    return run(
        "ecr", "describe-images", "--repository-name", repository.split("/", 1)[1],
        "--image-ids", f"imageTag={content}", "--query", "imageDetails[0].imageDigest",
        "--output", "text", check=False,
    )  # fmt: skip


def _superseded(run: Aws) -> bool:
    """Whether the release this build started from is no longer the parameter's value, so that
    the build the newer value started owns the digests."""
    started = os.environ.get(RELEASE_ENV)
    if not started:
        return False
    now = run("ssm", "get-parameter", "--name", RELEASE_PARAMETER, "--query", "Parameter.Value",
              "--output", "text")  # fmt: skip
    return now != started


def publish_images(
    out: Callable[[str], None] = _out,
    err: Callable[[str], None] = _err,
    run: Aws = aws,
    build: Callable[[Path, str, float], str] = build_image,
) -> int:
    """For each environment: reuse the digest ECR already holds for its content tag, or build the
    image through the loop's own path and push it, then write the digest to the image's
    parameter, unless /relay/host/release has changed from the value in RELAY_RELEASE. Returns
    1 when Docker does not answer or an image fails; the others still go."""
    if not available():
        err("Docker is not answering, so no image was published")
        return 1
    try:
        uris = repositories()
    except RegistryError as error:
        err(str(error))
        return 1
    status = 0
    registry = ""
    try:
        for _, spec in sorted(ENVIRONMENTS.items()):
            tag = image_tag(spec.image_dir / "Dockerfile", spec.image_name)
            try:
                uri = uris[spec.image_dir.name]
                content = tag.split(":", 1)[1]
                digest = _digest(uri, content, run)
                if not digest:
                    build(spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds)
                    registry = uri.split("/", 1)[0]
                    _login(registry, run)
                    dockerio.docker("tag", tag, f"{uri}:{content}")
                    try:
                        dockerio.docker("push", "--quiet", f"{uri}:{content}", timeout=PULL_SECONDS)
                    except SandboxError:
                        if not _digest(uri, content, run):
                            raise
                    digest = _digest(uri, content, run)
                if not digest or digest == "None":
                    raise RegistryError("ECR holds no digest for the pushed image")
                if _superseded(run):
                    out("the release moved on, so the build it started publishes the digests")
                    return status
                run(
                    "ssm", "put-parameter", "--name", parameter_name(spec), "--type", "String",
                    "--overwrite", "--value", Published(tag, f"{uri}@{digest}").encode(),
                )  # fmt: skip
            except KeyError:
                err(f"{tag} failed: no repository for {spec.image_dir.name}")
                status = 1
                continue
            except (RegistryError, SandboxError) as error:
                err(f"{tag} failed: {error}")
                status = 1
                continue
            out(f"{tag} published as {digest}")
    finally:
        if registry:
            _logout(registry)
    return status
