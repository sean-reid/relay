"""The switch that keeps the real Lean image out of runs that have no room for it."""

from types import SimpleNamespace
from typing import Any

import lean_image
import pytest
from lean_image import BASE, FIXTURE, MARKER, REQUIRE, SKIP_REASON, SWITCH, sandboxes, unmarked

from relay_controller.dockerio import image_tag
from relay_controller.environments import Sandboxes, environment


def test_without_the_switch_the_image_is_skipped_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SWITCH, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        sandboxes()
    assert skipped.value.msg == SKIP_REASON
    assert SWITCH in SKIP_REASON


@pytest.mark.parametrize("value", ["0", "", "true"])
def test_only_the_value_one_turns_it_on(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(SWITCH, value)
    with pytest.raises(pytest.skip.Exception):
        sandboxes()


def test_with_the_switch_the_sandboxes_are_made_without_building_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SWITCH, "1")
    assert isinstance(sandboxes(), Sandboxes)


def test_when_the_image_is_required_a_missing_switch_fails_instead_of_skipping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv(REQUIRE, "1")
    with pytest.raises(pytest.fail.Exception, match=SWITCH):
        sandboxes()


@pytest.mark.parametrize("base", [None, "relay-lean-sandbox:gone"])
def test_when_the_image_is_required_a_base_image_that_does_not_exist_fails(
    monkeypatch: pytest.MonkeyPatch, base: str | None
) -> None:
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(REQUIRE, "1")
    if base is None:
        monkeypatch.delenv(BASE, raising=False)
    else:
        monkeypatch.setenv(BASE, base)
    monkeypatch.setattr(lean_image, "image_exists", lambda tag: False)
    with pytest.raises(pytest.fail.Exception, match=BASE):
        sandboxes()


def test_when_the_image_is_required_one_that_exists_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(REQUIRE, "1")
    monkeypatch.setenv(BASE, "relay-lean-slim:ci")
    monkeypatch.setattr(lean_image, "image_exists", lambda tag: True)
    monkeypatch.setattr(lean_image, "derive", lambda base, tag, *rest: tag)
    assert isinstance(sandboxes(), Sandboxes)


def test_a_derived_image_never_takes_the_production_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = environment("lean@4.36.0")
    dockerfile = spec.image_dir / "Dockerfile"
    production = image_tag(dockerfile, spec.image_name)
    made: list[str] = []
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setenv(BASE, "relay-lean-sandbox:old")
    monkeypatch.setattr(lean_image, "image_exists", lambda tag: False)

    def derive(base: str, tag: str, *rest: Any) -> str:
        made.append(tag)
        return tag

    monkeypatch.setattr(lean_image, "derive", derive)
    boxes = sandboxes()
    given = boxes._build(dockerfile, spec.image_name, 1, {})
    assert given != production
    assert given.split(":")[0] != spec.image_name
    assert made == [given]


def item(*names: str, marked: bool) -> Any:
    return SimpleNamespace(
        fixturenames=list(names),
        get_closest_marker=lambda name: object() if marked and name == MARKER else None,
    )


def test_a_test_that_uses_the_image_without_the_marker_is_found() -> None:
    plain = item("tmp_path", marked=False)
    marked = item(FIXTURE, marked=True)
    bare = item("tmp_path", FIXTURE, marked=False)
    assert unmarked([plain, marked, bare]) == [bare]


def test_every_collected_test_that_uses_the_image_is_marked(
    request: pytest.FixtureRequest,
) -> None:
    assert unmarked(request.session.items) == []
