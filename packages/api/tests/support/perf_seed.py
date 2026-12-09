"""A store of realistic size for the read routes: runs with seven tasks, two or three attempts a
task, evidence for every attempt, a pending question and a summary for every run.

At 30 runs that is 210 tasks and 480 attempts. Attempts end accepted, rejected, crashed or
cancelled; every fourth run has an escalated attempt that was accepted on rung 1 under an
escalation block; every third run belongs to a second project; two runs also hold evidence
objects that are not JSON, name another attempt, or lack the fields of one. Everything but the
ids is a function of the run's position, so two seeds of one size give responses that match once
ids are named by position.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import yaml
from spend_fixture import NOW_MONTH, evidence, keep

from bundle_fixture import Bundle
from records_fixture import CONTROLLER, OWNER, T0, make_attempt, make_task, move
from relay_domain.manifest import RunManifest
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import TaskRecord
from relay_store.backend import Backend
from relay_store.evidence import PROVISIONAL_DETAIL
from relay_store.summary import refresh

EXTRA_TASKS = 4
ATTEMPTS_PER_RUN = 16
DAMAGED_RUNS = (3, 15)
DAMAGED_OBJECTS = 3
MODELS = ("claude-haiku-5", "claude-sonnet-5-5", "claude-fable-5")
FINISHING = (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING, RunState.MERGED)
LAST_MONTH = "2026-10"
PROJECTS = ("finite-model-demo", "second-project")
ESCALATED_POLICY = "top-code@1"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def wide_bundle(project: str = PROJECTS[0]) -> Bundle:
    """The reference bundle with four more tasks in its manifest, seven in all, and an escalation
    block with a pool."""
    bundle = Bundle()
    manifest = yaml.safe_load(bundle.files["run.yaml"])
    manifest["project_id"] = project
    for number in range(1, EXTRA_TASKS + 1):
        manifest["tasks"].append(
            {
                "id": f"extra-{number}",
                "kind": "code",
                "depends_on": [],
                "environment": "shell@project",
                "goal": f"Cover part {number} of the API.",
                "writable_paths": [f"extra{number}/**"],
                "model_budget_usd": "0.25",
                "route_policy": "standard-code@1",
                "acceptance_checks": ["rust-tests"],
            }
        )
    manifest["budget"].update(total_usd="24.00", model_usd="20.00", escalation_model_usd="2.00")
    manifest["execution"]["escalation"] = {
        "to": ESCALATED_POLICY,
        "task_budget_usd": "1.00",
        "max_attempts": 2,
    }
    bundle.files["run.yaml"] = yaml.safe_dump(manifest, sort_keys=False).encode()
    return bundle


def last_month(position: int) -> bool:
    """Whether the evidence of the run at `position` belongs to the month before."""
    return position % 6 == 5


def _final(position: int, slot: int, number: int, last: int) -> AttemptState:
    if position % 5 == 2 and slot == 3 and number == last:
        return AttemptState.CRASHED
    if position % 7 == 4 and slot == 4 and number == last:
        return AttemptState.CANCELLED
    return AttemptState.ACCEPTED if number == last else AttemptState.REJECTED


def _steps(final: AttemptState) -> tuple[AttemptState, ...]:
    if final is AttemptState.CANCELLED:
        return (final,)
    if final is AttemptState.CRASHED:
        return (AttemptState.RUNNING, final)
    return (AttemptState.RUNNING, AttemptState.SUBMITTED, final)


def _damage(cloud: Backend, run_id: str) -> None:
    """Three objects in the run's evidence directory that the budget and the reports must count
    as unusable or skip: not JSON, JSON naming another attempt, and JSON with no fields."""
    cloud.evidence.write(run_id, "stray-1", "stray-1-9", b"{broken")
    other = {"run_id": run_id, "task_id": "stray-2", "attempt_id": "stray-2-1"}
    cloud.evidence.write(run_id, "stray-2", "stray-2-9", json.dumps(other).encode())
    bare = {"run_id": run_id, "task_id": "stray-3", "attempt_id": "stray-3-9"}
    cloud.evidence.write(run_id, "stray-3", "stray-3-9", json.dumps(bare).encode())


def seed(cloud: Backend, runs: int, start: int = 0) -> list[str]:
    """`runs` runs at positions from `start`, a later position being a later submission."""
    stored = []
    for project in PROJECTS:
        sha = wide_bundle(project).store_in(cloud.inputs)
        index, manifest = cloud.inputs.index(sha), cloud.inputs.manifest(sha)
        assert isinstance(manifest, RunManifest)
        stored.append((index, manifest))
    task_ids = [task.id for task in stored[0][1].tasks]
    assert len(task_ids) == 3 + EXTRA_TASKS

    def one(position: int) -> str:
        index, manifest = stored[1 if position % 3 == 2 else 0]
        at = T0 + timedelta(minutes=position)
        run = cloud.records.submit(index, manifest, f"perf-{position}", OWNER, at).run
        run_id = run.run_id
        made = 0
        for slot, name in enumerate(task_ids):
            escalated = position % 4 == 3 and slot == 0
            last = 3 if slot < 2 else 2
            if escalated:
                task = TaskRecord(
                    schema_version="1.0",
                    run_id=run_id,
                    task_id=name,
                    input_revision=run.input_revision,
                    state=TaskState.PENDING,
                    version=0,
                    updated_at=T0,
                    rung=1,
                )
                cloud.records.create(task)
            else:
                task = make_task(cloud.records, run_id, name)
            for number in range(1, last + 1):
                rung = int(escalated and number == last)
                attempt = make_attempt(
                    cloud.records,
                    task,
                    number,
                    ESCALATED_POLICY if rung else None,
                    rung,
                )
                made += 1
                final = _final(position, slot, number, last)
                for step, target in enumerate(_steps(final)):
                    attempt = move(cloud.records, attempt, target, minutes=step + position % 4)
                cents = 1000 + position * 7 + slot * 3 + number
                fields: dict[str, Any] = {}
                held = "0.000500" if position % 10 == 0 and number == 1 else "0"
                settled = f"0.{cents:06d}"
                if final is AttemptState.CRASHED:
                    settled, held = "0", "0.002000"
                    fields["detail"] = PROVISIONAL_DETAIL
                item = evidence(
                    run_id,
                    name,
                    number,
                    model=MODELS[(slot + number + position) % len(MODELS)],
                    settled=settled,
                    held=held,
                    month=LAST_MONTH if last_month(position) else NOW_MONTH,
                )
                keep(cloud, item.model_copy(update={"rung": rung, **fields}))
            if escalated:
                ready = move(cloud.records, task, TaskState.READY, minutes=1)
                running = move(
                    cloud.records,
                    ready.model_copy(update={"attempts": last}),
                    TaskState.RUNNING,
                    minutes=2,
                )
                verifying = move(cloud.records, running, TaskState.VERIFYING, minutes=3)
                move(cloud.records, verifying, TaskState.ACCEPTED, minutes=4)
        assert made == ATTEMPTS_PER_RUN
        if position in DAMAGED_RUNS:
            _damage(cloud, run_id)
        cloud.records.ask(
            [
                raised(
                    AskedQuestion(
                        kind=QuestionKind.CONFLICT,
                        text=f"Which of the two should hold in run {position}?",
                        choices=("A", "B"),
                    ),
                    run_id=run_id,
                    task_id=task_ids[0],
                    attempt_id=f"{task_ids[0]}-1",
                    number=1,
                    position=1,
                    asked_by=Asker.WORKER,
                    at=T0 + timedelta(minutes=position, seconds=30),
                )
            ]
        )
        stages = FINISHING[: 1 + position % 2 * 3]
        for step, state in enumerate(stages):
            run = cloud.records.advance(
                run,
                state,
                actor=CONTROLLER,
                at=T0 + timedelta(minutes=position, seconds=step + 1),
                rationale=f"moved to {state.value}",
            )
        assert refresh(cloud.records, cloud.evidence, run_id) is None
        return run_id

    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(one, range(start, start + runs)))


def named(text: str) -> str:
    """`text` with every uuid named by where it first appears."""
    names: dict[str, str] = {}

    def name(found: re.Match[str]) -> str:
        return names.setdefault(found[0], f"id-{len(names)}")

    return UUID.sub(name, text)


def normalised(text: str) -> str:
    """Response JSON with every uuid named by where it first appears, and list cursors unnamed."""
    body = json.loads(named(text))
    return json.dumps(_without_cursors(body), indent=1, sort_keys=False)


def _without_cursors(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "<cursor>"
            if key == "next" and isinstance(item, str) and not item.isdigit()
            else _without_cursors(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_cursors(item) for item in value]
    return value
