"""The one switch for tests that need the real Lean image, and the guard that keeps it honest."""

import hashlib
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest

from relay_controller.dockerio import build_image, docker, image_exists, image_tag
from relay_controller.environments import Sandboxes, environment

SWITCH = "RELAY_LEAN_IMAGE_TESTS"
REQUIRE = "RELAY_REQUIRE_LEAN_IMAGE"
SKIP_REASON = f"needs the Lean image; set {SWITCH}=1 to run"
FIXTURE = "lean_sandboxes"
MARKER = "lean_image"
BASE = "RELAY_LEAN_BASE_IMAGE"
CORE_BASE = "RELAY_LEAN_CORE_BASE_IMAGE"
LEAN = "lean@4.36.0"
LEAN_CORE = "lean@4.37.0"
DERIVED = "relay-lean-derived"


def derive(base: str, tag: str, replacements: Mapping[str, str] | None = None) -> str:
    """Tag `tag` as `base` with the image scripts of this checkout copied over its own, after
    `replacements` are applied to their text. Tests only: it stands in for a rebuild of the
    image when nothing but those scripts changed."""
    spec = environment(LEAN)
    with tempfile.TemporaryDirectory(prefix="relay-derive-") as scratch:
        context = Path(scratch)
        scripts = spec.image_dir / "relay-lean"
        for path in [*scripts.glob("*.py"), *scripts.glob("*.lean")]:
            text = path.read_text(encoding="utf-8")
            for old, new in (replacements or {}).items():
                text = text.replace(old, new)
            (context / path.name).write_text(text, encoding="utf-8")
        (context / "Dockerfile").write_text(
            f"FROM {base}\nUSER root\nCOPY *.py *.lean /opt/relay-lean/\n"
            "RUN chmod 755 /opt/relay-lean/compile_project.py /opt/relay-lean/run_tests.py \\\n"
            " && ln -sf /opt/relay-lean/compile_project.py /usr/local/bin/relay-lean-compile \\\n"
            " && ln -sf /opt/relay-lean/run_tests.py /usr/local/bin/relay-lean-test\n"
            "RUN mkdir -p /opt/relay-lean-lib \\\n"
            " && (cd /opt/relay-lean && lean -DautoImplicit=false -R /opt/relay-lean \\\n"
            "  -o /opt/relay-lean-lib/RelayTest.olean RelayTest.lean) \\\n"
            " && chmod go-w /opt/relay-lean-lib /opt/relay-lean-lib/RelayTest.olean\n"
            "USER sandbox\n"
        )
        docker("build", "--quiet", "--tag", tag, str(context), timeout=600)
    return tag


def builder() -> Callable[[Path, str, float, Mapping[str, str]], str]:
    """The image build for tests, or a skip unless the switch is set. With a base image named,
    the Lean image is the base with this checkout's scripts copied in; every other environment
    builds normally. With RELAY_REQUIRE_LEAN_IMAGE=1 a missing switch or base image fails."""
    required = os.environ.get(REQUIRE) == "1"
    if os.environ.get(SWITCH) != "1":
        if required:
            pytest.fail(f"{REQUIRE}=1 but {SWITCH} is not 1")
        pytest.skip(SKIP_REASON)
    base = os.environ.get(BASE)
    if required and not (base and image_exists(base)):
        pytest.fail(f"{REQUIRE}=1 but {BASE} does not name an image that exists")
    core = os.environ.get(CORE_BASE)
    if not base and not core:
        return build_image
    spec = environment(LEAN)
    derived = image_tag(spec.image_dir / "Dockerfile", DERIVED)
    bases = {
        environment(env).image_name: given
        for env, given in ((LEAN, base), (LEAN_CORE, core))
        if given
    }

    def build(dockerfile: Path, name: str, seconds: float, args: Mapping[str, str]) -> str:
        if name not in bases:
            return build_image(dockerfile, name, seconds, args)
        tag = f"{DERIVED}:{hashlib.sha256((bases[name] + derived).encode()).hexdigest()[:16]}"
        if not image_exists(tag):
            derive(bases[name], tag)
        return tag

    return build


def sandboxes() -> Sandboxes:
    return Sandboxes(build=builder())


@pytest.fixture(scope="module")
def lean_sandboxes() -> Sandboxes:
    return sandboxes()


def unmarked(items: Iterable[Any]) -> list[Any]:
    """The tests that use the real Lean image without carrying the `lean_image` marker."""
    return [i for i in items if FIXTURE in i.fixturenames and i.get_closest_marker(MARKER) is None]
