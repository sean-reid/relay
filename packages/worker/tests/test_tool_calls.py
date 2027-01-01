"""The agent's tool calls, from the session that writes them to the lines the worker keeps."""

import importlib.util
import json
import os
import random
import re
import string
import time
from pathlib import Path
from typing import Any

import pytest

from relay_domain.progress import MAX_CALLS, MAX_TEXT_BYTES, CallKind, ToolCall
from relay_worker.sandbox import PROGRESS_FILE, RAW_ARGUMENT
from relay_worker.tool_calls import recent_calls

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


def ran(out: Path, command: str, hidden: tuple[str, ...] = ()) -> str:
    write(out, {"tool": "Bash", "argument": command})
    (call,) = recent_calls(out, hidden) or ()
    return call.text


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
            ("Grep", {"pattern": "parse_date", "path": f"{os.getcwd()}/src/lib"}),
            ("Bash", {"command": "npm test\ncat <<EOF\nbody\nEOF", "description": "prose"}),
            ("StructuredOutput", {"summary": "done"}),
        )
    )
    assert recent_calls(tmp_path) == (
        ToolCall(kind=CallKind.RUN, text="ran npm test"),
        ToolCall(kind=CallKind.SEARCH, text="searched src/lib"),
        ToolCall(kind=CallKind.EDIT, text="edited src/app.ts"),
        ToolCall(kind=CallKind.EDIT, text="wrote notes.md"),
        ToolCall(kind=CallKind.READ, text="read src/app.ts"),
    )
    kept = (tmp_path / PROGRESS_FILE).read_text()
    for never in ("whole text", "new_string", "body", "prose", "secret plan", "done", "parse_date"):
        assert never not in kept
    assert os.listdir(tmp_path) == [PROGRESS_FILE]


def test_only_the_last_calls_are_kept(tmp_path: Path) -> None:
    recent = module().Recent(tmp_path)
    for number in range(20):
        recent.add(message(("Bash", {"command": f"cat step/{number}.txt"})))
    found = recent_calls(tmp_path)
    assert found is not None
    assert [call.text for call in found] == [
        f"ran cat step/{n}.txt" for n in range(19, 19 - MAX_CALLS, -1)
    ]


def test_a_session_that_cannot_write_carries_on(tmp_path: Path) -> None:
    module().Recent(tmp_path / "missing").add(message(("Bash", {"command": "ls"})))


def test_a_line_of_an_echo_that_runs_on_is_not_kept(tmp_path: Path) -> None:
    recent = module().Recent(tmp_path)
    recent.add(message(("Bash", {"command": 'echo "line one\nline two" > f'})))
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.RUN, text="ran echo …"),)


def test_the_session_and_the_worker_agree_on_the_file_and_the_cut() -> None:
    session = module()
    assert session.PROGRESS_FILE == PROGRESS_FILE
    assert session.RAW_ARGUMENT == RAW_ARGUMENT


LONG = "q7Rt2Lm9Xc4Vb8Nz1Ks6Wd3"
AWS = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"

