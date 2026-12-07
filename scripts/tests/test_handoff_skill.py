"""The handoff skill's own example, taken through every command the skill names."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILL = (ROOT / "skills" / "handoff" / "SKILL.md").read_text()
STUB = "def run(text: str) -> str:\n    raise NotImplementedError\n"
TREE = {
    "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
    "src/kvlib/__init__.py": "",
    "src/kvlib/text.py": "def run(text: str) -> str:\n    return text.strip()\n",
    "src/kvlib/parser.py": STUB,
    "src/kvlib/cli.py": STUB,
}


def case(module: str, name: str) -> str:
    return f'from kvlib.{module} import run\n\n\ndef test_{name}() -> None:\n    assert run(" a ") == "a"\n'


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    write(repo, TREE | {f"tests/test_{m}.py": case(m, m) for m in ("text", "parser", "cli")})
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "feat: stub"],
        ["remote", "add", "origin", "git@github.com:example/kvlib.git"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    spec = re.search(r"Spec shape:\n\n```\n(.*?)```", SKILL, re.S)
    assert spec is not None
    write(
        tmp_path,
        {
            "spec.yaml": spec.group(1),
            "brief.md": "# kvlib\n\nEach run function strips its text.\n",
            "held-parser/checks/test_parser_edge.py": case("parser", "edge"),
        },
    )
    return tmp_path


def test_a_linked_skill_finds_its_relay_checkout(tmp_path: Path) -> None:
    for page in ("README.md", "site/index.html"):
        assert 'ln -s "$PWD/skills/handoff" ~/.claude/skills/' in (ROOT / page).read_text()
    (tmp_path / ".claude" / "skills").mkdir(parents=True)
    link = f'cd "{ROOT}" && ln -s "$PWD/skills/handoff" ~/.claude/skills/'
    found = re.search(r"^RELAY=.*$", SKILL, re.M)
    assert found is not None
    done = subprocess.run(
        ["sh", "-c", f'{link} && cd / && {found.group(0)} && echo "$RELAY"'],
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(done.stdout.strip()) == ROOT


def steps() -> list[str]:
    """The skill's fenced commands in order: one for each line of an unlabelled block."""
    blocks = re.findall(r"^ +```\n(.*?)^ +```", SKILL, re.S | re.M)
    return [line.strip() for block in blocks for line in block.splitlines() if line.strip()]


def test_the_example_goes_from_init_to_a_queued_run(work: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RELAY_")} | {
        "WORK": str(work),
        "REPO": str(work / "repo"),
        "RELAY_STORE": str(work / "store"),
        "RELAY_ENV_FILE": os.devnull,
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }

    def run(command: str) -> str:
        done = subprocess.run(
            ["sh", "-c", command], cwd=work, env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, f"{command}\n{done.stdout}{done.stderr}"
        return done.stdout

    commands = steps()
    names = [" ".join(command.split()[:2]) for command in commands]
    assert names == [
        "agentctl init",
        "agentctl prepare",
        "relay-controller prove",
        "relay-controller prove",
        "agentctl scope",
        "agentctl prepare",
        "agentctl review",
    ]
    outputs = [run(command) for command in commands]
    assert "ready  content sha256" in outputs[1]
    assert "every check fails as a check" in outputs[2]
    submit = outputs[-1].rstrip().splitlines()[-1].strip()
    assert submit.startswith("agentctl submit ")
    assert re.fullmatch(r"run [0-9a-f-]{36}  queued", run(submit).strip())
