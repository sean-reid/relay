import ast
import inspect
import string
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import CONTROLLER, T0, make_attempt, make_task, submit_run
from relay_controller import messages
from relay_controller.messages import (
    FORMS,
    URGENT,
    Ident,
    Key,
    Kind,
    compose,
    damaged_key,
    join_link,
    late_key,
    loop_key,
    month_key,
    publish_key,
    publishing_key,
    question_key,
    run_key,
    step_key,
    task_key,
)
from relay_controller.session import ControllerError
from relay_domain.publishing import PublishRequest
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore

RUN = Ident("0194f5a0-0000-7000-8000-000000000001")
PROJECT, TASK, ATTEMPT = Ident("finite-model"), Ident("rust-port"), Ident("rust-port-2")
QUESTION = Ident("rust-port-2-1")
WHEN = datetime(2026, 11, 29, 9, 0, 5, tzinfo=UTC)
MONTH = date(2026, 11, 1)

loose: Any = compose

CASES: list[tuple[Kind, Key, dict[str, Any], str, str, str | None, bool]] = [
    (
        Kind.QUESTION,
        question_key(RUN, ATTEMPT),
        {"project": PROJECT, "run_id": RUN, "question_id": QUESTION, "count": 1},
        "A run needs an answer",
        "1 question waits on run 0194f5a0 in finite-model.",
        f"/questions#question-{RUN}-rust-port-2-1",
        True,
    ),
    (
        Kind.QUESTION,
        question_key(RUN, ATTEMPT),
        {"project": PROJECT, "run_id": RUN, "question_id": QUESTION, "count": 3},
        "A run needs an answer",
        "3 questions wait on run 0194f5a0 in finite-model.",
        f"/questions#question-{RUN}-rust-port-2-1",
        True,
    ),
    (
        Kind.READY_TO_PUBLISH,
        publishing_key(RUN, 7),
        {"project": PROJECT, "run_id": RUN},
        "A run is ready to publish",
        "Run 0194f5a0 in finite-model passed its checks and is ready to publish.",
        f"/runs/{RUN}",
        False,
    ),
    (
        Kind.RUN_FINISHED,
        run_key(RUN, RunState.COMPLETED_WITH_PR),
        {"project": PROJECT, "run_id": RUN, "state": RunState.COMPLETED_WITH_PR},
        "A run finished",
        "Run 0194f5a0 in finite-model finished as completed with pr.",
        f"/runs/{RUN}",
        False,
    ),
    (
        Kind.RUN_FAILED,
        run_key(RUN, RunState.FAILED),
        {"project": PROJECT, "run_id": RUN, "state": RunState.FAILED},
        "A run failed",
        "Run 0194f5a0 in finite-model ended as failed.",
        f"/runs/{RUN}",
        True,
    ),
    (
        Kind.PUBLISH_STUCK,
        publish_key(RUN, WHEN),
        {"project": PROJECT, "run_id": RUN},
        "Publishing a run is stuck",
        "Publishing run 0194f5a0 in finite-model did not go through. Open the run to try again.",
        f"/runs/{RUN}",
        True,
    ),
    (
        Kind.TASK_INFRASTRUCTURE,
        task_key(RUN, TASK, 3),
        {"project": PROJECT, "run_id": RUN, "task_id": TASK, "count": 3},
        "A task keeps failing",
        "Task rust-port of run 0194f5a0 in finite-model failed 3 times for reasons outside the task.",
        f"/runs/{RUN}",
        False,
    ),
    (
        Kind.MONTH_LIMIT,
        month_key(MONTH),
        {"month": MONTH},
        "The monthly budget is used up",
        "The budget for 2026-11 is used up. Runs wait until it resets or you raise it.",
        "/budget",
        True,
    ),
    (
        Kind.LOOP_TROUBLE,
        step_key(RUN, 5),
        {"project": PROJECT, "run_id": RUN, "count": 5},
        "The loop is in trouble",
        "Run 0194f5a0 in finite-model failed 5 steps in a row. Waiting will not fix it.",
        f"/runs/{RUN}",
        False,
    ),
    (
        Kind.LOOP_TROUBLE,
        damaged_key(RUN),
        {"project": PROJECT, "run_id": RUN},
        "The loop is in trouble",
        "A record of run 0194f5a0 in finite-model is damaged, so the loop skips it.",
        f"/runs/{RUN}",
        False,
    ),
    (
        Kind.LOOP_STOPPED,
        loop_key(WHEN),
        {},
        "The loop stopped",
        "The loop is not running. Runs wait until it is started again.",
        "/",
        True,
    ),
]


