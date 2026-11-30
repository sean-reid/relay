"""A damaged, foreign or dated heartbeat never crashes or silences the watcher."""

import json
from datetime import timedelta

import pytest
from watch_support import NOW, Station, beat_fields, station, write_beat

from relay_controller.heartbeat import Heartbeat, short_host
from relay_controller.watching import Verdict, alive

DAY = 24 * 3600


@pytest.fixture
def post(tmp_path_factory: pytest.TempPathFactory) -> Station:
    return station(tmp_path_factory.mktemp("damage"))


def put(post: Station, text: str) -> None:
    path = post.root / "loop" / "heartbeat.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)


@pytest.mark.parametrize("pid", [2**31, 2**40, 2**63, 2**70])
def test_a_pid_no_process_can_have_is_unreadable_not_a_crash(post: Station, pid: int) -> None:
    write_beat(post.root, pid=pid)
    assert post.watcher().check().verdict is Verdict.UNREADABLE
    assert post.channel.sent == []


def test_the_largest_pid_the_model_takes_is_read(post: Station) -> None:
    write_beat(post.root, pid=2**31 - 1)
    assert post.watcher().check().verdict is Verdict.STOPPED


@pytest.mark.parametrize("pid", [2**31, 2**40, 2**63])
def test_an_error_from_the_liveness_check_other_than_no_such_process_counts_as_alive(
    pid: int,
) -> None:
    assert alive(pid)


@pytest.mark.parametrize(
    "limit", ["Infinity", "NaN", "-1", "0", str(48 * 3600 + 1), '"soon"', "1e999"]
)
def test_a_limit_that_is_not_finite_or_over_48_hours_is_unreadable(
    post: Station, limit: str
) -> None:
    text = json.dumps(beat_fields(limit_seconds=0)).replace(
        '"limit_seconds": 0', f'"limit_seconds": {limit}'
    )
    put(post, text)
    assert post.watcher().check().verdict is Verdict.UNREADABLE


def test_a_limit_of_exactly_48_hours_is_read(post: Station) -> None:
    write_beat(post.root, limit_seconds=48 * 3600)
    assert post.watcher().check().verdict is Verdict.RUNNING


def test_a_heartbeat_dated_more_than_five_minutes_ahead_is_unreadable(post: Station) -> None:
    write_beat(post.root, at=(NOW + timedelta(minutes=5, seconds=1)).isoformat())
    found = post.watcher().check()
    assert found.verdict is Verdict.UNREADABLE
    assert "future" in found.why


def test_a_heartbeat_dated_a_little_ahead_is_running(post: Station) -> None:
    write_beat(post.root, at=(NOW + timedelta(minutes=4)).isoformat())
    assert post.watcher().check().verdict is Verdict.RUNNING


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("This-Mac.local", True),
        ("THIS-MAC", True),
        ("this-mac.lan", True),
        ("this-mac-2.local", False),
        ("other", False),
    ],
)
def test_a_host_matches_without_its_domain_and_case(
    post: Station, written: str, expected: bool
) -> None:
    write_beat(post.root, host=written, pid=31337)
    found = post.watcher().check()
    assert (found.verdict is Verdict.STOPPED) is expected
    if not expected:
        assert found.verdict is Verdict.RUNNING


def test_a_renamed_machine_leaves_the_age_to_decide(post: Station) -> None:
    write_beat(post.root, host="old-name", pid=31337, limit_seconds=600)
    post.clocks.advance(300)
    watcher = post.watcher()
    assert watcher.check().verdict is Verdict.RUNNING
    post.clocks.advance(301)
    assert watcher.check().verdict is Verdict.STOPPED


def test_a_loop_marked_as_stopped_on_request_is_not_announced_at_any_age(post: Station) -> None:
    write_beat(post.root, stopped=True, pid=31337)
    watcher = post.watcher()
    for _ in range(3):
        assert watcher.check().verdict is Verdict.STOPPED_ON_REQUEST
        post.clocks.advance(10 * 3600)
    assert post.channel.sent == []
    assert str(watcher.check()) == "loop stopped on request"


def test_the_short_host_is_the_first_label_in_lower_case() -> None:
    assert short_host("Sean-MBP.local") == "sean-mbp"
    assert short_host("sean-mbp") == "sean-mbp"


def test_the_model_refuses_a_mark_that_is_not_a_boolean() -> None:
    with pytest.raises(ValueError, match="stopped"):
        Heartbeat.model_validate(beat_fields(stopped="maybe"))
