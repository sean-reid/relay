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
from relay_controller.dockerio import SandboxError, image_exists
from relay_controller.environments import ENVIRONMENTS, Environment
from relay_worker.images_space import make_room, space_note

PARAMETER_PREFIX = "/relay/images"
BUILD_PARAMETER = f"{PARAMETER_PREFIX}/build-failed"
REPOSITORIES_ENV = "RELAY_IMAGE_REPOSITORIES"
RELEASE_ENV = "RELAY_RELEASE"
RELEASE_PARAMETER = "/relay/host/release"
NOT_PUBLISHED = 3
PLACEHOLDER = "unpublished"
MISSING_FROM_REGISTRY = ("manifest unknown", "name unknown")
REASON_CHARS = 300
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


@dataclass(frozen=True)
class Failure:
    """What a parameter holds after the build of `release` failed to publish the image of `tag`.
    An empty tag means the whole build failed, and BUILD_PARAMETER holds it."""

    tag: str
    reason: str
    release: str

    def encode(self) -> str:
        return json.dumps(
            {"tag": self.tag, "failed": self.reason, "release": self.release}, sort_keys=True
        )


def parse(text: str) -> Published | Failure | None:
    """The placeholder tofu declares the parameter with means nothing is published, so None."""
    if text == PLACEHOLDER:
        return None
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict) and "failed" in loaded:
            return Failure(str(loaded["tag"]), str(loaded["failed"]), str(loaded["release"]))
    except (ValueError, KeyError, TypeError):
        raise RegistryError("an image parameter does not hold a tag and an image") from None
    return Published.decode(text)


def parameter_name(spec: Environment) -> str:
    return f"{PARAMETER_PREFIX}/{spec.repository}"