@pytest.mark.parametrize(("kind", "key", "values", "title", "body", "link", "urgent"), CASES)
def test_each_kind_has_its_fixed_sentences_link_and_urgency(
    kind: Kind,
    key: Key,
    values: dict[str, Any],
    title: str,
    body: str,
    link: str | None,
    urgent: bool,
) -> None:
    message = compose(kind, key, at=WHEN, **values)
    assert (message.title, message.body, message.link, message.urgent) == (
        title,
        body,
        link,
        urgent,
    )
    assert (message.kind, message.key, message.at) == (kind, key, WHEN)


def test_every_kind_has_a_form_and_the_urgent_table_names_the_five() -> None:
    assert {form.kind for form in FORMS} == set(Kind)
    assert {kind for kind, urgent in URGENT.items() if urgent} == {
        Kind.QUESTION,
        Kind.RUN_FAILED,
        Kind.PUBLISH_STUCK,
        Kind.MONTH_LIMIT,
        Kind.LOOP_STOPPED,
    }


def test_urgency_can_be_set_for_one_message() -> None:
    key = run_key(RUN, RunState.MERGED)
    values = {"project": PROJECT, "run_id": RUN, "state": RunState.MERGED}
    assert loose(Kind.RUN_FINISHED, key, at=WHEN, urgent=True, **values).urgent
    assert not loose(Kind.RUN_FAILED, key, at=WHEN, urgent=False, **values).urgent


def test_the_keys_are_the_documented_shapes() -> None:
    assert question_key(RUN, ATTEMPT) == f"question/{RUN}/rust-port-2"
    assert publishing_key(RUN, 7) == f"publishing/{RUN}/7"
    assert run_key(RUN, RunState.COMPLETED_WITH_PR) == f"run/{RUN}/completed-with-pr"
    assert publish_key(RUN, WHEN) == f"publish/{RUN}/{int(WHEN.timestamp())}"
    assert task_key(RUN, TASK, 3) == f"task/{RUN}/rust-port/3"
    assert month_key(MONTH) == "month/2026-11"
    assert step_key(RUN, 5) == f"step/{RUN}/5"
    assert damaged_key(RUN) == f"damaged/{RUN}"
    assert loop_key(WHEN) == f"loop/{int(WHEN.timestamp())}"


def test_a_key_is_the_same_for_the_same_values_in_any_zone() -> None:
    elsewhere = WHEN.astimezone(timezone(timedelta(hours=-5)))
    assert loop_key(elsewhere) == loop_key(WHEN)
    assert publish_key(RUN, elsewhere) == publish_key(RUN, WHEN)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "two words",
        "path/to",
        "..",
        "token=abc",
        "a\nb",
        "-leading",
        "é",
        "x" * 129,
        "a b-c",
    ],
)
def test_text_that_is_not_an_id_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="id"):
        Ident(text)


@pytest.mark.parametrize("text", ["two words", "token=abc", "a\nb", "-leading", "é", "a_b"])
def test_text_that_is_not_an_id_is_not_a_key_segment(text: str) -> None:
    with pytest.raises(ValueError, match="key"):
        Key(f"run/{text}")


def test_a_key_is_a_prefix_and_ids_and_nothing_else() -> None:
    for text in ["run", "Run/abc", "run/a b", "run/a_b", "run/", "run/a/./b", "run/" + "a" * 300]:
        with pytest.raises(ValueError, match="key"):
            Key(text)


