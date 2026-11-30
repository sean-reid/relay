"""The one switch for tests that need the real Lean image, and the guard that keeps it honest."""

import os
from collections.abc import Iterable
from typing import Any

import pytest

from relay_controller.environments import Sandboxes

SWITCH = "RELAY_LEAN_IMAGE_TESTS"
SKIP_REASON = f"needs the Lean image; set {SWITCH}=1 to run"
FIXTURE = "lean_sandboxes"
MARKER = "lean_image"


def sandboxes() -> Sandboxes:
    """Sandboxes whose Lean image is built on first use, or a skip unless the switch is set."""
    if os.environ.get(SWITCH) != "1":
        pytest.skip(SKIP_REASON)
    return Sandboxes()


@pytest.fixture(scope="module")
def lean_sandboxes() -> Sandboxes:
    return sandboxes()


def unmarked(items: Iterable[Any]) -> list[Any]:
    """The tests that use the real Lean image without carrying the `lean_image` marker."""
    return [i for i in items if FIXTURE in i.fixturenames and i.get_closest_marker(MARKER) is None]
