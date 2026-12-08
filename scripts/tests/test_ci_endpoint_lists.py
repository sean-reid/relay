import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SUPPORT = ROOT / "scripts" / "tests" / "support"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
TESTPATHS = PYPROJECT["tool"]["pytest"]["ini_options"]["testpaths"]
ENDPOINTS = {"RELAY_DYNAMODB_ENDPOINT": "dynamodb_endpoint", "RELAY_S3_ENDPOINT": "s3_endpoint"}
UV_VALUE_OPTIONS = {"--group", "--with", "--package", "-p", "--extra", "--python", "--project"}
PYTEST_VALUE_OPTIONS = {
    "-p",
    "-c",
    "-o",
    "-n",
    "--maxfail",
    "--rootdir",
    "--durations",
    "--tb",
    "--shard",
    "--shard-record",
}
IGNORE_LOOP = re.compile(r'\$\(for path in \$IGNORE; do echo "--ignore=\$path"; done\)')
UNRUN = {
    "RELAY_DYNAMODB_ENDPOINT": {
        "packages/api/tests/test_cap.py::test_finalize_at_the_cap_finishes_inside_the_bound"
    }
}
ONLY_WHEN = re.compile(r"matrix\.(\w+) == '([^']*)'")


@dataclass
class Step:
    where: str
    env: set[str]
    paths: list[str] = field(default_factory=list)
    ignores: list[str] = field(default_factory=list)
    deselects: list[str] = field(default_factory=list)
    marker: str = ""


def collect(args: list[str], cwd: Path, report: Path) -> dict[str, Any]:
    path = os.pathsep.join(filter(None, [str(SUPPORT), os.environ.get("PYTHONPATH", "")]))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "fixture_report", *args],
        cwd=cwd,
        env={**os.environ, "FIXTURE_REPORT": str(report), "PYTHONPATH": path},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    found: dict[str, Any] = json.loads(report.read_text("utf-8"))
    return found


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return collect([], ROOT, tmp_path_factory.mktemp("report") / "report.json")


def cannot_reach_an_endpoint(file: str) -> bool:
    """A module that skips without the optional agent SDK, and names no cloud fixture."""
    text = (ROOT / file).read_text("utf-8")
    cloud = r"\b(dynamo\w*|s3\w*|cloud\w*|evidence_s3|evidence_bucket|table|backend)\b"
    return 'importorskip("claude_agent_sdk")' in text and not re.search(cloud, text)


def selects(marker: str, marks: set[str]) -> bool:
    class Names(dict[str, bool]):
        def __missing__(self, name: str) -> bool:
            return name in marks

    return not marker or bool(eval(marker, {"__builtins__": {}}, Names()))


def pytest_args(tokens: list[str]) -> list[str] | None:
    """The arguments after pytest, or None when the command does not run pytest."""
    tokens = [t for t in tokens if not re.fullmatch(r"\w+=\S*", t)]
    if tokens[:2] == ["uv", "run"]:
        tokens = tokens[2:]
        while tokens and tokens[0].startswith("-"):
            tokens = tokens[2:] if tokens[0] in UV_VALUE_OPTIONS else tokens[1:]
    if tokens[:1] in (["pytest"], ["python"], ["python3"]):
        rest = tokens[1:]
        if tokens[0] == "pytest":
            return rest
        if rest[:2] == ["-m", "pytest"]:
            return rest[2:]
    return None


def commands(run: str) -> list[list[str]]:
    text = run.replace("\\\n", " ").replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    found: list[list[str]] = [[]]
    for token in lexer:
        if set(token) <= set(";&|"):
            found.append([])
        else:
            found[-1].append(token)
    return [command for command in found if command]


