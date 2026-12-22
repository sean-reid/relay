from pathlib import Path

import pytest

from relay_controller.scripted import WorkerCrashError
from relay_controller.worker import Reviewer
from relay_domain.review import ReviewVerdict
from relay_worker import SdkWorker
from relay_worker.agent_files import _review
from relay_worker.models import review_schema
from relay_worker.run import _MonthWatch

GOOD = (
    '{"verdict": "reject", "findings": '
    '[{"file": "a.py", "line": 3, "end_line": 5, "problem": "It drops the last row."}]}'
)


def write(path: Path, text: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "result.json").write_text(text, encoding="utf-8")
    return path


def test_a_verdict_the_agent_wrote_is_read_with_its_findings(tmp_path: Path) -> None:
    found = _review(write(tmp_path, GOOD))
    assert found.verdict == "reject"
    assert (found.findings[0].file, found.findings[0].line, found.findings[0].end_line) == (
        "a.py",
        3,
        5,
    )


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"verdict": "maybe"}',
        '{"verdict": "reject"}',
        '{"verdict": "approve", "findings": [{"file": "a", "line": 1, "problem": "x"}]}',
        '{"verdict": "approve", "note": "fine"}',
    ],
)
def test_anything_else_is_a_crash_of_the_review_and_never_an_approval(
    tmp_path: Path, text: str
) -> None:
    with pytest.raises(WorkerCrashError, match="the agent's verdict is invalid"):
        _review(write(tmp_path, text))


def test_the_agent_is_shown_the_verdict_schema() -> None:
    assert set(review_schema()["properties"]) == {"verdict", "findings"}
    assert ReviewVerdict.model_validate({"verdict": "approve"}).approved


def test_the_month_watch_reviews_only_when_the_worker_it_wraps_does() -> None:
    assert isinstance(SdkWorker, type)
    assert hasattr(SdkWorker, "review")

    class Plain:
        def work(self, assignment: object) -> object:
            return assignment

    assert not isinstance(_MonthWatch(Plain(), []), Reviewer)  # type: ignore[arg-type]
