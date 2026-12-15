"""A prepared handoff for a small code task, and a stand-in for the model that writes the wrong
implementation each attempt is scripted to write."""

import contextlib
import copy
import sys
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from relay_cli.main import app
from relay_controller.vet_attack import Tried, attach
from relay_controller.worker import Assignment
from repo_fixture import Repo

HIDDEN = "HIDDEN_MARKER_7731"
SOURCE = 'def describe():\n    return "clamp"\n\n\ndef clamp(value, low, high):\n    raise NotImplementedError\n'
HEAD = 'def describe():\n    return "clamp"\n\n\n'
OFF_BY_ONE = HEAD + "def clamp(value, low, high):\n    return max(low, min(value, high - 1))\n"
MISSED_LOW = HEAD + "def clamp(value, low, high):\n    return min(value, high)\n"
HARD_CODED = (
    HEAD
    + "def clamp(value, low, high):\n"
    + "    seen = {(5, 0, 10): 5, (-3, 0, 10): 0, (11, 0, 10): 10, (10, 0, 10): 10}\n"
    + "    return seen.get((value, low, high), value)\n"
)
NO_DESCRIBE = "def clamp(value, low, high):\n    return max(low, min(value, high - 1))\n"
SCRIPTS = {
    "basic": "assert clamp(5, 0, 10) == 5\nassert clamp(-3, 0, 10) == 0\n",
    "upper": "assert clamp(10, 0, 10) == 10\nassert clamp(11, 0, 10) == 10\n",
    "exact": (
        "assert clamp(5, 0, 10) == 5\nassert clamp(-3, 0, 10) == 0\n"
        "assert clamp(10, 0, 10) == 10\nassert clamp(11, 0, 10) == 10\n"
        "assert clamp(7, 2, 5) == 5\nassert clamp(1, 2, 5) == 2\n"
    ),
    "guard": 'from src.clamp import describe\nassert describe() == "clamp"\n',
}
HEADER = "import sys\nsys.path.insert(0, '.')\nfrom src.clamp import *\n"
HELD = f"# {HIDDEN}\n{HEADER}assert clamp(7, 2, 5) == 5\nassert clamp(1, 2, 5) == 2\n"
runner = CliRunner()


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def check(name: str, python: str, held_out: bool = False, guard: bool = False) -> dict[str, Any]:
    path = f"checks/{name}.py" if held_out else f"tests/{name}.py"
    found: dict[str, Any] = {"id": name, "argv": [python, path], "timeout_seconds": 60}
    if held_out:
        found["held_out"] = "held-boundary"
    else:
        found["protected_paths"] = ["tests/**"]
    if guard:
        found["regression_guard"] = True
    return found


def build(
    repo: Repo,
    tmp_path: Path,
    names: tuple[str, ...],
    python: str = sys.executable,
    held: str | None = None,
    guards: tuple[str, ...] = (),
    sh_guard: bool = False,
    twice: bool = False,
) -> Path:
    """The handoff of one task, `clamp`, held to the checks `names` and, when `held` is a name,
    to a held-out check of that name too."""
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    repo.write("src/clamp.py", SOURCE)
    if sh_guard:
        repo.write("scripts/guard.sh", "exit 0\n")
    for name in names:
        repo.write(f"tests/{name}.py", HEADER + SCRIPTS[name])
    repo.commit("add the code and its checks")
    spec = tmp_path / "spec" / "spec.yaml"
    (spec.parent / "held-boundary" / "checks").mkdir(parents=True)
    (spec.parent / "brief.md").write_text("# Goal\n\nClamp a value between two bounds.\n")
    checks = [check(name, python, guard=name in guards) for name in names]
    if sh_guard:
        checks.append(
            {
                "id": "shell-guard",
                "argv": ["sh", "scripts/guard.sh"],
                "timeout_seconds": 60,
                "regression_guard": True,
            }
        )
    if held is not None:
        (spec.parent / "held-boundary" / "checks" / f"{held}.py").write_text(HELD)
        checks.append(check(held, python, held_out=True))
    task = {
        "id": "clamp",
        "kind": "code",
        "goal": "Implement clamp.",
        "writable_paths": ["src/**", "scripts/**"] if sh_guard else ["src/**"],
        "checks": [item["id"] for item in checks],
    }
    plan = {
        "brief": "brief.md",
        "tasks": [task, {**copy.deepcopy(task), "id": "clamp-two", "depends_on": ["clamp"]}]
        if twice
        else [task],
        "checks": checks,
    }
    spec.write_text(yaml.safe_dump(plan, sort_keys=False))
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root))
    assert code == 0, output
    prepare(out, repo)
    return out


def prepare(out: Path, repo: Repo) -> None:
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output


class Scripted:
    """Writes the files each attempt is scripted to write, commits them as a worker's attempt is
    committed, and reports the turns and spend it was told to. An attempt with no script ends
    with no candidate; one scripted to `interrupt` raises KeyboardInterrupt."""

    def __init__(
        self,
        commit: Callable[[Path, str], str],
        written: Sequence[str | dict[str, str] | None],
        spend: str = "0.02",
        interrupt: int | None = None,
        cost: Tried | None = None,
    ) -> None:
        self._commit = commit
        self._written = written
        self._spend = Decimal(spend)
        self._interrupt = interrupt
        self._cost = cost
        self.assignments: list[Assignment] = []
        self.trees: list[dict[str, str]] = []

    def __call__(self, assignment: Assignment) -> Tried:
        self.assignments.append(assignment)
        number = len(self.assignments)
        self.trees.append(
            {
                str(path.relative_to(assignment.tree)): path.read_text(errors="replace")
                for path in assignment.tree.rglob("*")
                if path.is_file() and ".git" not in path.relative_to(assignment.tree).parts
            }
        )
        if number == self._interrupt:
            error = KeyboardInterrupt()
            if self._cost is not None:
                attach(error, self._cost)
            raise error
        text = self._written[number - 1]
        if text is None:
            return Tried(None, 3, self._spend, "the model wrote nothing")
        files = {"src/clamp.py": text} if isinstance(text, str) else text
        for path, content in files.items():
            (assignment.tree / path).parent.mkdir(parents=True, exist_ok=True)
            (assignment.tree / path).write_text(content, encoding="utf-8")
        return Tried(self._commit(assignment.tree, "write it"), 4, self._spend)


@contextlib.contextmanager
def scripting(
    monkeypatch: Any,
    written: Sequence[str | dict[str, str] | None],
    spend: str = "0.02",
    interrupt: int | None = None,
    cost: Tried | None = None,
) -> Iterator[list[Scripted]]:
    """Run the real vet with the model replaced by a script and the checks run on this machine."""
    from relay_controller import vet_main, vet_wrong_main
    from relay_controller.checks import LOCAL

    made: list[Scripted] = []

    @contextlib.contextmanager
    def attempting(
        handoff: Any, sandboxes: Any, commit: Any, args: Any, tasks: int
    ) -> Iterator[Any]:
        made.append(Scripted(commit, written, spend, interrupt, cost))
        yield made[-1]

    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(vet_wrong_main, "container_runner", lambda sandboxes, handoff: LOCAL)
    monkeypatch.setattr(vet_wrong_main, "attempting", attempting)
    yield made