def step_for(args: list[str], where: str, env: set[str]) -> Step:
    step = Step(where, env)
    rest = iter(args)
    for arg in rest:
        if arg == "-m":
            step.marker = next(rest)
        elif arg in ("--ignore", "--deselect"):
            (step.ignores if arg == "--ignore" else step.deselects).append(next(rest))
        elif arg.startswith(("--ignore=", "--deselect=")):
            name, value = arg.split("=", 1)
            (step.ignores if name == "--ignore" else step.deselects).append(value)
        elif arg == "-k":
            raise AssertionError(f"{where} selects with -k, which this check cannot read")
        elif arg in PYTEST_VALUE_OPTIONS:
            next(rest)
        elif not arg.startswith("-"):
            assert (ROOT / arg.split("::")[0]).exists(), f"{where} names {arg}, which is missing"
            step.paths.append(arg)
    step.paths = step.paths or TESTPATHS
    return step


def rows_of(job: dict[str, Any]) -> list[dict[str, str]]:
    matrix = job.get("strategy", {}).get("matrix", {})
    include: list[dict[str, str]] = (
        matrix.get("include", [{}]) if isinstance(matrix, dict) else [{}]
    )
    return include


def workflow_steps() -> list[Step]:
    """Every pytest command in every workflow, one per matrix row."""
    found: list[Step] = []
    for workflow_file in sorted(WORKFLOWS.glob("*.yml")):
        workflow: dict[str, Any] = yaml.safe_load(workflow_file.read_text("utf-8"))
        for name, job in workflow["jobs"].items():
            for row in rows_of(job):
                for step in job.get("steps", []):
                    if (only := ONLY_WHEN.search(step.get("if", ""))) and row.get(only[1]) != only[
                        2
                    ]:
                        continue
                    found.extend(
                        commands_of(step, workflow, job, row, f"{workflow_file.name}:{name}")
                    )
    return found


def commands_of(
    step: dict[str, Any],
    workflow: dict[str, Any],
    job: dict[str, Any],
    row: dict[str, str],
    where: str,
) -> list[Step]:
    def fill(text: str) -> str:
        return re.sub(r"\$\{\{ matrix\.(\w+) \}\}", lambda m: row.get(m[1], m[0]), text)

    env = {**workflow.get("env", {}), **job.get("env", {}), **step.get("env", {})}
    run = fill(step.get("run", ""))
    run = IGNORE_LOOP.sub(
        lambda _: " ".join(f"--ignore={p}" for p in fill(str(env.get("IGNORE", ""))).split()), run
    )
    label = f"{where} {step.get('name') or run.strip()[:60]!r}"
    found = []
    for tokens in commands(run) if "pytest" in run else []:
        args = pytest_args(tokens)
        if args is not None:
            found.append(step_for(args, label, set(env)))
        elif any(t == "pytest" or t.endswith("/pytest") for t in tokens):
            assert not env.keys() & ENDPOINTS.keys(), f"{label} runs pytest in a form not read"
    return found


def covered(row: dict[str, Any], steps: list[Step]) -> bool:
    node: str = row["nodeid"]
    file: str = row["file"]

    def under(path: str) -> bool:
        if "::" in path:
            return node == path or node.startswith((path + "::", path + "["))
        return file == path or file.startswith(path.rstrip("/") + "/")

    return any(
        any(under(p) for p in step.paths)
        and not any(under(p) for p in [*step.ignores, *step.deselects])
        and selects(step.marker, set(row["marks"]))
        for step in steps
    )


@pytest.mark.parametrize(("variable", "fixture"), list(ENDPOINTS.items()))
def test_every_test_that_needs_an_endpoint_runs_in_a_step_that_sets_it(
    variable: str, fixture: str, suite: dict[str, Any]
) -> None:
    assert [f for f in suite["skipped"] if not cannot_reach_an_endpoint(f)] == [], (
        "test files that could not be collected here"
    )
    assert suite["untraced"] == [], "getfixturevalue calls whose argument cannot be read"
    steps = [step for step in workflow_steps() if variable in step.env]
    assert steps
    needing = [row for row in suite["rows"] if fixture in row["needs"]]
    assert needing
    missing = {row["nodeid"] for row in needing if not covered(row, steps)}
    assert sorted(missing - UNRUN.get(variable, set())) == []
    assert missing >= UNRUN.get(variable, set()), "a listed gap now runs; remove it from UNRUN"


