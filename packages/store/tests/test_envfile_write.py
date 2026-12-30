"""The env file writer adds or replaces one line and refuses a file it can't keep private."""

import os
from pathlib import Path

import pytest

from relay_store import envfile
from relay_store.envfile import EnvFileError, set_value

TOPIC = "octo-example-topic-0123"
KEY = "RELAY_NTFY_TOPIC"


def stored(tmp_path: Path, data: bytes, mode: int = 0o600) -> Path:
    path = tmp_path / "relay" / "env"
    path.parent.mkdir(mode=0o700)
    path.write_bytes(data)
    path.chmod(mode)
    return path


def test_an_absent_file_and_directory_are_made_private(tmp_path: Path) -> None:
    path = tmp_path / "relay" / "env"
    old = os.umask(0o000)
    try:
        set_value(path, KEY, TOPIC)
    finally:
        os.umask(old)
    assert path.read_bytes() == f"{KEY}={TOPIC}\n".encode()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert os.listdir(path.parent) == ["env"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            b"# keys\n\n  RELAY_API_URL = 'https://a.example'  \nRELAY_NTFY_TOPIC=old\n# end",
            b"# keys\n\n  RELAY_API_URL = 'https://a.example'  \nRELAY_NTFY_TOPIC=NEW\n# end",
        ),
        (b" RELAY_NTFY_TOPIC = old \r\n#x\r\n", b"RELAY_NTFY_TOPIC=NEW\r\n#x\r\n"),
        (b"RELAY_NTFY_TOPIC=old", b"RELAY_NTFY_TOPIC=NEW"),
        (b"# RELAY_NTFY_TOPIC=old\n", b"# RELAY_NTFY_TOPIC=old\nRELAY_NTFY_TOPIC=NEW\n"),
        (b"RELAY_API_URL=x", b"RELAY_API_URL=x\nRELAY_NTFY_TOPIC=NEW\n"),
        (b"RELAY_API_URL=x\r\n", b"RELAY_API_URL=x\r\nRELAY_NTFY_TOPIC=NEW\r\n"),
        (b"", b"RELAY_NTFY_TOPIC=NEW\n"),
    ],
)
def test_only_the_one_line_changes(tmp_path: Path, before: bytes, after: bytes) -> None:
    path = stored(tmp_path, before)
    set_value(path, KEY, "NEW")
    assert path.read_bytes() == after
    assert envfile.read(path)[KEY] == "NEW"


def test_a_symlink_is_refused_and_its_target_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "relay" / "env"
    path.parent.mkdir(mode=0o700)
    target = tmp_path / "elsewhere"
    target.write_text("RELAY_API_URL=x\n")
    target.chmod(0o600)
    path.symlink_to(target)
    with pytest.raises(EnvFileError):
        set_value(path, KEY, TOPIC)
    assert path.is_symlink()
    assert target.read_text() == "RELAY_API_URL=x\n"


def test_a_symlinked_parent_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir(mode=0o700)
    (tmp_path / "relay").symlink_to(tmp_path / "real")
    with pytest.raises(EnvFileError):
        set_value(tmp_path / "relay" / "env", KEY, TOPIC)
    assert os.listdir(tmp_path / "real") == []


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o620, 0o602])
def test_a_file_others_can_read_or_write_is_refused(tmp_path: Path, mode: int) -> None:
    path = stored(tmp_path, b"RELAY_API_URL=x\n", mode)
    with pytest.raises(EnvFileError, match="chmod"):
        set_value(path, KEY, TOPIC)
    assert path.read_bytes() == b"RELAY_API_URL=x\n"


def test_a_parent_others_can_write_is_refused(tmp_path: Path) -> None:
    path = stored(tmp_path, b"")
    path.parent.chmod(0o777)
    with pytest.raises(EnvFileError, match="writable by others"):
        set_value(path, KEY, TOPIC)


def test_a_file_that_does_not_parse_is_left_as_it_is(tmp_path: Path) -> None:
    path = stored(tmp_path, b"not a setting\n")
    with pytest.raises(EnvFileError, match="expected KEY=value"):
        set_value(path, KEY, TOPIC)
    assert path.read_bytes() == b"not a setting\n"


@pytest.mark.parametrize("value", ["a\nRELAY_API_URL=x", "a\u2028b", " a", "'a", ""])
def test_a_value_that_would_not_read_back_is_refused(tmp_path: Path, value: str) -> None:
    with pytest.raises(EnvFileError):
        set_value(tmp_path / "relay" / "env", KEY, value)
    assert not (tmp_path / "relay" / "env").exists()


@pytest.mark.parametrize("call", ["fsync", "replace"])
def test_a_write_that_fails_leaves_the_old_file_and_no_partial_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    path = stored(tmp_path, b"RELAY_API_URL=x\n")

    def full(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, call, full)
    with pytest.raises(EnvFileError, match="No space"):
        set_value(path, KEY, TOPIC)
    assert path.read_bytes() == b"RELAY_API_URL=x\n"
    assert os.listdir(path.parent) == ["env"]


def test_an_edit_made_while_writing_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = stored(tmp_path, b"RELAY_API_URL=x\n")
    real = os.fsync

    def edit(descriptor: int) -> None:
        path.write_bytes(b"RELAY_API_URL=edited\n")
        real(descriptor)

    monkeypatch.setattr(os, "fsync", edit)
    with pytest.raises(EnvFileError, match="changed"):
        set_value(path, KEY, TOPIC)
    assert path.read_bytes() == b"RELAY_API_URL=edited\n"
    assert os.listdir(path.parent) == ["env"]


def test_a_directory_that_will_not_sync_does_not_undo_or_deny_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = stored(tmp_path, b"")
    real, calls = os.fsync, []

    def second_fails(descriptor: int) -> None:
        calls.append(descriptor)
        if len(calls) > 1:
            raise OSError(5, "Input/output error")
        real(descriptor)

    monkeypatch.setattr(os, "fsync", second_fails)
    set_value(path, KEY, TOPIC)
    assert len(calls) == 2
    assert envfile.read(path)[KEY] == TOPIC
