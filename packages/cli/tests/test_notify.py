import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from pushover_server import Reply, Server, serving
from typer.testing import CliRunner, Result

from relay_cli.main import app

TOPIC = "octo-example-topic-0123"


@pytest.fixture(autouse=True)
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RELAY_NTFY_TOPIC", "RELAY_NTFY_URL", "RELAY_NTFY_TOKEN"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    with serving() as found:
        found.reply = Reply(body='{"id":"abc123"}')
        monkeypatch.setenv("RELAY_NTFY_URL", found.base_url)
        yield found


def stored(path: Path, text: str) -> Path:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(text)
    path.chmod(0o600)
    return path


def run(path: Path, *args: str) -> Result:
    return CliRunner().invoke(app, ["--env-file", str(path), "notify", "ntfy", *args])


def topic_line(output: str) -> str:
    found = re.search(r"^  RELAY_NTFY_TOPIC=(\S+)$", output, re.M)
    assert found is not None
    return found.group(1)


def written(path: Path) -> str:
    found = re.search(r"^RELAY_NTFY_TOPIC=(\S+)$", path.read_text(), re.M)
    assert found is not None
    return found.group(1)


def test_a_new_topic_is_128_bits_and_is_written_to_the_env_file(tmp_path: Path) -> None:
    path = tmp_path / "relay" / "env"
    first = run(path)
    assert first.exit_code == 0, first.output
    topic = written(path)
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", topic)
    assert f"I wrote RELAY_NTFY_TOPIC to {path}." in first.stdout
    assert f"https://ntfy.sh/{topic}" in first.stdout
    assert path.stat().st_mode & 0o777 == 0o600


def test_print_gives_the_line_and_changes_no_file(tmp_path: Path) -> None:
    path = tmp_path / "relay" / "env"
    first, second = run(path, "--print"), run(path, "--print")
    assert first.exit_code == 0
    topic = topic_line(first.stdout)
    assert topic != topic_line(second.stdout)
    assert f"https://ntfy.sh/{topic}" in first.stdout
    assert f"chmod 600 {path}" in first.stdout
    assert not os.path.lexists(path)


def test_a_topic_in_the_env_file_is_kept_unless_new_is_passed(tmp_path: Path) -> None:
    before = f"# mine\nRELAY_API_URL=https://api.example.com\nRELAY_NTFY_TOPIC={TOPIC}\n"
    path = stored(tmp_path / "relay" / "env", before)
    kept = run(path)
    assert kept.exit_code == 0
    assert f"https://ntfy.sh/{TOPIC}" in kept.stdout
    assert path.read_text() == before
    replaced = run(path, "--new")
    topic = written(path)
    assert topic != TOPIC
    assert f"https://ntfy.sh/{topic}" in replaced.stdout
    assert path.read_text() == before.replace(TOPIC, topic)


def test_a_file_others_can_read_is_not_written(tmp_path: Path) -> None:
    path = stored(tmp_path / "relay" / "env", "RELAY_API_URL=https://api.example.com\n")
    path.chmod(0o644)
    result = run(path)
    assert result.exit_code == 1
    assert "chmod 600" in result.stderr
    assert "--print" in result.stderr
    assert "Subscribe" not in result.stdout
    assert path.read_text() == "RELAY_API_URL=https://api.example.com\n"


def test_the_test_notice_reaches_the_server_and_is_reported(tmp_path: Path, server: Server) -> None:
    path = stored(tmp_path / "relay" / "env", f"RELAY_NTFY_TOPIC={TOPIC}\n")
    result = run(path, "--test")
    assert result.exit_code == 0
    assert "accepted the test notice" in result.stdout
    (seen,) = server.seen
    assert json.loads(seen.raw)["topic"] == TOPIC


def test_a_refused_test_notice_exits_1(tmp_path: Path, server: Server) -> None:
    server.reply = Reply(status=403)
    result = run(tmp_path / "relay" / "env", "--test")
    assert result.exit_code == 1
    assert "not accepted: ntfy refused the message (403)" in result.stderr


def test_a_short_topic_is_refused_with_what_to_do(tmp_path: Path) -> None:
    path = stored(tmp_path / "relay" / "env", "RELAY_NTFY_TOPIC=short\n")
    result = run(path)
    assert result.exit_code == 1
    assert "generate one" in result.stderr
