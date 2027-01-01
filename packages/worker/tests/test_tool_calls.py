"""The agent's tool calls, from the session that writes them to the lines the worker keeps."""

import importlib.util
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from relay_domain.progress import MAX_CALLS, MAX_TEXT_BYTES, CallKind, ToolCall
from relay_worker.sandbox import PROGRESS_FILE, RAW_ARGUMENT
from relay_worker.tool_calls import recent_calls, redact_typed

AGENT_MAIN = Path(__file__).parents[1] / "src/relay_worker/agent_main.py"
TOKEN = "ghp_" + "a1" * 18


def sdk() -> Any:
    """The agent's own packages, which only one CI job installs and that job requires."""
    if os.environ.get("RELAY_REQUIRE_AGENT"):
        return importlib.import_module("claude_agent_sdk")
    return pytest.importorskip("claude_agent_sdk")


def module() -> Any:
    sdk()
    spec = importlib.util.spec_from_file_location("agent_main_for_calls", AGENT_MAIN)
    assert spec is not None
    assert spec.loader is not None
    found = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(found)
    return found


def message(*calls: tuple[str, dict[str, Any]]) -> Any:
    blocks = [sdk().TextBlock(text="I will look at the secret plan.")]
    blocks += [
        sdk().ToolUseBlock(id=f"toolu_{at}", name=name, input=given)
        for at, (name, given) in enumerate(calls)
    ]
    return sdk().AssistantMessage(content=blocks, model="m")


def write(out: Path, *calls: dict[str, str]) -> None:
    (out / PROGRESS_FILE).write_text(json.dumps({"calls": list(calls)}))


def test_what_the_session_writes_is_what_the_worker_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    recent = module().Recent(tmp_path)
    recent.add(message(("Read", {"file_path": f"{os.getcwd()}/src/app.ts"})))
    recent.add(message(("Write", {"file_path": "notes.md", "content": "the file's whole text"})))
    recent.add(
        message(
            ("Edit", {"file_path": "src/app.ts", "old_string": "old", "new_string": "new"}),
            ("Grep", {"pattern": "parse_date"}),
            ("Bash", {"command": "npm test\ncat <<EOF\nbody\nEOF", "description": "prose"}),
            ("StructuredOutput", {"summary": "done"}),
        )
    )
    assert recent_calls(tmp_path) == (
        ToolCall(kind=CallKind.RUN, text="ran npm test"),
        ToolCall(kind=CallKind.SEARCH, text="searched for parse_date"),
        ToolCall(kind=CallKind.EDIT, text="edited src/app.ts"),
        ToolCall(kind=CallKind.EDIT, text="wrote notes.md"),
        ToolCall(kind=CallKind.READ, text="read src/app.ts"),
    )
    kept = (tmp_path / PROGRESS_FILE).read_text()
    for never in ("whole text", "new_string", "body", "prose", "secret plan", "done"):
        assert never not in kept
    assert os.listdir(tmp_path) == [PROGRESS_FILE]


def test_only_the_last_calls_are_kept(tmp_path: Path) -> None:
    recent = module().Recent(tmp_path)
    for number in range(20):
        recent.add(message(("Bash", {"command": f"step {number}"})))
    found = recent_calls(tmp_path)
    assert found is not None
    assert [call.text for call in found] == [f"ran step {n}" for n in range(19, 19 - MAX_CALLS, -1)]


def test_a_session_that_cannot_write_carries_on(tmp_path: Path) -> None:
    module().Recent(tmp_path / "missing").add(message(("Bash", {"command": "ls"})))


def test_a_command_with_a_token_and_an_assignment_keeps_neither(tmp_path: Path) -> None:
    command = f'API_TOKEN="two words" GH={TOKEN} curl -H "Authorization: Basic dXNlcjpwdw==" x'
    write(tmp_path, {"tool": "Bash", "argument": command})
    (call,) = recent_calls(tmp_path) or ()
    assert call.text == (
        'ran API_TOKEN=[redacted] GH=[redacted] curl -H "Authorization: [redacted]" x'
    )


LONG = "q7Rt2Lm9Xc4Vb8Nz1Ks6Wd3"