# The command, what it must not keep, and all that is stored.
SECRETS = [
    (f"echo {TOKEN}", TOKEN, "ran echo …"),
    ("docker login -u me -p hunter2", "hunter2", "ran docker login …"),
    ("redis-cli -a hunter2 ping", "hunter2", "ran redis-cli …"),
    ("tool --pass hunter2", "hunter2", "ran tool …"),
    ("tool --pwd=hunter2", "hunter2", "ran tool …"),
    ("zip -P hunter2 a.zip", "hunter2", "ran zip a.zip …"),
    ("tool -password hunter2", "hunter2", "ran tool …"),
    ("export DB_PASSWORD='a b c'", "a b c", "ran export …"),
    ("password=hunter2 ./run", "hunter2", "ran run"),
    ("db_pass=hunter2 ./run", "hunter2", "ran run"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG cmd", "K7MDENG", "ran cmd"),
    ("login --password hunter2", "hunter2", "ran login …"),
    ("login --api-key=abc123", "abc123", "ran login …"),
    ("login --access-key abc123", "abc123", "ran login …"),
    ("login --credentials 'two words'", "words", "ran login …"),
    ("login --auth-token abc123", "abc123", "ran login …"),
    ("curl -u admin:hunter2 http://localhost", "hunter2", "ran curl …"),
    ('curl -H "Authorization: Bearer abc.def" x', "abc.def", "ran curl …"),
    ("git clone https://user:pass@host/x", "pass", "ran git clone …"),
    ("git clone https://oauth2@host/x", "oauth2", "ran git clone …"),
    ("psql postgres://me:hun/t@r2@localhost/db", "hun", "ran psql …"),
    ("curl 'http://localhost/?token=abc123'", "abc123", "ran curl …"),
    ("curl -H 'X-Api-Key: abc123' x", "abc123", "ran curl …"),
    ("echo sk-ant-api03-abcdefghijklmnopqrstuv", "abcdefghijklmnop", "ran echo …"),
    ("echo attempt-credential-1", "attempt-credential-1", "ran echo …"),
    ("""curl -d '{"password":"hunter2"}' http://localhost""", "hunter2", "ran curl …"),
    ("""curl -d '{"api_token": 12345}' http://localhost""", "12345", "ran curl …"),
    ("curl -H 'PRIVATE-TOKEN: abc123' x", "abc123", "ran curl …"),
    ("curl -H 'api-key: abc123' x", "abc123", "ran curl …"),
    ('curl -u "admin:two words" x', "words", "ran curl …"),
    ("mysql -phunter2 -e 'select 1'", "hunter2", "ran mysql …"),
    ("sshpass -p hunter2 ssh host", "hunter2", "ran sshpass …"),
    ("echo glpat-abcdefgh12345678", "abcdefgh", "ran echo …"),
    ("echo xoxb-1234-abcdefgh", "abcdefgh", "ran echo …"),
    ("echo npm_abcdefgh12345678", "abcdefgh", "ran echo …"),
    (f"vault write x value {LONG}", LONG, "ran vault …"),
    (f"deploy {AWS}", "K7MDENG", "ran deploy …"),
    ("post https://hooks.example.com/services/T0AB1/B0CD2/Xy7Zw9Qp", "Xy7Zw9Qp", "ran post …"),
    (f"grep -r {LONG} .", LONG, "ran grep …"),
    ("frob -p hunter2", "hunter2", "ran frob …"),
    ("mkdir -p a && docker login -u me -p hunter2", "hunter2", "ran mkdir … && docker login …"),
    ('mysql -e "select 1; ls" -phunter2', "hunter2", "ran mysql …"),
    ("uv run mysql -phunter2", "hunter2", "ran uv run mysql …"),
    ("find . -exec mysql -phunter2 ;", "hunter2", "ran find …"),
    ("cargo run -- -p hunter2", "hunter2", "ran cargo run …"),
    ('git -c http.extraheader="AUTHORIZATION: basic dXNlcg==" fetch', "dXNlcg", "ran git …"),
    ("git -c http.https://host/.extraheader=abc123 fetch", "abc123", "ran git …"),
    ("python deploy.py -p hunter2", "hunter2", "ran python deploy.py …"),
    ("node seed.js -p hunter2", "hunter2", "ran node seed.js …"),
    ("pnpm run deploy -p hunter2", "hunter2", "ran pnpm run …"),
    ("curl -su admin:hunter2 http://x", "hunter2", "ran curl …"),
    (r'curl -d "{\"password\":\"hunter2\"}" http://x', "hunter2", "ran curl …"),
    (
        "echo hunter2 | docker login --password-stdin",
        "hunter2",
        "ran echo … | docker login …",
    ),
    ('grep "-p hunter2" notes.txt', "hunter2", "ran grep notes.txt …"),
    ("ls `mysql -phunter2`", "hunter2", "ran ls …"),
    ("aws configure set aws_secret_access_key abc123", "abc123", "ran aws configure …"),
    ("kubectl create secret generic s --from-literal=k=hunter2", "hunter2", "ran kubectl create …"),
    ("sudo -p hunter2 ls", "hunter2", "ran …"),
    ("echo abc/hunter2 | tool", "hunter2", "ran echo … | tool"),
]


@pytest.mark.parametrize(("command", "secret", "said"), SECRETS)
def test_a_command_keeps_no_secret(tmp_path: Path, command: str, secret: str, said: str) -> None:
    text = ran(tmp_path, command, hidden=("attempt-credential-1",))
    assert secret not in text
    assert text == said


@pytest.mark.parametrize(
    ("command", "said"),
    [
        (
            "uv run pytest packages/store/tests -q -k seam",
            "ran uv run pytest packages/store/tests …",
        ),
        ("echo hunter2 | sudo -S apt update", "ran echo … | apt update"),
        ("mkdir -p src/app/models", "ran mkdir src/app/models …"),
        ("git push https://tok@host", "ran git push …"),
        ("npm test", "ran npm test"),
        ("python -m pytest tests/test_a.py", "ran python -m pytest tests/test_a.py"),
        ("npx prettier --write src/app.ts", "ran npx prettier src/app.ts …"),
        ("poetry run ruff check src/x.py", "ran poetry run ruff src/x.py …"),
        ("uv run --with x pytest", "ran uv run …"),
        ("env A=1 nohup time /usr/bin/make build", "ran make build"),
        ("cat a.txt b.txt c.txt d.txt", "ran cat a.txt b.txt c.txt …"),
        ("a; b || c && d", "ran a; b || c …"),
        ("cd web\nnpm ci", "ran cd …; npm ci"),
        ("cat /etc/passwd ../x.py ~/y.py a:b/c.py me@h/c.py", "ran cat …"),
        ("ls 2>/dev/null", "ran ls …"),
        ("pytest tests 2>&1 | tail -20", "ran pytest … | tail …"),
        ("ls # the token is hunter2", "ran ls …"),
        ('"$HOME/bin/tool" run', "ran …"),
        ("ls $(cat secret.txt) src/a.py", "ran ls src/a.py …"),
        ('ls "$(echo "one two three")" src/a.py', "ran ls src/a.py …"),
        ("ls $'a\\' b.py' src/a.py", "ran ls src/a.py …"),
        ("diff <(cat one.py) two.py", "ran diff two.py …"),
        ("(cd web && ls)", "ran cd … && …"),
        ("case x in hunter2) ls ;; esac", "ran case …; esac"),
        ('git commit -m "line of the', "ran git commit …"),
        ('echo "line one', "ran echo …"),
        ("echo line \\", "ran echo …"),
        ("sh -c 'echo line > out.txt'", "ran sh …"),
        ("python3 - <<'PY'\nimport secret_module\nPY", "ran python3 …"),
        ("cat <<< 'line of the file'", "ran cat …"),
    ],
)
def test_only_what_is_known_safe_is_shown(tmp_path: Path, command: str, said: str) -> None:
    assert ran(tmp_path, command) == said


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("echo '<p>hello</p>' > index.html", "wrote index.html"),
        ('echo "a && b" > .env', "wrote .env"),
        ("cat > notes.md <<'EOF'", "wrote notes.md"),
        ("cat <<EOF >> conf/app.ini", "wrote conf/app.ini"),
        ("cat > notes.md", "wrote notes.md"),
        ("printf 'line of the file' | tee -a notes.txt", "wrote notes.txt"),
        ("echo line | sudo tee /etc/hosts >/dev/null", "wrote a file"),
        ("{ echo line; echo more; } >out.txt", "wrote out.txt"),
        ("echo line>>out.txt", "wrote out.txt"),
        ('echo x > "$TARGET"', "wrote a file"),
        ("echo x > hunter2", "wrote a file"),
    ],
)
def test_a_command_that_writes_text_keeps_the_file_and_none_of_the_text(
    tmp_path: Path, command: str, said: str
) -> None:
    write(tmp_path, {"tool": "Bash", "argument": command})
    assert recent_calls(tmp_path) == (ToolCall(kind=CallKind.EDIT, text=said),)


