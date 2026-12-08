"""`relay-worker images build`: build every sandbox image the environments name, if it is missing."""

import sys
from collections.abc import Callable

from relay_controller.container import available, build_image
from relay_controller.dockerio import image_exists, image_tag
from relay_controller.environments import ENVIRONMENTS, Sandboxes
from relay_worker.images_space import lacks_space, make_room


def _out(line: str) -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _anything_to_build() -> bool:
    for spec in ENVIRONMENTS.values():
        try:
            if not image_exists(image_tag(spec.image_dir / "Dockerfile", spec.image_name)):
                return True
        except Exception:
            continue
    return False


def build_images(out: Callable[[str], None] = _out, err: Callable[[str], None] = _err) -> int:
    """Build each environment's image through the loop's own path unless its tag exists, and
    print `tag built` or `tag present` for each. Returns 1 when Docker does not answer or a build
    fails; the other images are still built."""
    if not available():
        err("Docker is not answering, so no image was built")
        return 1
    if _anything_to_build():
        make_room(out, err)
    status = 0
    for name, spec in sorted(ENVIRONMENTS.items()):
        tag = name
        try:
            tag = image_tag(spec.image_dir / "Dockerfile", spec.image_name)
            present = image_exists(tag)
            if not present:
                Sandboxes(build=build_image).get(name)
        except Exception as error:
            reason = lacks_space(error)
            err(f"{tag} failed: {reason}" if reason else f"{tag} failed: {error}")
            status = 1
            continue
        out(f"{tag} {'present' if present else 'built'}")
    return status