def test_a_count_or_version_outside_the_range_is_refused() -> None:
    for bad in (-1, 1_000_000, True):
        with pytest.raises(ValueError, match="count"):
            step_key(RUN, bad)


def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="aware"):
        loop_key(datetime(2026, 11, 29, 9, 0))
    with pytest.raises(ValueError, match="aware"):
        compose(Kind.LOOP_STOPPED, loop_key(WHEN), at=datetime(2026, 11, 29, 9, 0))


def test_a_plain_string_or_a_wrong_type_is_refused_at_run_time_too() -> None:
    key = run_key(RUN, RunState.FAILED)
    shared: dict[str, Any] = {"project": PROJECT, "run_id": RUN, "state": RunState.FAILED}
    for name, wrong in (("project", "finite-model"), ("state", "failed"), ("run_id", RUN[:9])):
        with pytest.raises(TypeError, match=name.removesuffix("_id")):
            loose(Kind.RUN_FAILED, key, at=WHEN, **(shared | {name: wrong}))
    with pytest.raises(TypeError, match="count"):
        loose(Kind.LOOP_TROUBLE, step_key(RUN, 1), project=PROJECT, run_id=RUN, count="5", at=WHEN)
    with pytest.raises(TypeError, match="month"):
        loose(Kind.MONTH_LIMIT, month_key(MONTH), month=datetime(2026, 11, 1, tzinfo=UTC), at=WHEN)


def test_the_values_must_be_the_ones_the_kind_names() -> None:
    with pytest.raises(ValueError, match="does not take"):
        compose(
            Kind.RUN_FAILED, run_key(RUN, RunState.FAILED), project=PROJECT, run_id=RUN, at=WHEN
        )
    with pytest.raises(ValueError, match="does not take"):
        compose(Kind.LOOP_STOPPED, loop_key(WHEN), project=PROJECT, at=WHEN)
    with pytest.raises(ValueError, match="does not take"):
        compose(
            Kind.RUN_FINISHED,
            step_key(RUN, 1),
            project=PROJECT,
            run_id=RUN,
            state=RunState.MERGED,
            at=WHEN,
        )
    with pytest.raises(ValueError, match="question id"):
        compose(
            Kind.RUN_FAILED,
            run_key(RUN, RunState.FAILED),
            project=PROJECT,
            run_id=RUN,
            state=RunState.FAILED,
            question_id=QUESTION,
            at=WHEN,
        )
    with pytest.raises(ValueError, match="question id"):
        compose(
            Kind.QUESTION, question_key(RUN, ATTEMPT), project=PROJECT, run_id=RUN, count=1, at=WHEN
        )
    with pytest.raises(ValueError, match="at least one"):
        compose(
            Kind.QUESTION,
            question_key(RUN, ATTEMPT),
            project=PROJECT,
            run_id=RUN,
            question_id=QUESTION,
            count=0,
            at=WHEN,
        )


def test_the_longest_ids_leave_the_title_and_body_inside_their_limits() -> None:
    project, task = Ident("p" * 63), Ident("t" * 63)
    for kind, key, values, *_ in CASES:
        values = dict(values)
        if "project" in values:
            values["project"] = project
        if "task_id" in values:
            values["task_id"] = task
            key = task_key(RUN, task, 3)
        message = compose(kind, key, at=WHEN, **values)
        assert len(message.title) <= 60
        assert len(message.body) <= 240
        assert "p" * 41 not in message.body
        assert message.body.endswith(".")


def test_a_message_is_stamped_in_utc() -> None:
    elsewhere = WHEN.astimezone(timezone(timedelta(hours=9)))
    message = compose(Kind.LOOP_STOPPED, loop_key(WHEN), at=elsewhere)
    assert message.at == WHEN
    assert message.at.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ("base", "link", "joined"),
    [
        ("https://relay.example.com", "/budget", "https://relay.example.com/budget"),
        ("https://relay.example.com/", "/", "https://relay.example.com/"),
        ("https://relay.example.com/app", "/runs/abc", "https://relay.example.com/app/runs/abc"),
        ("http://localhost:5173", "/budget", "http://localhost:5173/budget"),
        ("http://127.0.0.1:8080/", "/q#a-b", "http://127.0.0.1:8080/q#a-b"),
        ("http://[::1]:8080", "/", "http://[::1]:8080/"),
    ],
)
def test_a_link_joins_a_base_that_is_https_or_http_on_this_machine(
    base: str, link: str, joined: str
) -> None:
    assert join_link(base, link) == joined