def aws(*args: str, check: bool = True, seconds: float = AWS_SECONDS) -> str:
    """The aws command line, ended after `seconds`. A failure raises RegistryError with the last
    line it printed; with check off it returns the empty string instead."""
    try:
        done = subprocess.run(
            ["aws", *args, "--cli-connect-timeout", "10", "--cli-read-timeout", "30"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=seconds,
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


def _read(spec: Environment, run: Aws) -> Published | Failure | None:
    name = parameter_name(spec)
    try:
        text = run("ssm", "get-parameter", "--name", name, "--query", "Parameter.Value",
                   "--output", "text")  # fmt: skip
    except RegistryError as error:
        if "ParameterNotFound" in str(error):
            return None
        raise
    return parse(text)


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


def _missing(error: SandboxError) -> bool:
    text = str(error)
    return text.endswith(": not found") or any(phrase in text for phrase in MISSING_FROM_REGISTRY)


def _read_build(run: Aws) -> Failure | None:
    try:
        text = run("ssm", "get-parameter", "--name", BUILD_PARAMETER, "--query",
                   "Parameter.Value", "--output", "text")  # fmt: skip
    except RegistryError as error:
        if "ParameterNotFound" in str(error):
            return None
        raise
    found = parse(text)
    return found if isinstance(found, Failure) else None


def _ends_the_wait(failure: Failure, tag: str, run: Aws) -> bool:
    """Whether `failure` is for this tag, or for the whole build, and for the release the worker
    is waiting on."""
    if failure.tag not in (tag, ""):
        return False
    current = run("ssm", "get-parameter", "--name", RELEASE_PARAMETER, "--query",
                  "Parameter.Value", "--output", "text")  # fmt: skip
    return failure.release == current


def pull_images(
    out: Callable[[str], None] = _out,
    err: Callable[[str], None] = _err,
    run: Aws = aws,
    room: bool = True,
) -> int:
    """Pull each environment's image at the digest its parameter holds and tag it as the release
    computes, unless that tag exists, and drop the digest reference so that removing the tag
    removes the image. A digest the registry does not hold counts as not published. Returns 3
    when an image is not published for this release yet and nothing else failed, 1 when Docker
    does not answer, a tag cannot be computed, a pull fails or the build of this release failed to publish an image, 0
    otherwise."""
    if not available():
        err("Docker is not answering, so no image was pulled")
        return 1
    wanted: list[tuple[str, Environment]] = []
    unknown = 0
    for name, spec in sorted(ENVIRONMENTS.items()):
        try:
            tag = spec.tag
        except Exception as error:
            err(f"{name} failed: its tag cannot be computed: {error}")
            unknown += 1
            continue
        if image_exists(tag):
            out(f"{tag} present")
        else:
            wanted.append((tag, spec))
    if not wanted:
        return 1 if unknown else 0
    if room:
        make_room(out, err)
    status = 1 if unknown else 0
    waiting = 0
    logged_in = ""
    built: list[Failure | None] = []
    try:
        for tag, spec in wanted:
            try:
                published = _read(spec, run)
                if isinstance(published, Failure) and _ends_the_wait(published, tag, run):
                    raise RegistryError(f"the build failed to publish it: {published.reason}")
                if not isinstance(published, Published) or published.tag != tag:
                    if not built:
                        built.append(_read_build(run))
                    whole = built[0]
                    if whole and _ends_the_wait(whole, tag, run):
                        raise RegistryError(f"the image build failed: {whole.reason}")
                    err(f"{tag} is not published yet")
                    waiting += 1
                    continue
                if not logged_in:
                    _login(published.image.split("/", 1)[0], run)
                    logged_in = published.image.split("/", 1)[0]
                try:
                    dockerio.docker("pull", "--quiet", published.image, timeout=PULL_SECONDS)
                except SandboxError as error:
                    if not _missing(error):
                        raise
                    err(f"{tag} is not published yet, the registry does not hold {published.image}")
                    waiting += 1
                    continue
                dockerio.docker("tag", published.image, tag)
                dockerio.docker("image", "rm", published.image)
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


def _put(spec: Environment, value: str, run: Aws) -> None:
    run(
        "ssm", "put-parameter", "--name", parameter_name(spec), "--type", "String",
        "--overwrite", "--value", value,
    )  # fmt: skip


def _record_failure(spec: Environment, tag: str, error: Exception, run: Aws) -> None:
    """Lets the update waiting for this release stop at once. A release that has moved on, or no
    release to name, writes nothing, and a failure to write is reported and does not stop the
    run."""
    release = os.environ.get(RELEASE_ENV)
    if not release:
        return
    reason = " ".join(str(error).split())[:REASON_CHARS]
    try:
        if not _superseded(run):
            _put(spec, Failure(tag, reason, release).encode(), run)
    except RegistryError as written:
        _err(f"{tag} failure not recorded: {written}")


def _clear_failures(run: Aws) -> None:
    """A build starts over: a failure an earlier build left would end the wait of the update this
    one serves."""
    try:
        if _superseded(run):
            return
        for _, spec in sorted(ENVIRONMENTS.items()):
            if isinstance(_read(spec, run), Failure):
                _put(spec, PLACEHOLDER, run)
        if _read_build(run):
            run("ssm", "put-parameter", "--name", BUILD_PARAMETER, "--type", "String",
                "--overwrite", "--value", PLACEHOLDER)  # fmt: skip
    except RegistryError as error:
        _err(f"earlier failures not cleared: {error}")


def _depth(spec: Environment) -> int:
    """How many images the one of `spec` starts from, so a base is published before what is built
    on it."""
    return 0 if not spec.base else 1 + _depth(ENVIRONMENTS[spec.base])


def _tag_or(name: str, spec: Environment) -> str:
    try:
        return spec.tag
    except Exception:
        return name


def _build_with_base(
    spec: Environment, build: Callable[[Path, str, float, Mapping[str, str]], str]
) -> None:
    """Build the image of `spec`, after the image it starts from when it has one."""
    if spec.base:
        _build_with_base(ENVIRONMENTS[spec.base], build)
    build(spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds, spec.build_args)


def publish_images(
    out: Callable[[str], None] = _out,
    err: Callable[[str], None] = _err,
    run: Aws = aws,
    build: Callable[[Path, str, float, Mapping[str, str]], str] = build_image,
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
    failed: set[str] = set()
    _clear_failures(run)
    try:
        for name, spec in sorted(ENVIRONMENTS.items(), key=lambda item: _depth(item[1])):
            if spec.base in failed:
                tag = _tag_or(name, spec)
                err(f"{tag} not built: {spec.base} did not publish")
                _record_failure(
                    spec, tag, RegistryError(f"the image it starts from, {spec.base}, failed"), run
                )
                failed.add(name)
                status = 1
                continue
            try:
                tag = spec.tag
            except Exception as error:
                err(f"{name} failed: its tag cannot be computed: {error}")
                failed.add(name)
                status = 1
                continue
            try:
                uri = uris[spec.repository]
                content = tag.split(":", 1)[1]
                digest = _digest(uri, content, run)
                if not digest:
                    _build_with_base(spec, build)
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
                _put(spec, Published(tag, f"{uri}@{digest}").encode(), run)
            except KeyError:
                err(f"{tag} failed: no repository for {spec.repository}")
                _record_failure(spec, tag, RegistryError("no repository for the image"), run)
                failed.add(name)
                status = 1
                continue
            except (RegistryError, SandboxError) as error:
                err(f"{tag} failed: {error}")
                _record_failure(spec, tag, error, run)
                failed.add(name)
                status = 1
                continue
            out(f"{tag} published as {digest}")
    finally:
        if registry:
            _logout(registry)
    return status
