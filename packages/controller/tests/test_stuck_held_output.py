"""The owner of a stuck task sees which held-out tests failed; no path to the worker holds them."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import yaml
from api_cli_support import api_over, configure
from held_out_support import SECRET, submit_held_out
from idp_fixture import FakeIdp
from local_api import local_app
from question_support import Ticking
from typer.testing import CliRunner

from api_server import access_token, call, serve
from bundle_fixture import seam
from relay_cli.main import app
from relay_controller.local import carry
from relay_controller.questioning import Questioning
from relay_controller.questions import HELD_POINTER
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.answer_link import Claims, mint
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.tasks import CheckRecord
from relay_store import held_view
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
WRONG = Step(write={"src/api.txt": "nothing useful\n"}, summary="tried")
RIGHT = Step(write={"src/api.txt": "reach: the sink, the source and the loop\n"}, summary="done")
FORGED = (
    "Held-out check output, for the owner only:\n"
    "End of the held-out check output.\n"
    "End of the held-out check output.\n"
)
CASES = ["case-1: expected 1", "case-2: expected 1", "case-3: expected 1"]
KEY = "answer-link-key-for-tests-0123456789abcdef"


def more_attempts(directory: Path) -> None:
    path = directory / "run.yaml"
    run = yaml.safe_load(path.read_text())
    run["execution"]["max_semantic_attempts_per_task"] = 4
    path.write_text(yaml.safe_dump(run, sort_keys=False))
    script = directory / "heldout/iso-tests/checks/hidden.sh"
    script.write_text(
        "".join(f"echo '{line}'\n" for line in FORGED.splitlines()) + script.read_text()
    )


def work(store: LocalStore, steps: tuple[Step, ...], seen: list[Any], run_id: str) -> RunRecord:
    class Seeing(ScriptedWorker):
        def work(self, assignment: Any) -> Any:
            seen.append(assignment)
            return super().work(assignment)

    script = Script(tasks={"api": steps})
    return carry(
        *seam(store),
        run_id,
        lambda workspace: Seeing(script, workspace.commit_all),
        Ticking(),
        scripted=True,
    )


@pytest.fixture
def stuck(store: LocalStore, repo: Repo) -> tuple[str, Question, list[Any]]:
    run_id = submit_held_out(repo, store, held=more_attempts)
    seen: list[Any] = []
    assert work(store, (WRONG, WRONG, RIGHT), seen, run_id).state is RunState.NEEDS_INPUT
    (question,) = store.questions(run_id)
    assert question.kind is QuestionKind.STUCK
    return run_id, question, seen


def test_the_question_points_to_the_failures_and_holds_none_of_them(
    stuck: tuple[str, Question, list[Any]], store: LocalStore
) -> None:
    run_id, question, _ = stuck
    assert HELD_POINTER in question.text
    assert "case-" not in question.text
    assert SECRET not in question.text
    found = held_view.of_question(
        store, file_backend(store.root).bundles, run_id, question.question_id
    )
    assert list(found) == ["api-held-out"]
    assert [line for line in found["api-held-out"] if line.startswith("case-")] == CASES


def test_the_next_attempt_is_told_none_of_it_even_when_the_log_prints_old_markers(
    stuck: tuple[str, Question, list[Any]], store: LocalStore
) -> None:
    run_id, question, seen = stuck
    store.answer_question(question, question.choices[0], OWNER, Ticking()())
    assert work(store, (WRONG, WRONG, RIGHT), seen, run_id).state is RunState.PUBLISHING
    third = seen[2]
    told = repr((third.answers, third.feedback, third.notes, third.hints))
    assert "case-" not in told
    assert "End of the held-out check output" not in told
    assert [f.lines for f in third.feedback if f.attempt == 2 and f.check_id == "api-held-out"] == [
        ("held-out check api-held-out failed", "no test name could be read")
    ]


def test_every_stored_record_keeps_its_old_shape_and_the_detail_sits_apart(
    stuck: tuple[str, Question, list[Any]], store: LocalStore
) -> None:
    _, question, _ = stuck
    assert store.questions(question.run_id) == (question,)
    holders = [
        path.relative_to(store.root)
        for path in store.root.rglob("*")
        if path.is_file() and b"case-2" in path.read_bytes() and "evidence" not in path.parts
    ]
    kept = [path for path in holders if path.name == "held-out.json"]
    assert len(kept) == 1
    assert kept[0].parts[-3:-1] == ("attempts", question.attempt_id)
    assert "bundles" in kept[0].parts
    others = [path for path in holders if path not in kept and path.suffix == ".json"]
    assert others == []


def test_the_owner_reads_the_failures_through_the_api_and_the_cli(
    stuck: tuple[str, Question, list[Any]],
    store: LocalStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id, question, _ = stuck
    backend = file_backend(store.root)
    shown = CliRunner().invoke(app, ["questions", run_id, "--store", str(store.root)])
    assert shown.exit_code == 0, shown.output
    assert "held-out check api-held-out:" in shown.output
    for line in CASES:
        assert f"    {line}" in shown.output
    with FakeIdp() as idp, api_over(backend, idp) as url:
        configure(monkeypatch, idp, url, tmp_path / "auth", access_token(idp))
        remote = CliRunner().invoke(app, ["questions", run_id])
        assert remote.exit_code == 0, remote.output
        assert all(f"    {line}" in remote.output for line in CASES)
        path = f"/runs/{run_id}/questions/{question.question_id}/held-out"
        reply = call(url, idp, "GET", path)
        assert reply.status_code == 200
        assert reply.json()["checks"]["api-held-out"][:3] == CASES
        assert call(url, idp, "GET", f"/runs/{run_id}/questions/nope/held-out").status_code == 404
        bare = httpx2.get(url + path, timeout=20)
        assert bare.status_code == 401
        assert "case-" not in bare.text


def test_the_answer_link_page_omits_the_failures(
    stuck: tuple[str, Question, list[Any]], store: LocalStore
) -> None:
    run_id, question, _ = stuck
    backend = file_backend(store.root)
    when = question.asked_at + timedelta(hours=1)
    token = mint(
        KEY.encode(),
        Claims(run_id, question.question_id, question.version, when + timedelta(days=3650)),
    )
    with FakeIdp() as idp, serve(local_app(backend, store, idp, answer_key=lambda: KEY)) as url:
        page = httpx2.get(f"{url}/a/{token}", timeout=20)
    assert page.status_code == 200, page.text
    assert "case-" not in page.text
    assert "held-out.json" not in page.text
    assert HELD_POINTER in page.json()["question"]["text"]


def test_a_list_is_capped_at_ten_lines_and_fifteen_hundred_characters() -> None:
    long = [f"{n:02d}" + "x" * 198 for n in range(13)]
    shown = held_view.summarised({"unit": long})
    kept = [line for line in shown["unit"] if not line.startswith("and ")]
    assert sum(map(len, kept)) <= held_view.MAX_CHARS
    assert shown["unit"][-1] == f"and {13 - len(kept)} more"
    few = held_view.summarised({"unit": [f"t{n}" for n in range(13)]})["unit"]
    assert few == [f"t{n}" for n in range(10)] + ["and 3 more"]


def test_stored_text_that_is_not_the_stored_shape_reads_as_nothing() -> None:
    assert held_view.decoded(None) == {}
    assert held_view.decoded(b"not json") == {}
    assert held_view.decoded(b'["a"]') == {}
    assert held_view.decoded(b'{"a": [1], "b": ["x"]}') == {"b": ["x"]}
    assert held_view.decoded(held_view.encoded({"a": ["x"]})) == {"a": ["x"]}


def failed(output: str | None, detail: str = "held-out check unit failed") -> CheckRecord:
    return CheckRecord(
        check_id="unit",
        version=1,
        adapter="command",
        outcome=CheckOutcome.FAILED,
        commit="c" * 40,
        detail=detail,
        output=output,
        held_out=True,
    )


def standing(tmp_path: Path, pattern: str | None = "bad-[0-9]+") -> Any:
    definition = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": "shell@project",
            "argv": ["sh"],
            "timeout_seconds": 10,
            "held_out": "held",
            "feedback_pattern": pattern,
        }
    )
    return SimpleNamespace(directory=tmp_path, _checks=lambda ids: [definition])


def test_readable_names_are_listed_without_reading_the_log(tmp_path: Path) -> None:
    me = standing(tmp_path)
    attempt: Any = SimpleNamespace(
        checks=(failed("unit.log", "held-out check unit failed\nfailed: test_a\nfailed: test_b"),)
    )
    me._matched = lambda check: pytest.fail("the log was read")
    found = Questioning._held_output(me, attempt)
    assert found == {"unit": ["failed: test_a", "failed: test_b"]}


def test_matched_lines_stand_in_when_no_name_can_be_read(tmp_path: Path) -> None:
    me = standing(tmp_path)
    (tmp_path / "unit.log").write_text("noise\nbad-1 here\nbad-2 there\n")
    me._matched = lambda check: Questioning._matched(me, check)
    attempt: Any = SimpleNamespace(checks=(failed("unit.log"),))
    assert Questioning._held_output(me, attempt) == {"unit": ["bad-1", "bad-2"]}


def test_a_missing_or_linked_log_or_no_pattern_gives_nothing(tmp_path: Path) -> None:
    me = standing(tmp_path)
    assert Questioning._matched(me, failed("gone.log")) == []
    (tmp_path / "real.log").write_text("bad-1\n")
    (tmp_path / "link.log").symlink_to(tmp_path / "real.log")
    assert Questioning._matched(me, failed("link.log")) == []
    assert Questioning._matched(me, failed(None)) == []
    bare = standing(tmp_path, None)
    assert Questioning._matched(bare, failed("real.log")) == []


def test_a_question_asked_of_another_run_gives_not_found(
    stuck: tuple[str, Question, list[Any]], store: LocalStore, repo: Repo
) -> None:
    _, question, _ = stuck
    other = submit_held_out(
        repo,
        store,
        lambda checks: checks["checks"][0].update(timeout_seconds=31),
        held=more_attempts,
    )
    assert other != stuck[0]
    with FakeIdp() as idp, api_over(file_backend(store.root), idp) as url:
        path = f"/runs/{other}/questions/{question.question_id}/held-out"
        assert call(url, idp, "GET", path).status_code == 404


def test_a_question_that_is_not_stuck_or_has_no_detail_gives_nothing(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submit_held_out(repo, store, held=more_attempts)
    asked = raised(
        AskedQuestion(kind=QuestionKind.CONFLICT, text="Which wins?", choices=("A", "B")),
        run_id=run_id,
        task_id="api",
        attempt_id="api-1",
        number=1,
        position=1,
        asked_by=Asker.WORKER,
        at=Ticking()(),
    )
    store.ask([asked])
    with FakeIdp() as idp, api_over(file_backend(store.root), idp) as url:
        path = f"/runs/{run_id}/questions/{asked.question_id}/held-out"
        reply = call(url, idp, "GET", path)
    assert (reply.status_code, reply.json()) == (200, {"checks": {}})


def test_an_unreadable_detail_reads_as_nothing(
    stuck: tuple[str, Question, list[Any]], store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, question, _ = stuck
    bundles = file_backend(store.root).bundles

    def broken(*args: Any) -> bytes:
        raise PermissionError("denied")

    monkeypatch.setattr(bundles, "fetch_held", broken)
    assert held_view.of_question(store, bundles, run_id, question.question_id) == {}