@pytest.mark.parametrize(
    "base",
    [
        "",
        "relay.example.com",
        "http://relay.example.com",
        "http://localhost.example.com",
        "http://10.0.0.1",
        "ftp://localhost",
        "https://",
        "https://user:pass@relay.example.com",
        "https://relay.example.com?x=1",
        "https://relay.example.com/#frag",
        "https://relay.example.com:0",
        "javascript:alert(1)",
    ],
)
def test_a_base_that_is_not_https_or_local_http_is_refused(base: str) -> None:
    with pytest.raises(ValueError, match="https"):
        join_link(base, "/")


def test_a_link_that_is_not_a_path_is_refused() -> None:
    with pytest.raises(ValueError, match="path"):
        join_link("https://relay.example.com", "evil.example.com")


SECRETS = ("sk-live-4f9a7c21d0b3", "ghp_Zx81qWpLm0aT", "hunter2-hunter2", "p@ssw0rd/etc/passwd")


def test_nothing_stored_nearby_reaches_a_title_body_key_or_link(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "store")
    run = Ident(submit_run(store, Bundle()))
    task = store.advance(
        make_task(store, run).model_copy(update={"blocker": SECRETS[0]}),
        TaskState.READY,
        actor=CONTROLLER,
        at=T0,
        rationale=SECRETS[0],
    )
    attempt = store.advance(
        make_attempt(store, task, 1).model_copy(update={"detail": SECRETS[0]}),
        AttemptState.RUNNING,
        actor=CONTROLLER,
        at=T0,
        rationale=SECRETS[0],
    )
    asked = AskedQuestion(kind=QuestionKind.OTHER, text=f"Use {SECRETS[1]}?")
    question = raised(
        asked,
        run_id=run,
        task_id=task.task_id,
        attempt_id=attempt.attempt_id,
        number=attempt.number,
        position=1,
        asked_by=Asker.WORKER,
        at=T0,
    )
    store.ask([question])
    request = PublishRequest.model_validate(
        {
            "schema_version": "1.0",
            "run_id": run,
            "requested_by": {"kind": "owner", "id": "owner"},
            "requested_at": T0,
            "run_version": 3,
            "problem": f"push failed with {SECRETS[2]}",
            "attempted_at": T0,
        }
    )
    broke = ControllerError(f"the step failed: {SECRETS[3]}")
    stored = [
        store.question(run, question.question_id),
        store.tasks(run),
        store.attempts(run, task.task_id),
        request,
        broke,
    ]
    assert all(secret in repr(stored) for secret in SECRETS)
    project = Ident(store.run(run).project_id)
    found = [compose(case[0], case[1], at=T0, **_ids(case[2], project)) for case in CASES]
    for message in found:
        shown = " ".join(
            [message.title, message.body, message.key, message.link or "", repr(message)]
        )
        assert not [secret for secret in SECRETS if secret in shown], message.kind
        assert set(message.key) <= set(string.ascii_letters + string.digits + "-/")


def _ids(values: dict[str, Any], project: Ident) -> dict[str, Any]:
    return values | ({"project": project} if "project" in values else {})


def test_compose_takes_no_free_text_parameter() -> None:
    hints = inspect.get_annotations(compose, eval_str=True)
    allowed = {
        "kind": Kind,
        "key": Key,
        "project": Ident | None,
        "run_id": Ident | None,
        "task_id": Ident | None,
        "question_id": Ident | None,
        "count": int | None,
        "state": RunState | None,
        "month": date | None,
        "at": datetime,
        "urgent": bool | None,
        "answer_version": int | None,
        "choice": int | None,
        "default_at": datetime | None,
        "return": messages.Message,
    }
    assert hints == allowed


