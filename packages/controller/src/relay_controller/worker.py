"""What the controller hands a worker for one attempt, and what a worker is."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from relay_domain.manifest import Task
from relay_domain.results import TaskResult


@dataclass(frozen=True)
class Assignment:
    run_id: str
    task: Task
    attempt_id: str
    number: int
    base_commit: str
    tree: Path
    brief: str
    feedback: tuple[str, ...] = ()


class Worker(Protocol):
    def work(self, assignment: Assignment) -> TaskResult: ...
