"""No text from a record or an exception reaches a message, a delivery, or a notice."""

import dataclasses
from datetime import timedelta
from typing import Any

from held_out_support import submit_held_out
from loop_support import Shop
from recording_channel import RecordingChannel
from slice_support import GOOD, OWNER, altered
from telling_support import (
    DEADLINE_HOURS,
    about,
    fast_deadline,
    on_request,
    patient,
    start,
    waiting,
)

from relay_controller.messages import Kind
from relay_controller.notices import FileNotifier
from relay_controller.publisher import Stuck
from relay_controller.scripted import OutageError, ScriptedWorker, Step, WorkerCrashError
from relay_controller.session import ControllerError
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState
from relay_store.local import RUN_RECORD_FILE

QUESTION = "LEAK-the-question-text"
CHOICE = "LEAK-a-choice"
BLOCKER = "LEAK-the-blocker"
PROBLEM = "LEAK-the-publish-problem"
CRASH = "LEAK-the-crash-detail"
ERROR = "LEAK-the-controller-error"
RECORD = "LEAK-the-damaged-record"
SECRETS = (QUESTION, CHOICE, BLOCKER, PROBLEM, CRASH, ERROR, RECORD)

LEAKY_ASK = Step(
    status=ResultStatus.BLOCKED,
    summary=BLOCKER,
    questions=(AskedQuestion(kind=QuestionKind.OTHER, text=QUESTION, choices=(CHOICE, "other")),),
)


class Crashing(ScriptedWorker):
    def work(self, assignment: Assignment) -> Any:
        raise WorkerCrashError(CRASH)


class Outage(ScriptedWorker):
    def work(self, assignment: Assignment) -> Any:
        raise OutageError(CRASH)


class Leaky:
    """A publisher whose failure puts a secret in the record and in its outcome."""

    def __init__(self, shop: Shop) -> None:
        self.shop = shop

    def publish(self, run: Any, request: Any) -> Stuck:
        self.shop.records.fail_publish(request, PROBLEM, self.shop.wall())
        return Stuck(PROBLEM)


def test_no_secret_reaches_a_message_a_delivery_or_a_notice(shop: Shop) -> None:
    shop.heard = FileNotifier(shop.root)  # type: ignore[assignment]
    channel = RecordingChannel()
    start(shop, channel)

    shop.script = altered(api=(LEAKY_ASK, *GOOD.tasks["api"]))
    asks = shop.submit("asks", at=shop.wall())
    shop.until(lambda: waiting(shop, asks), channel=channel)
    shop.script = GOOD

    manual = shop.submit("manual", on_request, at=shop.wall())
    shop.until(lambda: shop.state(manual) is RunState.PUBLISHING, channel=channel)
    shop.records.request_publish(shop.records.run(manual), OWNER, shop.wall())
    shop.loop(channel=channel, publisher=Leaky(shop))
    shop.loop(channel=channel, publisher=Leaky(shop))

    late = shop.submit("late", fast_deadline, at=shop.wall())
    shop.loop(channel=channel)
    shop.wall.jump(timedelta(hours=DEADLINE_HOURS + 12))
    shop.loop(channel=channel)
    assert shop.state(late) is RunState.INCOMPLETE

    flaky = shop.submit("flaky", patient, at=shop.wall())
    outage = shop.submit("outage", patient, at=shop.wall())

    def crashing(workspace: Workspace) -> Worker:
        worker = Outage if outage in str(workspace.root) else Crashing
        return worker(GOOD, workspace.commit_all)

    for _ in range(5):
        shop.loop(channel=channel, make_worker=crashing)
        shop.wall.jump(timedelta(hours=1))

    broken = submit_held_out(shop.repo, shop.records, at=shop.wall())

    def failing(workspace: Workspace) -> Worker:
        if broken in str(workspace.root):
            raise ControllerError(ERROR)
        return crashing(workspace)

    for _ in range(3):
        shop.loop(channel=channel, make_worker=failing, scripted=False)

    damaged = shop.submit("damaged", at=shop.wall())
    shop.loop(channel=channel)
    (shop.root / "runs" / damaged / RUN_RECORD_FILE).write_text("{" + RECORD)
    shop.cycles(3, channel=channel)

    assert {message.kind for message in channel.sent} == {
        Kind.QUESTION,
        Kind.READY_TO_PUBLISH,
        Kind.PUBLISH_STUCK,
        Kind.RUN_FAILED,
        Kind.RUN_FINISHED,
        Kind.TASK_INFRASTRUCTURE,
        Kind.LOOP_TROUBLE,
    }
    assert len(about(channel, Kind.LOOP_TROUBLE)) >= 2
    assert outage in {
        message.key.split("/")[1] for message in about(channel, Kind.TASK_INFRASTRUCTURE)
    }
    failed = [t for t in shop.records.tasks(flaky) if t.state is TaskState.FAILED]
    assert failed
    assert all(CRASH in task.blocker for task in failed)
    for message in channel.sent:
        text = " ".join(str(value) for value in dataclasses.asdict(message).values())
        assert not [secret for secret in SECRETS if secret in text]
    stored = " ".join(path.read_text() for path in (shop.root / "outbox").glob("*.json"))
    notices = (shop.root / "loop" / "notices.jsonl").read_text()
    assert notices
    for secret in SECRETS:
        assert secret not in stored
        assert secret not in notices
