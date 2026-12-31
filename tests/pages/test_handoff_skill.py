"""The handoff skill's own example, taken through every command the skill names."""

import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest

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


def lookup() -> str:
    found = re.search(r"^RELAY=\nfor d in .*?^done$", SKILL, re.S | re.M)
    assert found is not None
    return found.group(0)


def link(target: Path, name: Path) -> None:
    name.parent.mkdir(parents=True, exist_ok=True)
    name.symlink_to(target)


def fake_checkout(root: Path) -> Path:
    (root / "skills" / "handoff").mkdir(parents=True)
    (root / "skills" / "handoff" / "SKILL.md").write_text("x")
    (root / "packages" / "controller").mkdir(parents=True)
    return root


SHELLS = ["sh", "zsh", "bash"]
PLACES = [
    "home",
    "project",
    "project through home",
    "both",
    "home from a subdirectory",
    "nothing",
    "a stale RELAY",
    "a path with a space",
    "a copied project folder",
    "a project without relay's files",
]


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("place", PLACES)
def test_a_linked_skill_finds_its_relay_checkout(tmp_path: Path, shell: str, place: str) -> None:
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} here")
    assert "uv run relay skill install --link" in (ROOT / "README.md").read_text()
    assert 'ln -s "$PWD/skills/handoff" ~/.claude/skills/' in (ROOT / "site/index.html").read_text()
    skill = ROOT / "skills" / "handoff"
    home, project = tmp_path / "home", tmp_path / "project"
    (project / "sub").mkdir(parents=True)
    (project / "pyproject.toml").write_text("[project]\n")
    other = fake_checkout(tmp_path / "other") / "skills" / "handoff"
    ours, theirs = home / ".claude" / "skills" / "handoff", project / ".claude/skills/handoff"
    wanted: Path | None = ROOT
    if place == "project through home":
        link(skill, ours)
        link(ours, theirs)
    elif place == "both":
        link(other, ours)
        link(skill, theirs)
    elif place == "project":
        link(skill, theirs)
    elif place == "nothing":
        wanted = None
    elif place == "a stale RELAY":
        link(skill, ours)
    elif place == "a path with a space":
        spaced = fake_checkout(tmp_path / "my relay")
        link(spaced / "skills" / "handoff", ours)
        wanted = spaced
    elif place == "a copied project folder":
        theirs.parent.mkdir(parents=True)
        shutil.copytree(skill, theirs)
        link(skill, ours)
    elif place == "a project without relay's files":
        link(tmp_path / "project", theirs)
        wanted = None
    else:
        link(skill, ours)
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    where = project / "sub" if "subdirectory" in place else project
    done = subprocess.run(
        [shell, "-c", f'{lookup()}\necho "$RELAY"'],
        cwd=where,
        env={"HOME": str(home), "PATH": os.environ["PATH"], "RELAY": "/stale/relay"},
        capture_output=True,
        text=True,
        check=True,
    )
    found = done.stdout.strip()
    assert (Path(found) if found else None) == wanted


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

    def run_apart(command: str, apart: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", "-c", command], cwd=work, env=apart, capture_output=True, text=True
        )

    def run(command: str) -> str:
        done = run_apart(command, env)
        assert done.returncode == 0, f"{command}\n{done.stdout}{done.stderr}"
        return done.stdout

    commands = steps()
    assert "`--runner local`" in SKILL
    names = [" ".join(command.split()[:2]) for command in commands]
    assert names == [
        "agentctl init",
        "agentctl prepare",
        "relay-controller prove",
        "relay-controller prove",
        "relay-controller vet",
        "agentctl scope",
        "agentctl estimate",
        "agentctl prepare",
        "agentctl review",
    ]
    outputs = []
    for command in commands:
        if command == commands[2]:
            docker = run_apart(command, env | {"DOCKER_HOST": f"unix://{work}/no-docker.sock"})
            assert docker.returncode == 4
            assert "start Docker, or pass --runner local" in docker.stderr
        outputs.append(run(command + (" --runner local" if "prove" in command else "")))
    made = RunManifest.model_validate(load_yaml((work / "handoff" / "run.yaml").read_text()))
    assert made.execution.escalation is not None
    assert made.execution.escalation.to == "standard-code@1"
    assert made.budget.escalation_model_usd == Decimal("6.00")
    screen = " ".join(outputs[-1].split())
    moves = "tasks parser, cli on the small tier may move to the standard tier"
    assert screen.count(moves) == 2
    assert "adds at most $6.00 (the escalation pool), included in the $10.40 ceiling" in screen
    assert "ready  content sha256" in outputs[1]
    assert "every check fails as a check" in outputs[2]
    assert "no check that covers it" not in outputs[4]
    assert "covers no requirement" not in outputs[4]
    assert "attachments/estimate.json" in outputs[6]
    assert "No estimate was made" not in outputs[-1]
    assert "no history" in outputs[-1]
    submit = outputs[-1].rstrip().splitlines()[-1].strip()
    assert submit.startswith("agentctl submit ")
    assert re.fullmatch(r"run [0-9a-f-]{36}  queued", run(submit).strip())


