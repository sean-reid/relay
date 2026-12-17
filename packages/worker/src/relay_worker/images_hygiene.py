"""`relay-worker images list` and `images prune`: the sandbox images on this machine, and the superseded ones removed."""

import json
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError, available, image_tag
from relay_controller.environments import ENVIRONMENTS


@dataclass(frozen=True)
class Image:
    repository: str
    tag: str
    id: str
    size: str

    @property
    def ref(self) -> str:
        return f"{self.repository}:{self.tag}"


def _out(line: str) -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def current_tags() -> dict[str, set[str] | None]:
    """Each sandbox image name with the tags the installed release computes for it today, or
    None when computing one of them failed."""
    found: dict[str, set[str] | None] = {}
    for spec in ENVIRONMENTS.values():
        name = spec.image_name
        if name in found and found[name] is None:
            continue
        try:
            tag = image_tag(spec.image_dir / "Dockerfile", name, spec.build_args)
        except Exception:
            found[name] = None
            continue
        found[name] = (found.get(name) or set()) | {tag}
    return found


def local_images(names: Iterable[str]) -> list[Image]:
    """Every tagged image (untagged ones are skipped) the daemon holds under one of the sandbox image names."""
    wanted = set(names)
    rows = dockerio.docker("image", "ls", "--no-trunc", "--format", "{{json .}}")
    parsed = [json.loads(row) for row in rows.splitlines() if row.strip()]
    return [
        Image(row["Repository"], row["Tag"], row["ID"], row["Size"])
        for row in parsed
        if row["Repository"] in wanted and row["Tag"] != "<none>"
    ]


def ids_in_use() -> set[str]:
    """The full IDs of the images that any container, running or not, was created from."""
    containers = dockerio.docker("ps", "--all", "--quiet", "--no-trunc").split()
    if not containers:
        return set()
    return set(dockerio.docker("inspect", "--format", "{{.Image}}", *containers).split())


def select(
    images: list[Image], current: Mapping[str, set[str] | None], used: set[str]
) -> tuple[list[Image], list[Image], list[str]]:
    """The images to remove, the superseded ones skipped because a container uses them, and the
    names left alone because their current tag is unknown. An image of a name that is not in
    `current` is never selected."""
    remove: list[Image] = []
    busy: list[Image] = []
    unknown = sorted(name for name, tags in current.items() if tags is None)
    for image in images:
        tags = current.get(image.repository)
        if tags is None or image.ref in tags:
            continue
        (busy if image.id in used else remove).append(image)
    return remove, busy, unknown


def prune_images(out: Callable[[str], None] = _out, err: Callable[[str], None] = _err) -> int:
    """Remove every sandbox image whose tag is not the one the installed release computes, except
    those a container uses. Prints `removed tag size`, `in use tag` and `kept NAME`. Returns 1
    when Docker does not answer, a tag cannot be computed, or a removal fails."""
    if not available():
        err("Docker is not answering, so no image was removed")
        return 1
    current = current_tags()
    try:
        images = local_images(current)
        remove, busy, unknown = select(images, current, ids_in_use())
    except (SandboxError, ValueError, KeyError) as error:
        err(f"no image was removed: {error}")
        return 1
    status = 0
    for name in unknown:
        err(f"{name} kept, its current tag cannot be computed")
        status = 1
    for image in busy:
        out(f"{image.ref} in use, skipped")
    for image in remove:
        try:
            dockerio.docker("image", "rm", image.ref)
        except SandboxError as error:
            err(f"{image.ref} not removed: {error}")
            status = 1
            continue
        out(f"removed {image.ref} {image.size}")
    return status


def _state(tags: set[str] | None, ref: str) -> str:
    if tags is None:
        return "unknown"
    return "current" if ref in tags else "superseded"


def list_images(out: Callable[[str], None] = _out, err: Callable[[str], None] = _err) -> int:
    """Print `NAME TAG current|superseded|unknown SIZE` for every sandbox image, `NAME TAG current missing`
    for a current tag not built, and the build cache's size. Changes nothing."""
    if not available():
        err("Docker is not answering")
        return 1
    current = current_tags()
    try:
        images = local_images(current)
        usage = [
            json.loads(row)
            for row in dockerio.docker("system", "df", "--format", "{{json .}}").splitlines()
        ]
    except (SandboxError, ValueError) as error:
        err(f"cannot list the images: {error}")
        return 1
    for name in sorted(current):
        tags = current[name]
        if tags is None:
            out(f"{name} current tag cannot be computed")
        have = {image.tag for image in images if image.repository == name}
        for tag in sorted(tags or ()):
            if tag.split(":", 1)[1] not in have:
                out(f"{name} {tag.split(':', 1)[1]} current missing")
        for image in (i for i in images if i.repository == name):
            state = _state(tags, image.ref)
            out(f"{name} {image.tag} {state} {image.size}")
    for row in usage:
        if row.get("Type") == "Build Cache":
            out(f"build cache {row['Size']} ({row['Reclaimable']} reclaimable)")
    return 0
