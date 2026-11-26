import threading
import time
from collections.abc import Callable, Iterator

from fake_jev import FakeJev
from relay_routing.jev import (
    ChoiceQuestion,
    JevClient,
    NoulQuestion,
    Question,
    ScoreQuestion,
)

KEY = "tsk-live-0123456789-SECRET"
STATE = "Add keyset pagination to the exporter."


def questions() -> list[Question]:
    return [
        ChoiceQuestion(
            id="type", instructions="Task type?", criteria={"feat": "new behavior", "fix": None}
        ),
        ScoreQuestion(id="reasoning", criteria=["low", "medium", "high"]),
        NoulQuestion(id="ambiguous", instructions="Is it ambiguous?"),
    ]


class Harness:
    def __init__(self, fake: FakeJev) -> None:
        self.fake = fake
        self.sleeps: list[float] = []
        self.ticks = iter(range(1000))

    def clock(self) -> float:
        return next(self.ticks) * 0.25

    def client(self, **options: float) -> JevClient:
        return JevClient(
            KEY,
            base_url=self.fake.url,
            sleep=self.sleeps.append,
            clock=self.clock,
            **options,  # type: ignore[arg-type]
        )


def wait_until(condition: Callable[[], bool], seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def run_in_threads(client: JevClient, count: int) -> list[BaseException]:
    failures: list[BaseException] = []

    def work() -> None:
        try:
            client.ask(STATE, questions())
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=work) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return failures


def run_with_timeout(work: Callable[[], None], seconds: float = 5.0) -> None:
    failures: list[BaseException] = []

    def target() -> None:
        try:
            work()
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "timed out, probably a deadlock"
    assert failures == []


def make_harness() -> Iterator[Harness]:
    fake = FakeJev()
    fake.start()
    yield Harness(fake)
    fake.stop()
