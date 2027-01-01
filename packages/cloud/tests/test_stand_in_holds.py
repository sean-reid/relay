"""A hold of the stand-in ends with its block and holds only the calls that name its target."""

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from stand_in_server import _is_named
from stand_in_world import Moto

ACTION = "ssm:PutParameter"
NAME = "/relay/host/release"


@pytest.mark.parametrize(
    ("path", "body", "held"),
    [
        ("/2015-03-31/functions/relay-token/versions", b"", True),
        ("/2015-03-31/functions/relay-token-two/versions", b"", False),
        ("/2015-03-31/functions/not-relay-token/versions", b"", False),
        ("/", b'{"Name": "relay-token"}', True),
        ("/", b'{"FunctionName": "relay-token"}', True),
        ("/", b'{"Name": "relay-token-two"}', False),
        ("/", b'{"Name": "x", "Description": "relay-token"}', False),
        ("/", b'{"Value": "relay-token"}', False),
        ("/", b"not json relay-token", False),
        ("/", b'["relay-token"]', False),
    ],
)
def test_a_call_is_held_when_its_path_or_body_names_the_target_exactly(
    path: str, body: bytes, held: bool
) -> None:
    assert _is_named(path, body, "relay-token") is held


def put(moto: Moto, name: str, value: str) -> threading.Thread:
    ssm = moto.client("ssm")
    thread = threading.Thread(
        target=lambda: ssm.put_parameter(Name=name, Value=value, Type="String", Overwrite=True)
    )
    thread.start()
    return thread


def test_only_the_call_that_names_the_target_waits_for_the_release(stand_in_server: Moto) -> None:
    moto = stand_in_server
    moto.reset()
    with moto.hold_only(ACTION, NAME):
        other = put(moto, "/relay/other", f"mentions {NAME}")
        other.join(timeout=30)
        assert not other.is_alive()
        waiting = put(moto, NAME, "1")
        moto.wait_held(ACTION)
        waiting.join(timeout=1)
        assert waiting.is_alive()
        moto.release(ACTION)
        waiting.join(timeout=30)
        assert not waiting.is_alive()


def test_a_block_that_fails_before_the_release_leaves_no_hold_behind(stand_in_server: Moto) -> None:
    moto = stand_in_server
    moto.reset()
    with pytest.raises(RuntimeError), moto.hold_only(ACTION, NAME):
        raise RuntimeError("the test failed first")
    assert not list(moto.control.glob(f"hold*-{ACTION}"))
    moto.client("ssm").put_parameter(Name="/relay/other", Value="1", Type="String")


def test_a_plain_hold_drops_a_narrowing_left_by_an_earlier_one(stand_in_server: Moto) -> None:
    moto = stand_in_server
    moto.reset()
    (moto.control / f"holdonly-{ACTION}").write_text(NAME)
    moto.hold(ACTION)
    try:
        assert not (moto.control / f"holdonly-{ACTION}").exists()
    finally:
        moto.release(ACTION)


def test_a_call_the_server_is_still_writing_down_is_not_read_yet(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    log.write_text('{"action": "ec2:StartInstances"}\n{"action": "s3:PutObject", "bo')
    moto = cast(Moto, SimpleNamespace(control=tmp_path))
    assert Moto.calls(moto) == [{"action": "ec2:StartInstances"}]
    log.write_text('{"action": "ec2:Start')
    assert Moto.calls(moto) == []