def test_the_module_imports_nothing_from_the_records_that_hold_text() -> None:
    tree = ast.parse(Path(inspect.getfile(messages)).read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert {name for name in imported if name.startswith("relay_")} == {
        "relay_domain.outbox",
        "relay_domain.states",
    }


def test_a_plain_string_is_not_a_key() -> None:
    values = {"project": PROJECT, "run_id": RUN, "state": RunState.FAILED}
    with pytest.raises(TypeError, match="Key"):
        loose(Kind.RUN_FAILED, "run/some free text", at=WHEN, **values)
    with pytest.raises(TypeError, match="Key"):
        loose(Kind.RUN_FAILED, f"run/{RUN}/failed", at=WHEN, **values)


OTHER_RUN = Ident("0194f5a0-0000-7000-8000-000000000002")
ASKED = {"question_id": QUESTION, "count": 1}
TASKED = {"task_id": TASK, "count": 3}


@pytest.mark.parametrize(
    ("kind", "key", "values"),
    [
        (Kind.RUN_FAILED, run_key(OTHER_RUN, RunState.FAILED), {"state": RunState.FAILED}),
        (Kind.RUN_FAILED, run_key(RUN, RunState.MERGED), {"state": RunState.FAILED}),
        (Kind.READY_TO_PUBLISH, publishing_key(OTHER_RUN, 1), {}),
        (Kind.PUBLISH_STUCK, publish_key(OTHER_RUN, WHEN), {}),
        (Kind.TASK_INFRASTRUCTURE, task_key(RUN, Ident("other"), 3), TASKED),
        (Kind.TASK_INFRASTRUCTURE, task_key(RUN, TASK, 4), TASKED),
        (Kind.TASK_INFRASTRUCTURE, task_key(OTHER_RUN, TASK, 3), TASKED),
        (Kind.MONTH_LIMIT, month_key(date(2026, 10, 1)), {"month": MONTH}),
        (Kind.LOOP_TROUBLE, step_key(RUN, 4), {"count": 5}),
        (Kind.LOOP_TROUBLE, step_key(OTHER_RUN, 5), {"count": 5}),
        (Kind.LOOP_TROUBLE, damaged_key(OTHER_RUN), {}),
        (Kind.QUESTION, question_key(OTHER_RUN, ATTEMPT), ASKED),
        (Kind.QUESTION, question_key(RUN, Ident("rust-port-3")), ASKED),
    ],
)
def test_a_key_that_names_other_values_than_the_message_carries_is_refused(
    kind: Kind, key: Key, values: dict[str, Any]
) -> None:
    wanted: dict[str, Any] = {} if kind is Kind.MONTH_LIMIT else {"project": PROJECT, "run_id": RUN}
    with pytest.raises(ValueError, match="key names"):
        compose(kind, key, at=WHEN, **(wanted | values))


@pytest.mark.parametrize(
    "base",
    [
        "https://x.example\n/a",
        "https://x.example\t",
        "\thttps://x.example",
        " https://x.example",
        "https://x.exa\x7fmple",
        "https://x.example\r",
    ],
)
def test_a_base_with_a_control_or_space_character_is_refused(base: str) -> None:
    with pytest.raises(ValueError, match="https"):
        join_link(base, "/a")


def test_the_late_pull_request_message_is_a_fixed_sentence_with_the_runs_link() -> None:
    message = compose(
        Kind.PUBLISH_LATE,
        late_key(RUN, WHEN),
        project=PROJECT,
        run_id=RUN,
        at=WHEN,
    )
    assert message.key == f"late/{RUN}/{int(WHEN.timestamp())}"
    assert message.title == "A run ended with a pull request to check"
    assert message.body == (
        "Run 0194f5a0 in finite-model ended, and GitHub may hold a pull request for it. "
        "Open the run to see it."
    )
    assert message.link == f"/runs/{RUN}"
    assert not message.urgent
