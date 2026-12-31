"""No text from a record or an exception reaches a message, a delivery, or a notice."""

import dataclasses
import json
from datetime import timedelta
from typing import Any

import boto3
import pytest
from combined_support import CombinedBase, acceptance, add_expected_diff
from held_out_support import submit_held_out
from loop_support import Shop
from moto import mock_aws
from pushover_server import Reply, serving
from pydantic import ValidationError
from recording_channel import RecordingChannel
from slice_support import GOOD, OWNER, altered, submit_local_slice
from telling_support import (
    DEADLINE_HOURS,
    about,
    fast_deadline,
    notices_text,
    on_request,
    patient,
    start,
    waiting,
)

from relay_controller.channels import notice_of
from relay_controller.check_result import Executed, Fault
from relay_controller.messages import Kind, Message
from relay_controller.notices import FileNotifier
from relay_controller.ntfy_channel import ntfy_from_environment
from relay_controller.publisher import Stuck
from relay_controller.scripted import OutageError, ScriptedWorker, Step, WorkerCrashError
from relay_controller.session import ControllerError
from relay_controller.sns_channel import SnsChannel
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import STOP, AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState
from relay_notify.service import Notifier, NtfyParameters
from relay_store.local import RUN_RECORD_FILE

QUESTION = "LEAK-the-question-text"
# An option label is the one worker text a notice shows, so this one is as long as a label can be.
CHOICE = "LEAK-a-choice".ljust(80, "x")
BLOCKER = "LEAK-the-blocker"
PROBLEM = "LEAK-the-publish-problem"
CRASH = "LEAK-the-crash-detail"
ERROR = "LEAK-the-controller-error"
RECORD = "LEAK-the-damaged-record"
COMMAND = "LEAK-the-check-command"
OUTPUT = "LEAK-the-check-output"
SECRETS = (QUESTION, CHOICE, BLOCKER, PROBLEM, CRASH, ERROR, RECORD, COMMAND, OUTPUT)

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


def text_of(value: Any) -> str:
    return " ".join(str(item) for item in dataclasses.asdict(value).values())


