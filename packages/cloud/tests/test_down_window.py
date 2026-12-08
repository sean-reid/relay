"""The window between the number typed and the marker taken.

`down` acts only on exactly the marker its confirmed screen showed: none, or that one with its
ETag. Between the number and the marker there are two runs of OpenTofu, so a cancel, a cancel and
a finished `up`, or another `down` can land there. Each case holds `down` at its second read of
the marker, lets the other command through with a second profile, and checks that the first stops
with a sentence and changes nothing; on a `down` that took the marker as it found it, each
case ends with the install deleted or half removed instead."""

import pytest
from an_install import READ_ARGS, Installed, install
from down_world import TWO, down, names, second, seed, versions

from relay_cloud import settings
from stand_in_world import ACCOUNT, Moto, Terminal, run_with_yes

pytestmark = pytest.mark.tofu

OTHER = "210987654321"


@pytest.fixture(scope="module")
def shared(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Installed:
    installed = install(stand_in_server, tmp_path_factory.mktemp("window"))
    seed(installed)
    stand_in_server.beats = False
    return installed


def held_after_the_number(installed: Installed, key: str) -> Terminal:
    """A down that has shown its screen and been given the number, held at its second read of the
    marker, which is the first thing after the number that reads it."""
    terminal = Terminal(installed.sandbox, READ_ARGS, None, command="down")
    terminal.wait_for(f"Type the account number {ACCOUNT} to go ahead")
    installed.moto.hold("s3:GetMarker", key)
    terminal.send(ACCOUNT)
    installed.moto.wait_held("s3:GetMarker")
    return terminal


def untouched(installed: Installed) -> None:
    assert (installed.rule_state(), installed.machine_state()) == ("ENABLED", "running")
    assert (installed.table_protected(), installed.pool_protection()) == (True, "ACTIVE")
    assert all(versions(installed.moto, b) for b in names(installed).values())


def test_a_cancel_works_when_down_refuses_the_state(shared: Installed) -> None:
    """No OpenTofu, no checkout, no declared-resources check: the bucket, the settings and the
    marker are all it reads."""
    assert down(shared, stop="marker").code == 3
    with shared.altered(settings.STATE_KEY, ACCOUNT, OTHER):
        refused = down(shared)
        assert refused.code == 1, refused.output
        assert f"was made in {OTHER}" in refused.output
        cancelled = down(shared, "--cancel")
        assert cancelled.code == 0, cancelled.output
        assert "Cancelled. Nothing was deleted, and the removal is cancelled." in cancelled.output
    assert shared.marker().cancelled_at  # type: ignore[union-attr]
    untouched(shared)


def test_a_cancel_that_lands_in_the_window_stops_the_down_and_the_install_is_not_deleted(
    shared: Installed,
) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    assert down(shared, stop="marker").code == 3
    assert not shared.marker().cancelled_at  # type: ignore[union-attr]
    first = held_after_the_number(shared, key)
    try:
        assert second(shared, other, "--cancel").code == 0
    finally:
        moto.release("s3:GetMarker")
    done = first.finish()
    assert done.code == 1, done.output
    assert "The removal was cancelled while I was working, so I stopped. I changed nothing." in (
        done.output
    )
    assert "Run `uv run relay-cloud down` again to see what it shows now." in done.output
    assert shared.marker().cancelled_at  # type: ignore[union-attr]
    untouched(shared)


def test_a_cancel_and_a_finished_up_in_the_window_do_not_let_the_down_make_a_new_marker(
    shared: Installed,
) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    assert down(shared, stop="marker").code == 3
    first = held_after_the_number(shared, key)
    try:
        assert second(shared, other, "--cancel").code == 0
        done = run_with_yes(shared.sandbox, [*other, *TWO])
        assert done.code == 0, done.output[-2000:]
    finally:
        moto.release("s3:GetMarker")
    stopped = first.finish()
    assert stopped.code == 1, stopped.output
    assert "The removal marker is gone: another run of down finished the removal, or a cancel" in (
        stopped.output
    )
    assert "I changed nothing." in stopped.output
    assert "Some settings may be turned off" not in stopped.output
    assert shared.marker() is None
    untouched(shared)


def test_another_down_in_the_window_wins_and_the_first_stops(shared: Installed) -> None:
    moto = shared.moto
    other, key = shared.second_profile()
    assert shared.marker() is None
    first = held_after_the_number(shared, key)
    try:
        winner = second(shared, other, stop="rule")
        assert winner.code == 3, winner.output
    finally:
        moto.release("s3:GetMarker")
    stopped = first.finish()
    assert stopped.code == 1, stopped.output
    assert (
        "Another run of down wrote the removal marker first, so I stopped, and that run goes on."
        in (stopped.output)
    )
    assert "I changed nothing." in stopped.output
    assert shared.marker() is not None
    assert shared.rule_state() == "DISABLED"