@pytest.mark.parametrize(
    ("tool", "argument", "said"),
    [
        ("Read", "src/Migration2026/Up2Handler", "read src/Migration2026/Up2Handler"),
        ("Read", "/etc/passwd", "read a file"),
        ("Edit", "../outside.py", "edited a file"),
        ("Write", "has space.py", "wrote a file"),
        ("Grep", "", "searched"),
        ("Glob", "**/*.ts", "searched"),
        ("WebFetch", "http://example.com", "used WebFetch"),
        ("a b hunter2", "", "used a tool"),
        ("Read", f"src/{TOKEN}.py", "read src/[redacted].py"),
    ],
)
def test_a_tool_shows_its_path_and_nothing_else(
    tmp_path: Path, tool: str, argument: str, said: str
) -> None:
    write(tmp_path, {"tool": tool, "argument": argument})
    (call,) = recent_calls(tmp_path) or ()
    assert call.text == said


TEMPLATES = (
    "{a}",
    "ls {a}",
    "mysql -p{a} {b}",
    "tool --flag {a} --other={b}",
    "git {a}",
    "git commit -m {a} {b}",
    "docker login -u {a} -p {b}",
    "echo {a} | tool {b}",
    "curl -H 'x: {a}' http://h/{b}",
    "A={a} env B={b} make",
    "uv run pytest -k {a} {b}",
    'x "{a}" `y {b}`',
    "cat > out.txt <<EOF\n{a}\n{b}",
)