def test_the_commands_handed_to_the_owner_run_from_outside_the_checkout(tmp_path: Path) -> None:
    given = re.findall(r'`uv run --project "CHECKOUT" ([^`]+)`', SKILL)
    assert [" ".join(command.split()[:2]) for command in given] == [
        "relay-worker run",
        "agentctl status",
        "agentctl publish",
    ]
    for command in given:
        words = command.replace("AMOUNT", "5").split()
        done = subprocess.run(
            ["uv", "run", "--project", str(ROOT), *words, "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, f"{command}\n{done.stderr}"


FOLDER = ROOT / "skills" / "handoff"
SIDE_FILES = sorted(p.name for p in FOLDER.glob("*.md") if p.name != "SKILL.md")
TABLE = re.findall(r"^\| `([^`]+)` \|", SKILL, re.M)
STEPS = {
    int(text.split(".")[0]): text
    for text in re.split(
        r"\n(?=\d+\. )", SKILL.split("\nSteps:\n")[1].split("\nSpec shape:\n")[0].strip()
    )
}
POINTERS = [
    (1, "source.md"),
    (1, "problems.md"),
    (3, "large.md"),
    (3, "lean.md"),
    (5, "checks.md"),
    (5, "bugfix.md"),
    (5, "refactor.md"),
    (5, "change.md"),
    (8, "problems.md"),
    (12, "problems.md"),
]


def test_every_side_file_is_in_the_table_and_the_steps_that_need_it() -> None:
    assert sorted(TABLE) == SIDE_FILES == sorted({name for _, name in POINTERS})
    for step, name in POINTERS:
        assert re.search(rf"\b[Rr]ead {re.escape(name)}", STEPS[step]), f"step {step}: {name}"
    for name in re.findall(r"\b[a-z]+\.md\b", SKILL):
        assert name in {"SKILL.md", "brief.md", "preflight.md", *SIDE_FILES}, name


def test_no_side_file_names_another() -> None:
    names = ["SKILL.md", *SIDE_FILES]
    for name in SIDE_FILES:
        text = (FOLDER / name).read_text()
        assert [other for other in names if other in text] == []
        assert {int(step) for step in re.findall(r"\bstep (\d+)", text)} <= set(STEPS)


RULES = [
    "If RELAY is empty, stop and ask the owner where relay is.",
    "Refuse, and say why in one sentence, when:",
    "has no check that can fail today",
    "uncommitted work the owner has not agreed to commit",
    "for credentials: `grep -nEi",
    "Never open `.dev.vars`, `~/.relay/env`",
    "Never put the spec, brief, held-out files or handoff inside the repo.",
    "Always pass `--repo`",
    "Do not paste the held-out tests.",
    "Only then pass `--runner local` to both commands",
    "Do not pass `--allow-unproven` on your own. Only the owner can ask",
    "a bare `--chosen-by owner` claims every task",
    "Do not set `budget_usd` unless the owner names an amount.",
    "Do not add numbers yourself.",
    "with `escalate_to: standard` in the spec unless the owner asks for `top` or for none",
    "Leave the line out when the owner said no",
    "Get a yes that names the amount before you run it.",
    "`--approve-ceiling AMOUNT` equal to the ceiling",
    "the owner's yes must name that amount",
    "Paste the whole output into your reply, unedited, and never summarise it in its place.",
    "Submit only after an explicit yes to that screen.",
    "go back to step 11 and show the new screen",
    "Run the submit command exactly as the last line of the screen printed it. Add no flag it did not print, and no `--store` or `RELAY_*` setting.",
    "Then stop. Do not start a worker, run the controller, or poll.",
    "Exit 0 means nothing is left to settle.",
    "Any other exit means read problems.md",
]


@pytest.mark.parametrize("rule", RULES)
def test_the_rules_stay_in_the_skill(rule: str) -> None:
    assert rule in SKILL