def test_no_cloud_test_needs_an_endpoint(suite: dict[str, Any]) -> None:
    needing = [row["nodeid"] for row in suite["rows"] if row["file"].startswith("packages/cloud/")]
    assert needing
    assert [
        row for row in suite["rows"] if row["file"].startswith("packages/cloud/") and row["needs"]
    ] == []


def test_lazy_fixtures_are_followed_to_the_endpoint(suite: dict[str, Any]) -> None:
    files = {row["file"] for row in suite["rows"] if "dynamodb_endpoint" in row["needs"]}
    assert {
        "packages/controller/tests/test_questions.py",
        "packages/controller/tests/test_questions_boundary.py",
        "packages/worker/tests/test_idle_record.py",
        "packages/store/tests/test_record_contract.py",
    } <= files


LAZY_TREE = {
    "conftest.py": """
import pytest

@pytest.fixture
def dynamodb_endpoint(): return "x"

@pytest.fixture
def s3_endpoint(): return "y"

@pytest.fixture
def deep(request): return request.getfixturevalue("dynamodb_endpoint")

@pytest.fixture
def middle(request): return request.getfixturevalue("deep")

@pytest.fixture(params=["s3_endpoint", "deep"])
def either(request): return request.getfixturevalue(request.param)

@pytest.fixture
def guess(request):
    name = "".join(["dynamodb", "_endpoint"])
    return request.getfixturevalue(name)
""",
    "test_two_levels.py": "def test_a(middle): ...\n",
    "test_in_body.py": 'def test_b(request): request.getfixturevalue("middle")\n',
    "test_params.py": "def test_c(either): ...\n",
    "test_none.py": "def test_d(): ...\n",
}


def test_the_plugin_follows_lazy_fixtures_and_reports_the_ones_it_cannot(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    for name, text in LAZY_TREE.items():
        (tree / name).write_text(text)
    (tree / "test_absent.py").write_text('import pytest\npytest.importorskip("no_such_module")\n')
    (tree / "test_guess.py").write_text("def test_e(guess): ...\n")
    report = collect([str(tree)], tree, tmp_path / "report.json")
    needs = {row["nodeid"].split("::")[0]: set(row["needs"]) for row in report["rows"]}
    assert needs["test_two_levels.py"] == {"dynamodb_endpoint"}
    assert needs["test_in_body.py"] == {"dynamodb_endpoint"}
    assert needs["test_params.py"] == {"dynamodb_endpoint", "s3_endpoint"}
    assert needs["test_none.py"] == set()
    assert report["skipped"] == ["test_absent.py"]
    assert not cannot_reach_an_endpoint("packages/api/tests/test_bearer.py")
    assert len(report["untraced"]) == 1
    assert report["untraced"][0].split(":")[0].endswith("conftest.py")


@pytest.mark.parametrize(
    ("marker", "marks", "expected"),
    [
        ("", set(), True),
        ("docker", {"docker"}, True),
        ("docker", set(), False),
        ("not docker", {"docker"}, False),
        ("docker or lean_image", {"lean_image"}, True),
    ],
)
def test_marker_expressions(marker: str, marks: set[str], expected: bool) -> None:
    assert selects(marker, marks) is expected


def test_commands_are_read_in_every_form() -> None:
    forms = {
        "uv run pytest -q a": ["a"],
        "uv run --group agent pytest a": ["a"],
        "A=1 uv run python -m pytest a": ["a"],
        "pytest a": ["a"],
        "cd x && uv run pytest a\nuv run pytest b": ["a", "b"],
    }
    for run, expected in forms.items():
        found = [args[-1] for tokens in commands(run) if (args := pytest_args(tokens)) is not None]
        assert found == expected, run
    assert pytest_args(["npm", "test"]) is None


def test_the_container_shards_are_expanded_from_the_matrix() -> None:
    steps = [step for step in workflow_steps() if "container" in step.where]
    assert any("packages/worker" in step.paths and step.ignores for step in steps)
    assert any(step.marker == "docker" and step.deselects for step in steps)
