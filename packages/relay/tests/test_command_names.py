"""What relay prints and shows names `relay` commands, and only ones that exist."""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from command_tree import tree

from relay_domain import installed
from relay_domain.commandline import from_checkout, in_checkout, relay_command

ROOT = Path(__file__).resolve().parents[3]
# A program name as a word: not a unit file, a path or a longer name such as relay-worker-.
OLD_NAME = re.compile(
    r"(?<![\w/.-])(agentctl|relay-cloud|relay-controller|relay-worker|relay-schema)"
    r"(?![\w/-]|\.\w)"
)
# Whole strings that are the old name as data, or as the prog of the old entry point.
ALLOWED = {
    ("packages/controller/src/relay_controller/main.py", "relay-controller"),  # prog
    ("packages/worker/src/relay_worker/main.py", "relay-worker"),  # prog
    ("packages/domain/src/relay_domain/schema.py", "relay-schema"),  # prog
    ("packages/worker/src/relay_worker/idle_exit.py", "relay-worker"),  # distribution name
    ("packages/cloud/src/relay_cloud/release.py", "relay-cloud"),  # User-Agent
    ("packages/cloud/src/relay_cloud/settings.py", "relay-cloud"),  # tag on AWS resources
    ("packages/cloud/src/relay_cloud/sentences.py", "relay-cloud"),  # distribution name
}
HELPERS = {"relay_command", "from_checkout", "in_checkout", "relayCommand", "fromCheckout"}
TS_CALL = re.compile(r"\b(?:relayCommand|fromCheckout)\(\s*([^)]*?)\s*\)")
WORD = r"[a-z][a-z-]*"
# `relay ...` in backticks or after `uv run`, and in a skill page starting a line of code.
QUOTED = re.compile(rf'(?:`|uv run (?:--project "[^"]*" )?)relay((?: {WORD})+)')
LINE = re.compile(rf"^ +relay((?: {WORD})+)", re.M)
ANYWHERE = re.compile(rf"(?<![\w/.-])relay((?: {WORD})+)")