@pytest.mark.parametrize(
    ("command", "secret"),
    [
        (f"echo {TOKEN}", TOKEN),
        ("docker login -u me -p hunter2", "hunter2"),
        ("redis-cli -a hunter2 ping", "hunter2"),
        ("tool --pass hunter2", "hunter2"),
        ("tool --pwd=hunter2", "hunter2"),
        ("zip -P hunter2 a.zip", "hunter2"),
        ("tool -password hunter2", "hunter2"),
        ("export DB_PASSWORD='a b c'", "a b c"),
        ("password=hunter2 ./run", "hunter2"),
        ("db_pass=hunter2 ./run", "hunter2"),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG cmd", "K7MDENG"),
        ("login --password hunter2", "hunter2"),
        ("login --api-key=abc123", "abc123"),
        ("login --access-key abc123", "abc123"),
        ("login --credentials 'two words'", "words"),
        ("login --auth-token abc123", "abc123"),
        ("curl -u admin:hunter2 http://localhost", "hunter2"),
        ('curl -H "Authorization: Bearer abc.def" x', "abc.def"),
        ("git clone https://user:pass@host/x", "pass"),
        ("git clone https://oauth2@host/x", "oauth2"),
        ("psql postgres://me:hun/t@r2@localhost/db", "hun"),
        ("curl 'http://localhost/?token=abc123'", "abc123"),
        ("curl -H 'X-Api-Key: abc123' x", "abc123"),
        ("echo sk-ant-api03-abcdefghijklmnopqrstuv", "abcdefghijklmnop"),
        ("echo attempt-credential-1", "attempt-credential-1"),
        ("""curl -d '{"password":"hunter2"}' http://localhost""", "hunter2"),
        ("""curl -d '{"api_token": 12345}' http://localhost""", "12345"),
        ("curl -H 'PRIVATE-TOKEN: abc123' x", "abc123"),
        ("curl -H 'api-key: abc123' x", "abc123"),
        ('curl -u "admin:two words" x', "words"),
        ("mysql -phunter2 -e 'select 1'", "hunter2"),
        ("sshpass -p hunter2 ssh host", "hunter2"),
        ("echo glpat-abcdefgh12345678", "abcdefgh"),
        ("echo xoxb-1234-abcdefgh", "abcdefgh"),
        ("echo npm_abcdefgh12345678", "abcdefgh"),
        (f"vault write x value {LONG}", LONG),
        ("deploy wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "K7MDENG"),
        ("post https://hooks.example.com/services/T0AB1/B0CD2/Xy7Zw9Qp", "Xy7Zw9Qp"),
        (f"grep -r {LONG} .", LONG),
        ("frob -p hunter2", "hunter2"),
        ("mkdir -p a && docker login -u me -p hunter2", "hunter2"),
        ('mysql -e "select 1; ls" -phunter2', "hunter2"),
        ("uv run mysql -phunter2", "hunter2"),
        ("find . -exec mysql -phunter2 ;", "hunter2"),
        ("cargo run -- -p hunter2", "hunter2"),
        ('git -c http.extraheader="AUTHORIZATION: basic dXNlcg==" fetch', "dXNlcg"),
        ("git -c http.https://host/.extraheader=abc123 fetch", "abc123"),
    ],
)
def test_a_command_keeps_no_secret(tmp_path: Path, command: str, secret: str) -> None:
    write(tmp_path, {"tool": "Bash", "argument": command})
    (call,) = recent_calls(tmp_path, hidden=("attempt-credential-1",)) or ()
    assert secret not in call.text


@pytest.mark.parametrize(
    "command",
    [
        "git push -u origin main && pytest tests/test_auth.py::TestAuth::test_login -k keys",
        "pytest packages/store/tests/contract/test_a_rather_long_module_name_2.py -q",
        "cat src/components/MyComponent2.tsx",
        f"git show {'0123456789abcdef' * 2}01234567",
        f"git diff {'a1' * 20}..{'b2' * 20}",
        "ls ./node_modules/.bin 2>/dev/null",
        "echo done",
        "mkdir -p src/app/models",
        "ls -la",
        "ls -a src",
        "cp -p a b",
        "pytest -p no:randomly -k name",
        "cd app && sudo mkdir -p build",
        "uv run pytest -p no:randomly",
        "python -m pytest -p no:randomly",
        "git add -p src",
        "cargo build --target x86_64/release",
    ],
)
def test_an_ordinary_command_is_left_as_it_is(command: str) -> None:
    assert redact_typed(command) == command


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("echo '<p>hello</p>' > index.html", "wrote index.html"),
        ('echo "a && b" > .env', "wrote .env"),
        ('echo "line one', "ran echo"),
        ('cd app && printf "line one', "ran printf"),
        ("cat > notes.md <<'EOF'", "wrote notes.md"),
        ("cat <<EOF >> conf/app.ini", "wrote conf/app.ini"),
        ("cat > notes.md", "wrote notes.md"),
        ("printf 'line of the file' | tee -a notes", "wrote notes"),
        ("echo line | sudo tee /etc/hosts >/dev/null", "wrote /etc/hosts"),
        ("{ echo line; echo more; } >out.txt", "wrote out.txt"),
        ("echo line>>out.txt", "wrote out.txt"),
        ("python3 - <<'PY'", "ran python3"),
        ("cat <<< 'line of the file'", "ran cat"),
        ("sh -c 'echo line > out.txt'", "ran sh"),
        ('git commit -m "line of the', "ran git"),
        ("echo line \\", "ran echo"),
    ],
)
def test_a_command_that_writes_text_keeps_the_file_and_none_of_the_text(
    tmp_path: Path, command: str, said: str
) -> None:
    write(tmp_path, {"tool": "Bash", "argument": command})
    (call,) = recent_calls(tmp_path) or ()
    assert call.text == said


