"""`relay-worker images build`: build every sandbox image the environments name, if it is missing."""

import contextlib
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from relay_controller.container import available, build_image
from relay_controller.dockerio import image_exists
from relay_controller.environments import ENVIRONMENTS, Sandboxes
from relay_domain.environments import LEAN
from relay_worker.images_space import make_room, space_note

Build = Callable[[Path, str, float, Mapping[str, str]], str]


def _out(line: str) -> None:
    print(line, flush=True)


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _duration(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60} min {whole % 60} s" if whole >= 60 else f"{whole} s"


def _anything_to_build() -> bool:
    for spec in ENVIRONMENTS.values():
        try:
            if not image_exists(spec.tag):
                return True
        except Exception:
            continue
    return False


def _with_ticks(build: Build, label: str, out: Callable[[str], None], interval: float) -> Build:
    """`build`, saying through `out` every `interval` seconds how long it has run."""

    def run(
        dockerfile: Path, name: str, timeout_seconds: float, build_args: Mapping[str, str]
    ) -> str:
        done = threading.Event()
        started = time.monotonic()

        def tick() -> None:
            while not done.wait(interval):
                elapsed = _duration(time.monotonic() - started)
                with contextlib.suppress(OSError):
                    out(f"Still building the {label} image, {elapsed} so far.")

        ticker = threading.Thread(target=tick, daemon=True)
        ticker.start()
        try:
            return build(dockerfile, name, timeout_seconds, build_args)
        finally:
            done.set()
            ticker.join()

    return run


def build_images(
    out: Callable[[str], None] = _out,
    err: Callable[[str], None] = _err,
    build: Build = build_image,
    interactive: bool | None = None,
    interval: float = 30,
) -> int:
    """Build each environment's image through the loop's own path unless its tag exists, and
    print `tag built in <time>` or `tag present` for each. A build is announced first and, when
    `interactive` (default: stdout is a terminal), reported on every `interval` seconds. Returns 1
    when Docker does not answer or a build fails; the other images are still built. Returns 130
    on Ctrl-C."""
    if interactive is None:
        interactive = sys.stdout.isatty()
    try:
        return _build_all(out, err, build, interactive, interval)
    except KeyboardInterrupt:
        err("interrupted")
        return 130


def _build_all(
    out: Callable[[str], None],
    err: Callable[[str], None],
    build: Build,
    interactive: bool,
    interval: float,
) -> int:
    if not available():
        err("Docker is not answering, so no image was built")
        return 1
    if _anything_to_build():
        make_room(out, err)
    status = 0
    for name, spec in sorted(ENVIRONMENTS.items()):
        tag = name
        label = spec.repository.replace("-", " ").capitalize()
        try:
            tag = spec.tag
            present = image_exists(tag)
            started = time.monotonic()
            if not present:
                slow = " It includes all of Mathlib, so it can take 20 minutes or more."
                with contextlib.suppress(OSError):
                    out(f"Building the {label} image.{slow if name == LEAN else ''}")
                step = _with_ticks(build, label, out, interval) if interactive else build
                Sandboxes(build=step).get(name)
        except Exception as error:
            err(f"{tag} failed: {error}{space_note(error)}")
            status = 1
            continue
        out(
            f"{tag} present"
            if present
            else f"{tag} built in {_duration(time.monotonic() - started)}"
        )
    return status