def test_no_generated_argument_is_kept_unless_it_is_a_path_or_a_subcommand(
    tmp_path: Path,
) -> None:
    rng = random.Random(600)
    alphabet = string.ascii_letters + string.digits + "_-.!%^*+,=?@:/~"

    def token() -> str:
        return "".join(rng.choices(alphabet, k=rng.randrange(6, 30))) + str(rng.randrange(10))

    for _ in range(100):
        for template in TEMPLATES:
            a, b = token(), token()
            line = template.format(a=a, b=b)
            text = ran(tmp_path, line)
            for value in (a, b):
                if template == "{a}" or value not in text:
                    continue
                path = re.fullmatch(r"[A-Za-z0-9_./-]+", value) and (
                    "/" in value or re.search(r"\.[A-Za-z]{1,5}$", value)
                )
                subcommand = template == "git {a}" and re.fullmatch(r"[a-z-]{1,16}", value)
                assert path or subcommand, (line, text)


@pytest.mark.parametrize(
    "line", ["$(" * 5000, '"$(' * 3300, "a;" * 5000, "x-" * 5000, "`'\"" * 3300, "(" * 10_000]
)
def test_a_hostile_line_is_read_quickly(tmp_path: Path, line: str) -> None:
    write(tmp_path, *({"tool": "Bash", "argument": line},) * 3)
    started = time.monotonic()
    found = recent_calls(tmp_path)
    assert found is not None
    assert len(found) == 3
    assert time.monotonic() - started < 2
    assert all(len(call.text.encode()) <= MAX_TEXT_BYTES for call in found)


def test_a_cut_argument_loses_its_last_word(tmp_path: Path) -> None:
    full = ("ls " + "a " * RAW_ARGUMENT)[: RAW_ARGUMENT - 8] + " src/a.p"
    assert "src/a" not in ran(tmp_path, full)


def test_a_long_line_is_cut(tmp_path: Path) -> None:
    text = ran(tmp_path, "cat " + " ".join(f"{'d' * 60}/{n}.py" for n in range(3)))
    assert len(text.encode()) <= MAX_TEXT_BYTES
    assert text.endswith("…")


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
