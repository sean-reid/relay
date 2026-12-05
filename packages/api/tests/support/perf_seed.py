"""A store of realistic size for the read routes: runs with seven tasks, two or three attempts a
task, evidence for every attempt, a pending question and a summary for every run.

At 30 runs that is 210 tasks and 480 attempts. Everything but the ids is a function of the run's
position, so two seeds of one size give responses that match once ids are named by position.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import yaml
from spend_fixture import NOW_MONTH, evidence, keep

from bundle_fixture import Bundle
from records_fixture import CONTROLLER, OWNER, T0, make_attempt, make_task, move
from relay_domain.manifest import RunManifest
from relay_domain.questions import AskedQuestion, Asker, QuestionKind, raised
from relay_domain.states import AttemptState, RunState
from relay_store.backend import Backend
from relay_store.summary import refresh

EXTRA_TASKS = 4
ATTEMPTS_PER_RUN = 16
MODELS = ("claude-haiku-5", "claude-sonnet-5-5", "claude-fable-5")
FINISHING = (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING, RunState.MERGED)
LAST_MONTH = "2026-10"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def wide_bundle() -> Bundle:
    """The reference bundle with four more tasks in its manifest, seven in all."""
    bundle = Bundle()
    manifest = yaml.safe_load(bundle.files["run.yaml"])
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
    manifest["budget"].update(total_usd="21.00", model_usd="17.00")
    bundle.files["run.yaml"] = yaml.safe_dump(manifest, sort_keys=False).encode()
    return bundle


def seed(cloud: Backend, runs: int, start: int = 0) -> list[str]:
    """`runs` runs at positions from `start`, a later position being a later submission."""
    bundle = wide_bundle()
    sha = bundle.store_in(cloud.inputs)
    index, manifest = cloud.inputs.index(sha), cloud.inputs.manifest(sha)
    assert isinstance(manifest, RunManifest)
    task_ids = [task.id for task in manifest.tasks]
    assert len(task_ids) == 3 + EXTRA_TASKS

    def one(position: int) -> str:
        at = T0 + timedelta(minutes=position)
        run = cloud.records.submit(index, manifest, f"perf-{position}", OWNER, at).run
        run_id = run.run_id
        made = 0
        for slot, name in enumerate(task_ids):
            task = make_task(cloud.records, run_id, name)
            for number in range(1, 3 + (slot < 2)):
                attempt = make_attempt(cloud.records, task, number)
                made += 1
                for step, target in enumerate(
                    (AttemptState.RUNNING, AttemptState.SUBMITTED, AttemptState.ACCEPTED)
                ):
                    attempt = move(cloud.records, attempt, target, minutes=step + position % 4)
                cents = 1000 + position * 7 + slot * 3 + number
                keep(
                    cloud,
                    evidence(
                        run_id,
                        name,
                        number,
                        model=MODELS[(slot + number + position) % len(MODELS)],
                        settled=f"0.{cents:06d}",
                        held="0.000500" if position % 10 == 0 and number == 1 else "0",
                        month=LAST_MONTH if position % 6 == 5 else NOW_MONTH,
                    ),
                )
        assert made == ATTEMPTS_PER_RUN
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


def normalised(text: str) -> str:
    """Response text with every uuid named by where it first appears, and list cursors unnamed."""
    names: dict[str, str] = {}

    def name(found: re.Match[str]) -> str:
        return names.setdefault(found[0], f"id-{len(names)}")

    body = json.loads(UUID.sub(name, text))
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
