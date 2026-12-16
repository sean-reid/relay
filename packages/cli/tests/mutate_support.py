"""A prepared handoff for a small code task, a reference solution for it, and a stand-in for the
model that proposes the mutations. The checks that run on each mutation are real."""

import contextlib
import json
import sys
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from vet_wrong_support import HEADER, HIDDEN, agentctl, prepare

from relay_controller.mutate_prompt import Reply
from repo_fixture import Repo

BRIEF = """# Goal

Clamp a value between two bounds.

The result never goes below the lower bound.
The result never exceeds   the upper bound.
Return the value itself when it lies between the bounds.
"""
STUB = 'def describe():\n    return "clamp"\n\n\ndef clamp(value, low, high):\n    raise NotImplementedError\n'
REFERENCE = (
    'def describe():\n    return "clamp"\n\n\n'
    "def clamp(value, low, high):\n    return max(low, min(value, high))\n"
)
BODY = "    return max(low, min(value, high))\n"
TESTS = {
    "basic": "def test_a_value_below_the_bounds_is_raised():\n    assert clamp(5, 0, 10) == 5\n    assert clamp(-3, 0, 10) == 0\n",
    "upper": "def test_a_value_above_the_bounds_is_lowered():\n    assert clamp(10, 0, 10) == 10\n    assert clamp(11, 0, 10) == 10\n",
}
FORMAT_CHECK = (
    "import pathlib, sys\n"
    "bad = [p for p in pathlib.Path('src').glob('*.py')"
    " if any(line != line.rstrip() for line in p.read_text().splitlines())]\n"
    "sys.exit(1 if bad else 0)\n"
)
LINT = (
    "import pathlib, sys\n"
    "text = pathlib.Path('src/clamp.py').read_text()\n"
    "sys.exit(1 if 'NotImplementedError' in text else 0)\n"
)
HELD_TEST = f"# {HIDDEN}\n{HEADER}assert clamp(7, 2, 5) == 5\nassert clamp(1, 2, 5) == 2\n"
UPPER_RULE = "The result never exceeds the upper bound."
LOWER_RULE = "The result never goes below the lower bound."
ABOVE = "return max(low, min(value, high + 1))"


def edit(old: str, new: str, rule: str = UPPER_RULE, file: str = "src/clamp.py") -> dict[str, str]:
    return {"file": file, "old": old, "new": new, "rule": rule}


UPPER = edit("min(value, high))", "min(value, high + 1))")
LOWER = edit("max(low, min", "max(low - 1, min", LOWER_RULE)
LINTED = edit(BODY, BODY + "    # NotImplementedError\n", LOWER_RULE)
SPACING = edit(
    BODY, BODY.rstrip("\n") + "   \n", "Return the value itself when it lies between the bounds."
)
NO_BUILD = edit(BODY, "    return max(low, min(value, high)\n", LOWER_RULE)
HANGS = edit(BODY, "    while True:\n        pass\n", LOWER_RULE)


def pytest_check(name: str, python: str) -> dict[str, Any]:
    return {
        "id": name,
        "argv": [python, "-m", "pytest", "-q", f"tests/test_{name}.py"],
        "timeout_seconds": 60,
        "protected_paths": ["tests/**"],
    }


def build(
    repo: Repo,
    tmp_path: Path,
    names: tuple[str, ...],
    python: str = sys.executable,
    held: bool = False,
    formatted: bool = False,
    lint: bool = False,
    brief: str = BRIEF,
    reference: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """The handoff of one task, `clamp`, held to the pytest checks `names`, a format check when
    `formatted` and a held-out check when `held`; and a reference directory beside it."""
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    repo.write("src/clamp.py", STUB)
    repo.write("tests/__init__.py", "")
    repo.write("scripts/format_check.py", FORMAT_CHECK)
    repo.write("scripts/lint.py", LINT)
    for name in names:
        repo.write(f"tests/test_{name}.py", HEADER + TESTS[name])
    repo.commit("add the code and its checks")
    spec = tmp_path / "spec" / "spec.yaml"
    (spec.parent / "held-boundary" / "checks").mkdir(parents=True)
    (spec.parent / "brief.md").write_text(brief)
    checks = [pytest_check(name, python) for name in names]
    if formatted:
        checks.append(
            {"id": "fmt", "argv": [python, "scripts/format_check.py"], "timeout_seconds": 60}
        )
    if lint:
        checks.append({"id": "lint", "argv": [python, "scripts/lint.py"], "timeout_seconds": 60})
    if held:
        (spec.parent / "held-boundary" / "checks" / "boundary.py").write_text(HELD_TEST)
        checks.append(
            {
                "id": "boundary",
                "argv": [python, "checks/boundary.py"],
                "timeout_seconds": 60,
                "held_out": "held-boundary",
            }
        )
    task = {
        "id": "clamp",
        "kind": "code",
        "goal": "Implement clamp.",
        "writable_paths": ["src/**"],
        "checks": [item["id"] for item in checks],
    }
    spec.write_text(yaml.safe_dump({"brief": "brief.md", "tasks": [task], "checks": checks}))
    out = tmp_path / "handoff"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root))
    assert code == 0, output
    prepare(out, repo)
    root = tmp_path / "reference"
    for path, text in (reference or {"src/clamp.py": REFERENCE}).items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return out, root


class Proposing:
    """Answers each request with the next scripted reply, and keeps what it was asked. A reply
    that is an exception is raised; a list of edits is sent as the JSON the model would."""

    def __init__(self, replies: list[Any], spent: str = "0.10") -> None:
        self._replies = replies
        self._spent = Decimal(spent)
        self.asked: list[dict[str, Any]] = []

    def __call__(self, system: str, prompt: str, *, limit_usd: Decimal, seconds: float) -> Reply:
        self.asked.append(
            {"system": system, "prompt": prompt, "limit_usd": limit_usd, "seconds": seconds}
        )
        found = self._replies[len(self.asked) - 1]
        if isinstance(found, Exception):
            raise found
        text = found if isinstance(found, str) else json.dumps(found)
        return Reply(text, self._spent)


@contextlib.contextmanager
def proposing(
    monkeypatch: Any, *replies: Any, spent: str = "0.10", local: bool = True
) -> Iterator[Proposing]:
    """Run the real vet with the model replaced by a script, and the checks run on this machine
    unless `local` is false, when they run in the task's image."""
    from relay_controller import vet_main, vet_mutate_main
    from relay_controller.checks import LOCAL

    stand_in = Proposing(list(replies), spent)

    @contextlib.contextmanager
    def provided(args: Any) -> Iterator[Proposing]:
        yield stand_in

    if local:
        monkeypatch.setattr(vet_main, "available", lambda: True)
        monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: object())
        monkeypatch.setattr(vet_mutate_main, "container_runner", lambda sandboxes, handoff: LOCAL)
    monkeypatch.setattr(vet_mutate_main, "_proposer", provided)
    yield stand_in