def test_a_line_of_an_echo_that_runs_on_is_not_kept(tmp_path: Path) -> None:
    recent = module().Recent(tmp_path)
    recent.add(message(("Bash", {"command": 'echo "line one\nline two" > f'})))
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.RUN, text="ran echo"),)


def test_the_session_and_the_worker_agree_on_the_file_and_the_cut() -> None:
    session = module()
    assert session.PROGRESS_FILE == PROGRESS_FILE
    assert session.RAW_ARGUMENT == RAW_ARGUMENT


def test_a_path_a_file_tool_names_is_kept_however_long_its_words(tmp_path: Path) -> None:
    path = "src/Migration20260101AddUserAccounts/Up2Handler"
    write(tmp_path, {"tool": "Read", "argument": path})
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.READ, text=f"read {path}"),)


def test_a_long_argument_is_cut_and_a_cut_one_loses_its_last_word(tmp_path: Path) -> None:
    long = "x" * 300
    full = ("y " * RAW_ARGUMENT)[: RAW_ARGUMENT - 6] + " ghp_a1"
    write(tmp_path, {"tool": "Bash", "argument": long}, {"tool": "Bash", "argument": full})
    last, first = recent_calls(tmp_path) or ()
    assert len(first.text.encode()) <= MAX_TEXT_BYTES
    assert first.text.endswith("…")
    assert "ghp_" not in last.text


def test_an_argument_longer_than_the_sandbox_cuts_it_to_is_cut_again_before_matching(
    tmp_path: Path,
) -> None:
    write(tmp_path, *({"tool": "Bash", "argument": "x-" * 5000},) * 6)
    started = time.monotonic()
    assert len(recent_calls(tmp_path) or ()) == 6
    assert time.monotonic() - started < 5


def test_another_tool_is_named_and_its_input_is_not(tmp_path: Path) -> None:
    write(tmp_path, {"tool": "WebFetch", "argument": "http://example.com"})
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.OTHER, text="used WebFetch"),)


@pytest.mark.parametrize(
    "content", ["{not json", "[]", '{"calls": 3}', "[" * 100_000, " " * 70_000]
)
def test_a_file_the_sandbox_spoiled_answers_nothing(tmp_path: Path, content: str) -> None:
    (tmp_path / PROGRESS_FILE).write_text(content)
    assert recent_calls(tmp_path) is None


def test_entries_in_an_unknown_shape_are_left_out(tmp_path: Path) -> None:
    (tmp_path / PROGRESS_FILE).write_text(
        '{"calls": [1, {"tool": 2, "argument": "a"}, {"tool": "Bash", "argument": "ls"}]}'
    )
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.RUN, text="ran ls"),)


@pytest.mark.parametrize("make", ["link", "fifo"])
def test_a_link_or_a_pipe_is_not_read(tmp_path: Path, make: str) -> None:
    target = tmp_path / "elsewhere"
    target.write_text('{"calls": [{"tool": "Bash", "argument": "ls"}]}')
    if make == "link":
        (tmp_path / PROGRESS_FILE).symlink_to(target)
    else:
        os.mkfifo(tmp_path / PROGRESS_FILE)
    assert recent_calls(tmp_path) is None