def python_strings() -> Iterator[tuple[str, str]]:
    """Every string and bytes literal of the packages, docstrings included."""
    for path in sorted(ROOT.glob("packages/*/src/**/*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes):
                value = node.value
                text = value.decode(errors="replace") if isinstance(value, bytes) else value
                yield str(path.relative_to(ROOT)), text


def page_texts() -> Iterator[tuple[str, str]]:
    """The dashboard's sources and the skill pages, whole."""
    paths = [*ROOT.glob("dashboard/src/**/*"), *ROOT.glob("skills/**/*.md")]
    for path in sorted(p for p in paths if p.suffix in {".ts", ".css", ".html", ".md"}):
        yield str(path.relative_to(ROOT)), path.read_text()


def helper_words() -> Iterator[tuple[str, str]]:
    """What each call of a helper names. An argument that is not a literal can't be checked."""
    for path in sorted(ROOT.glob("packages/*/src/**/*.py")):
        if path.name == "commandline.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in HELPERS:
                (arg,) = node.args
                assert isinstance(arg, ast.Constant), f"{path}:{node.lineno}"
                assert isinstance(arg.value, str), f"{path}:{node.lineno}"
                yield str(path.relative_to(ROOT)), arg.value
    for name, text in page_texts():
        if name != "dashboard/src/commands.ts":
            for call in TS_CALL.finditer(text):
                assert re.fullmatch(r'"[^"]*"', call[1]), f"{name}: {call[0]}"
                yield name, call[1][1:-1]


def unknown(words: str, commands: set[str]) -> bool:
    """Whether `words` starts with no command, or gives a group a subcommand it lacks."""
    parts = words.split()
    for end in range(len(parts), 0, -1):
        path = " ".join(parts[:end])
        if path in commands:
            is_group = any(other.startswith(f"{path} ") for other in commands)
            return is_group and end < len(parts)
    return True


def named(text: str, roots: set[str], page: str = "") -> Iterator[str]:
    """The commands a text names: any quoted one, and any that starts like one."""
    lines = LINE.finditer(text) if page.endswith(".md") else iter(())
    for match in [*QUOTED.finditer(text), *lines]:
        yield match[1].strip()
    for match in ANYWHERE.finditer(" ".join(text.split())):
        if match[1].split()[0] in roots:
            yield match[1].strip()


def old_names(where: str, text: str) -> list[str]:
    if (where, text) in ALLOWED:
        return []
    return [
        f"{where}: {text[max(0, m.start() - 40) : m.end() + 40]!r}" for m in OLD_NAME.finditer(text)
    ]


def test_nothing_a_person_reads_names_an_old_command() -> None:
    found = [
        line
        for where, text in [*python_strings(), *page_texts()]
        for line in old_names(where, text)
    ]
    assert not found, "name the relay command instead:\n" + "\n".join(found)


# `uv run` written out where from_checkout would drop it for an install: before relay, or ending
# the literal that an f-string continues with a command.
WRITTEN_UV_RUN = re.compile(r"uv run (relay\b|$)")


def test_no_string_spells_uv_run_relay_by_hand() -> None:
    written = [
        f"{where}: {text!r}"
        for where, text in python_strings()
        if where != "packages/domain/src/relay_domain/commandline.py"
        and WRITTEN_UV_RUN.search(text)
    ]
    assert not written, "use from_checkout:\n" + "\n".join(written)


def test_no_string_holds_a_helper_call_as_text() -> None:
    """A call in a string that lacks its f prefix is printed as written."""
    left = [
        f"{where}: {text!r}"
        for where, text in python_strings()
        if where != "packages/domain/src/relay_domain/commandline.py"
        and re.search(r"relay_command\(|from_checkout\(|in_checkout\(|\{PROGRAM", text)
    ]
    assert not left, "\n".join(left)


def test_every_allowed_string_is_still_there() -> None:
    assert set(python_strings()) >= ALLOWED


@pytest.mark.parametrize(
    "text",
    ["run agentctl login", "`relay-controller vet`", "use relay-worker", "uv run relay-cloud up"],
)
def test_an_old_name_is_found(text: str) -> None:
    assert old_names("x.py", text)


@pytest.mark.parametrize(
    "text", ["relay-worker.service", "relay-worker-", ".venv/bin/relay-worker", "relay_cloud"]
)
def test_a_longer_name_or_a_path_is_left_alone(text: str) -> None:
    assert not old_names("x.py", text)


def test_every_command_a_message_names_exists() -> None:
    commands = set(tree())
    roots = {command.split()[0] for command in commands}
    helped = list(helper_words())
    written = [
        (where, words)
        for where, text in [*python_strings(), *page_texts()]
        for words in named(text, roots, where)
    ]
    assert len(helped) > 100, helped
    assert len(written) > 50, written
    groups = {c for c in commands if any(other.startswith(f"{c} ") for other in commands)}
    missing = [
        f"{where}: relay {words}" for where, words in helped if words not in commands - groups
    ]
    missing += [f"{where}: relay {words}" for where, words in written if unknown(words, commands)]
    assert not missing, "\n".join(missing)


@pytest.mark.parametrize(
    "text",
    ["`relay aprove x`", "uv run relay cloud limti", "then relay dev simulat", "relay attempt opn"],
)
def test_a_command_that_is_not_there_is_found(text: str) -> None:
    commands = set(tree())
    roots = {command.split()[0] for command in commands}
    assert any(unknown(words, commands) for words in named(text, roots))


def test_the_helpers_spell_the_command() -> None:
    assert relay_command("cloud limit") == "relay cloud limit"
    assert in_checkout("login") == "uv run relay login"


@pytest.mark.parametrize(
    ("wheel", "spelled"), [(False, "uv run relay login"), (True, "relay login")]
)
def test_a_hint_follows_how_relay_runs(
    monkeypatch: pytest.MonkeyPatch, wheel: bool, spelled: str
) -> None:
    monkeypatch.setattr(installed, "from_wheel", lambda: wheel)
    assert from_checkout("login") == spelled
    assert in_checkout("login") == "uv run relay login"
