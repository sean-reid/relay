"""Room for an image build on a worker host: the build cache and superseded images go before a changed image is built."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

from relay_controller import dockerio
from relay_controller.dockerio import SandboxError, image_tag
from relay_controller.environments import ENVIRONMENTS
from relay_worker.images_hygiene import current_tags, ids_in_use, local_images, select

TREE_MARKER = ".images-tree"
WORKER_UNIT = "relay-worker.service"
STOPPED_STATES = {"inactive", "failed"}
DEFAULT_ROOT = Path("/var/lib/docker")
GB = 1_000_000_000
# The Lean build holds about 18 GB of build stages and writes about 10 GB of final layers.
NEEDED_GB = int(os.environ.get("RELAY_IMAGE_BUILD_GB", "30"))
PRUNE_SECONDS = 900


def host_tree() -> Path | None:
    """The release tree this code runs from, or None anywhere else. relay-update-code writes
    TREE_MARKER into a tree it unpacks under a `releases` directory; a checkout has neither."""
    root = dockerio.IMAGES.parent
    if root.parent.name == "releases" and (root / TREE_MARKER).is_file():
        return root
    return None


def data_root() -> Path:
    try:
        answer = dockerio.docker("info", "--format", "{{.DockerRootDir}}").strip()
    except SandboxError:
        answer = ""
    return Path(answer) if answer else DEFAULT_ROOT


def free_gb(path: Path) -> float:
    """Free space in GB on the filesystem under `path`, or under the nearest parent that answers."""
    probe = path
    while True:
        try:
            stats = os.statvfs(probe)
            return stats.f_bavail * stats.f_frsize / GB
        except OSError:
            if probe.parent == probe:
                raise
            probe = probe.parent


def worker_may_run() -> bool:
    """True unless systemd says the worker unit is stopped; no answer counts as running."""
    try:
        done = subprocess.run(
            ["systemctl", "is-active", WORKER_UNIT],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return done.stdout.strip() not in STOPPED_STATES


def _tags_in(tree: Path) -> dict[str, set[str] | None]:
    found: dict[str, set[str] | None] = {}
    for spec in ENVIRONMENTS.values():
        name = spec.image_name
        if name in found and found[name] is None:
            continue
        try:
            tag = image_tag(
                tree / "images" / spec.image_dir.name / "Dockerfile", name, spec.build_args
            )
        except Exception:
            found[name] = None
            continue
        found[name] = (found.get(name) or set()) | {tag}
    return found


def kept_tags(tree: Path) -> dict[str, set[str] | None]:
    """The tags to keep per image name: this release's, and those of the release `current`
    points at, which the worker falls back to when a build fails. A name for which either
    cannot be computed maps to None, and all its images stay."""
    kept = current_tags()
    live = tree.parent.parent / "current"
    if not live.exists() or live.resolve() == tree.resolve():
        return kept
    old = _tags_in(live.resolve())
    return {
        name: None if tags is None or old.get(name) is None else tags | (old[name] or set())
        for name, tags in kept.items()
    }


def _remove_superseded(tree: Path, out: Callable[[str], None], err: Callable[[str], None]) -> int:
    try:
        kept = kept_tags(tree)
        remove, _, _ = select(local_images(kept), kept, ids_in_use())
    except (SandboxError, ValueError, KeyError) as error:
        err(f"no image was removed: {error}")
        return 0
    removed = 0
    for image in remove:
        try:
            dockerio.docker("image", "rm", image.ref)
        except SandboxError as error:
            err(f"{image.ref} not removed: {error}")
            continue
        out(f"removed {image.ref} {image.size}")
        removed += 1
    return removed


def make_room(out: Callable[[str], None], err: Callable[[str], None]) -> None:
    """Before an image build on a worker host, free the build cache, then the images neither
    this release nor the current one uses, when Docker's disk has less than NEEDED_GB free and
    the worker is not running. Does nothing elsewhere. A failure is reported and the build goes
    ahead."""
    tree = host_tree()
    if tree is None:
        return
    root = data_root()
    before = free_gb(root)
    if before >= NEEDED_GB:
        return
    if worker_may_run():
        out(f"{before:.1f} GB free, {NEEDED_GB} GB needed, not pruning while the worker may run")
        return
    try:
        dockerio.docker("builder", "prune", "--force", "--all", timeout=PRUNE_SECONDS)
    except SandboxError as error:
        err(f"the build cache was not pruned: {error}")
    removed = 0
    if free_gb(root) < NEEDED_GB:
        removed = _remove_superseded(tree, out, err)
    out(
        f"free space on {root}: {before:.1f} GB before pruning, "
        f"{free_gb(root):.1f} GB after (build cache and {removed} images)"
    )


def space_note(error: Exception) -> str:
    """What to add to a failed build's error when the disk is full or, on a worker host, has less
    free than a build can need. The step that ran out of space does not always say so."""
    root = data_root()
    try:
        free = free_gb(root)
    except OSError:
        return ""
    if "no space left" in str(error).lower() or (host_tree() and free < NEEDED_GB):
        return f" ({free:.1f} GB is free on {root}, and a build can need {NEEDED_GB} GB)"
    return ""