def found_in(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


def check_ntfy(sent: list[Message]) -> None:
    """Every request ntfy would be sent holds no secret, no signed link and no signing key."""
    topic, token, key = "t" * 22, "tk_" + "a" * 29, "k" * 32
    with serving() as server:
        channel = ntfy_from_environment(
            {
                "RELAY_NTFY_TOPIC": topic,
                "RELAY_NTFY_URL": server.base_url,
                "RELAY_NTFY_TOKEN": token,
                "RELAY_DASHBOARD_URL": "https://dash.example.net",
                "RELAY_ANSWER_LINK_KEY": key,
            }
        )
        assert channel is not None
        server.reply = Reply(body='{"id":"abc"}')
        for message in sent:
            channel.send(message)
        assert len(server.seen) == len(sent)
        for message, seen in zip(sent, server.seen, strict=True):
            body = seen.raw
            headers = str({k: v for k, v in seen.headers.items() if k != "authorization"})
            assert not found_in(body + headers + seen.path)
            assert key not in body + headers
            assert token not in body + headers + seen.path
            published = json.loads(body)
            assert set(published) <= {"topic", "title", "message", "priority", "click"}
            assert published.get("click") == notice_of(message, "https://dash.example.net").link
            assert "/a/" not in body


def check_function_ntfy(sent: list[Message]) -> None:
    """The same for the cloud: published to the topic with a signing key, then forwarded by the
    notify function, no request holds a secret or a signed link."""
    key, topic = "k" * 32, "t" * 22
    names = NtfyParameters("/n/topic", "/n/url", "/n/token")
    with mock_aws(), serving() as server:
        ssm = boto3.client("ssm", region_name="eu-west-2")
        for name, value in ((names.topic, topic), (names.url, server.base_url)):
            ssm.put_parameter(Name=name, Value=value, Type="SecureString")
        sns = boto3.client("sns", region_name="eu-west-2")
        sqs = boto3.client("sqs", region_name="eu-west-2")
        owner = sns.create_topic(Name="relay-owner")["TopicArn"]
        queue = sqs.create_queue(QueueName="seen")["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])
        sns.subscribe(TopicArn=owner, Protocol="sqs", Endpoint=arn["Attributes"]["QueueArn"])
        channel = SnsChannel(
            owner, dashboard="https://dash.example.net", answer_key=key, client=sns
        )
        notifier = Notifier(
            ssm,
            "/p/token",
            "/p/user",
            ntfy_parameters=names,
            link_prefix="https://dash.example.net/",
        )
        server.reply = Reply(body='{"id":"abc"}')
        for message in sent:
            channel.send(message)
            (received,) = sqs.receive_message(QueueUrl=queue)["Messages"]
            sqs.delete_message(QueueUrl=queue, ReceiptHandle=received["ReceiptHandle"])
            notifier.process({"Records": [{"Sns": json.loads(received["Body"])}]})
        assert len(server.seen) == len(sent)
        for message, seen in zip(sent, server.seen, strict=True):
            assert not found_in(seen.raw + str(seen.headers) + seen.path)
            assert key not in seen.raw
            assert "/a/" not in seen.raw
            published = json.loads(seen.raw)
            assert set(published) <= {"topic", "title", "message", "priority", "click"}
            assert published.get("click") == notice_of(message, "https://dash.example.net").link


def check_messages(sent: list[Message], asking: str) -> None:
    """The run `asking` may name its option labels, in its question's notice alone."""
    labelled = 0
    for message in sent:
        bare = message
        if message.answerable is not None:
            bare = dataclasses.replace(
                message, answerable=dataclasses.replace(message.answerable, choices=())
            )
        assert not found_in(text_of(bare))
        notice = notice_of(message, "https://dash.example.net", b"k" * 32)
        assert not found_in(text_of(dataclasses.replace(notice, options=())))
        labels = tuple(option.label for option in notice.options)
        assert not found_in(" ".join(option.url for option in notice.options))
        carried = () if message.answerable is None else message.answerable.choices
        if message.kind is Kind.QUESTION and message.key.split("/")[1] == asking:
            assert carried == (CHOICE, "other", STOP)
            assert labels == (CHOICE, "other")
            labelled += 1
        else:
            assert not found_in(" ".join((*carried, *labels)))
    assert labelled


def test_a_label_over_the_cap_is_refused() -> None:
    with pytest.raises(ValidationError):
        AskedQuestion(kind=QuestionKind.OTHER, text=QUESTION, choices=(CHOICE + "x", "other"))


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
    check_messages(channel.sent, asks)
    check_ntfy(channel.sent)
    check_function_ntfy(channel.sent)
    stored = " ".join(path.read_text() for path in (shop.root / "outbox").glob("*.json"))
    notices = (shop.root / "loop" / "notices.jsonl").read_text()
    assert notices
    for secret in SECRETS:
        assert secret not in stored
        assert secret not in notices


def test_the_notice_for_a_cut_combined_check_says_only_that_a_question_waits(shop: Shop) -> None:
    channel = RecordingChannel()
    start(shop, channel)
    add_expected_diff(shop.repo)

    def once(run: dict[str, Any]) -> None:
        run["project_id"] = "slice-combined"
        run["execution"].update(deadline_hours=720, max_infrastructure_retries=0)

    command = ("sh", "-c", f"cat src/api.txt # {COMMAND}")
    run_id = submit_local_slice(
        shop.repo,
        shop.records,
        once,
        lambda checks: acceptance(checks, command),
        at=shop.wall(),
    )
    cut = Executed(CheckOutcome.INCONCLUSIVE, None, OUTPUT, Fault.TIMED_OUT)
    runner = CombinedBase(cut)
    shop.until(lambda: waiting(shop, run_id), channel=channel, runner=runner)
    shop.loop(channel=channel, runner=runner)

    (question,) = shop.records.questions(run_id)
    assert OUTPUT in question.text
    (message,) = about(channel, Kind.QUESTION)
    assert message.answerable is None
    notice = notice_of(message, "https://dash.example.net", b"k" * 32)
    assert notice.title == "slice-combined: a question is waiting"
    assert notice.options == ()
    for said in (text_of(message), text_of(notice)):
        assert not found_in(said)
        assert "api-has-reach" not in said
        assert "cut short" not in said
    check_ntfy(channel.sent)
    check_function_ntfy(channel.sent)
    stored = " ".join(path.read_text() for path in (shop.root / "outbox").glob("*.json"))
    assert not found_in(stored + notices_text(shop))
