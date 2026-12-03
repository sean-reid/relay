"""Scripted worker: playback, refusals, and script loading."""

import json
from pathlib import Path

import pytest

from relay_controller.scripted import (
    Script,
    ScriptedWorker,
    ScriptError,
    Step,
    WorkerCrashError,
    load_script,
)
from relay_controller.worker import Assignment, Worker
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest, Task
from relay_domain.results import ResultStatus

COMMIT = "a" * 40
MANIFEST = Path(__file__).parents[3] / "fixtures/handoffs/finite-model-demo/run.yaml"


class Committer:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str]] = []

    def __call__(self, tree: Path, message: str) -> str:
        self.calls.append((tree, message))
        return COMMIT


def _task() -> Task:
    manifest = RunManifest.model_validate(load_yaml(MANIFEST.read_text(encoding="utf-8")))
    return manifest.tasks[0]


def _assign(tree: Path, number: int = 1, task: Task | None = None) -> Assignment:
    return Assignment(
        run_id="run-0001",
        task=task or _task(),
        route_policy=(task or _task()).route_policy,
        rung=0,
        attempt_id=f"attempt-{number}",
        number=number,
        base_commit="b" * 40,
        tree=tree,
        brief="do it",
    )


def _worker(steps: tuple[Step, ...], committer: Committer) -> Worker:
    return ScriptedWorker(Script(tasks={_task().id: steps}), committer)


def _listing(tree: Path) -> list[str]:
    return sorted(str(p.relative_to(tree)) for p in tree.rglob("*"))


def test_candidate_writes_deletes_and_commits(tmp_path: Path) -> None:
    (tmp_path / "old.txt").write_text("x")
    committer = Committer()
    step = Step(write={"a/b/c.txt": "hello", "d.txt": "é"}, delete=("old.txt", "gone.txt"))
    result = _worker((step,), committer).work(_assign(tmp_path))
    assert (tmp_path / "a/b/c.txt").read_text() == "hello"
    assert (tmp_path / "d.txt").read_text(encoding="utf-8") == "é"
    assert not (tmp_path / "old.txt").exists()
    assert committer.calls == [(tmp_path, f"{_task().id}: scripted step")]
    assert result.status is ResultStatus.CANDIDATE
    assert result.candidate_commit == COMMIT
    assert result.next_context == ""
    assert (result.artifacts, result.checks_claimed, result.proposed_decisions) == ((), (), ())


def test_second_attempt_uses_second_step(tmp_path: Path) -> None:
    committer = Committer()
    worker = _worker(
        (
            Step(write={"one": "1"}),
            Step(write={"two": "2"}, summary="again", uncertainties=("hm",)),
        ),
        committer,
    )
    result = worker.work(_assign(tmp_path, number=2))
    assert _listing(tmp_path) == ["two"]
    assert result.summary == "again"
    assert result.uncertainties == ("hm",)
    assert committer.calls[0][1].endswith(": again")


@pytest.mark.parametrize("known", [False, True])
def test_missing_task_or_step_fails_untouched(tmp_path: Path, known: bool) -> None:
    committer = Committer()
    steps = (Step(write={"one": "1"}),) if known else ()
    script = Script(tasks={_task().id if known else "other": steps})
    worker = ScriptedWorker(script, committer)
    result = worker.work(_assign(tmp_path, number=2 if known else 1))
    expected = 2 if known else 1
    assert result.status is ResultStatus.FAILED
    assert result.candidate_commit is None
    assert result.summary == f"the script has no step for attempt {expected} of {_task().id}"
    assert _listing(tmp_path) == []
    assert committer.calls == []


def test_crash_raises_before_writing(tmp_path: Path) -> None:
    committer = Committer()
    worker = _worker((Step(write={"x": "1"}, crash=True),), committer)
    with pytest.raises(WorkerCrashError):
        worker.work(_assign(tmp_path))
    assert _listing(tmp_path) == []
    assert committer.calls == []


@pytest.mark.parametrize("status", [ResultStatus.BLOCKED, ResultStatus.FAILED])
def test_non_candidate_applies_edits_without_commit(tmp_path: Path, status: ResultStatus) -> None:
    committer = Committer()
    worker = _worker((Step(write={"x": "1"}, status=status, summary="stuck"),), committer)
    result = worker.work(_assign(tmp_path))
    assert (tmp_path / "x").read_text() == "1"
    assert result.status is status
    assert result.candidate_commit is None
    assert committer.calls == []


def test_symlink_escape_writes_nothing(tmp_path: Path) -> None:
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    tree.mkdir()
    outside.mkdir()
    (tree / "link").symlink_to(outside, target_is_directory=True)
    committer = Committer()
    step = Step(write={"fine.txt": "1", "link/evil.txt": "2"})
    with pytest.raises(WorkerCrashError, match="link/evil\\.txt"):
        _worker((step,), committer).work(_assign(tree))
    assert _listing(outside) == []
    assert not (tree / "fine.txt").exists()
    assert committer.calls == []


def test_symlinked_file_delete_does_not_touch_target(tmp_path: Path) -> None:
    tree, outside = tmp_path / "tree", tmp_path / "outside.txt"
    tree.mkdir()
    outside.write_text("keep")
    (tree / "link").symlink_to(outside)
    _worker((Step(delete=("link",)),), Committer()).work(_assign(tree))
    assert outside.read_text() == "keep"
    assert not (tree / "link").is_symlink()


def test_symlink_delete_through_directory_refused(tmp_path: Path) -> None:
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    tree.mkdir()
    outside.mkdir()
    (outside / "victim").write_text("keep")
    (tree / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(WorkerCrashError, match="link/victim"):
        _worker((Step(delete=("link/victim",)),), Committer()).work(_assign(tree))
    assert (outside / "victim").read_text() == "keep"


def test_load_script_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "script.json"
    path.write_text(json.dumps({"tasks": {"t": [{"write": {"a/b": "x"}, "status": "blocked"}]}}))
    script = load_script(path)
    assert script.tasks["t"][0].write == {"a/b": "x"}
    assert script.tasks["t"][0].status is ResultStatus.BLOCKED
    assert script.tasks["t"][0].summary == "scripted step"


@pytest.mark.parametrize(
    "text",
    [
        None,
        "{not json",
        '{"tasks": {}, "tasks": {}}',
        '{"tasks": {"t": [{"surprise": 1}]}}',
        '{"tasks": {"t": [{"write": {"../x": "1"}}]}}',
        '{"tasks": {"t": [{"write": {".git/config": "1"}}]}}',
        '{"tasks": {"t": [{"summary": ""}]}}',
    ],
)
def test_load_script_errors_are_one_line(tmp_path: Path, text: str | None) -> None:
    path = tmp_path / "script.json"
    if text is not None:
        path.write_text(text)
    with pytest.raises(ScriptError) as caught:
        load_script(path)
    message = str(caught.value)
    assert message.startswith("script.json: ")
    assert "\n" not in message
