"""Deciding which tasks of an earlier run a new run takes over, and checking that decision again."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.bundle import BundleFile, BundleIndex
from relay_domain.carry import (
    CARRY_FILE,
    CarriedSplit,
    CarriedTask,
    CarryRecord,
    EarlierRun,
    OpenTask,
    carry_problems,
    schema_of,
    unrecorded,
)
from relay_domain.fingerprint import check_fingerprints, task_fingerprints
from relay_domain.handoff_notes import narrow_digest, protect
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest, Task
from relay_domain.money import Usd
from relay_domain.splitting import SplitPlan
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import CandidateRecord, CarriedFrom, TaskRecord
from relay_store.budget import remaining
from relay_store.bundles import Bundles
from relay_store.carry_screen import Candidate, screen
from relay_store.carry_split import extended, plan_problems
from relay_store.errors import (
    DamagedRecordError,
    StoreError,
    StoreUnavailableError,
    UnknownRunError,
)
from relay_store.evidence import EvidenceStore
from relay_store.handoff_notes import read_attached
from relay_store.history import run_rows
from relay_store.inputs import Inputs
from relay_store.plans import plans_of
from relay_store.records import Records


@dataclass(frozen=True)
class Handoff:
    """A run's inputs as the fingerprints read them."""

    manifest: RunManifest
    acceptance: AcceptanceManifest
    files: tuple[BundleFile, ...]

    def tasks(self) -> dict[str, str]:
        return task_fingerprints(self.manifest, self.acceptance, self.files)

    def checks(self) -> dict[str, str]:
        return check_fingerprints(self.acceptance, self.files)


def read_inputs(inputs: Inputs, revision: str) -> Handoff:
    manifest = inputs.manifest(revision)
    index = inputs.index(revision)
    checks = inputs.input_file(revision, manifest.acceptance.checks_manifest)
    acceptance = AcceptanceManifest.model_validate(load_json(checks.read_text("utf-8")))
    return Handoff(manifest, protect(acceptance, read_attached(inputs, revision)), index.files)


def in_order(manifest: RunManifest) -> list[Task]:
    """The tasks with each after the ones it depends on."""
    done: list[Task] = []
    seen: set[str] = set()
    tasks = list(manifest.tasks)
    while tasks:
        ready = [task for task in tasks if set(task.depends_on) <= seen]
        done += ready
        seen |= {task.id for task in ready}
        tasks = [task for task in tasks if task.id not in seen]
    return done


class CarryRefusedError(StoreError):
    """The earlier run cannot be carried from at all."""


def _paired(manifest: RunManifest, task_id: str) -> str | None:
    """The earlier task `task_id` takes over from: the one the carry map names, else the task of
    the same id unless the map gives that id to another task."""
    if task_id in manifest.carry:
        return manifest.carry[task_id]
    return None if task_id in manifest.carry.values() else task_id


def _refusals(earlier: Handoff, manifest: RunManifest, from_run: str) -> list[str]:
    """Why no task can be carried from `earlier`: another repository, or a carry map whose new
    name is another task of the earlier run."""
    found = []
    if earlier.manifest.source.repository != manifest.source.repository:
        found.append(
            f"run {from_run} is of {earlier.manifest.source.repository}, "
            f"not {manifest.source.repository}"
        )
    kept = {task.id for task in earlier.manifest.tasks} - set(manifest.carry.values())
    found += [
        f"carry maps {old} to {new}, which run {from_run} has as another task"
        for new, old in manifest.carry.items()
        if new in kept
    ]
    return found


def _renamed(handoff: Handoff, names: Mapping[str, str]) -> Handoff:
    """The handoff with each task called by the name the new run gives it."""
    tasks = tuple(
        task.model_copy(
            update={
                "id": names.get(task.id, task.id),
                "depends_on": tuple(names.get(each, each) for each in task.depends_on),
            }
        )
        for task in handoff.manifest.tasks
    )
    return Handoff(
        handoff.manifest.model_copy(update={"tasks": tasks}), handoff.acceptance, handoff.files
    )


def _bare(origin: CarriedFrom) -> CarriedFrom:
    return origin.model_copy(update={"fingerprint": "0" * 64, "check_fingerprints": {}})


def _origin(
    records: Records, run_id: str, record: TaskRecord, candidate: CandidateRecord | None
) -> CarriedFrom | None:
    """Where the accepted task `record` of `run_id` came from, with the fingerprints left empty,
    or None when its records do not show an accepted attempt that produced its commit."""
    if record.carried is not None:
        return _bare(record.carried)
    steps = [
        item
        for item in (candidate.integrated if candidate else ())
        if item.task_id == record.task_id
    ]
    if len(steps) != 1 or steps[0].candidate_commit != record.accepted_commit:
        return None
    for attempt in records.attempts(run_id, record.task_id):
        if attempt.attempt_id == steps[0].attempt_id and attempt.state is AttemptState.ACCEPTED:
            checks = tuple(
                item for item in attempt.checks if item.commit == steps[0].candidate_commit
            )
            return CarriedFrom(
                run_id=run_id,
                task_id=record.task_id,
                attempt_id=attempt.attempt_id,
                commit=steps[0].candidate_commit,
                base_commit=attempt.base_commit,
                fingerprint="0" * 64,
                check_fingerprints={},
                checks=checks,
            )
    return None


def _differs(
    old: Task, new: Task, old_checks: Mapping[str, str], new_checks: Mapping[str, str]
) -> str | None:
    """The first part of the task that is not what the earlier run was accepted under, or None when
    only what it depends on changed."""
    for name, same in (
        ("kind", old.kind == new.kind),
        ("goal", old.goal == new.goal),
        ("writable paths", sorted(old.writable_paths) == sorted(new.writable_paths)),
        ("trusted target", old.trusted_target == new.trusted_target),
    ):
        if not same:
            return f"its {name} changed"
    for check_id in dict.fromkeys((*old.acceptance_checks, *new.acceptance_checks)):
        if old_checks.get(check_id) != new_checks.get(check_id):
            return f"check {check_id} changed"
    return None


@dataclass(frozen=True)
class Source:
    """The new run's handoff and where its source can be read."""

    handoff: Handoff
    commit: str
    bundle: Path
    acceptance_sha256: str


def _in_time() -> None:
    if (left := remaining()) is not None and left <= 0:
        raise StoreUnavailableError("the time for this request ran out")


def _carried_spend(inputs: Inputs, revision: str) -> dict[str, Usd]:
    """What the run's own carry record says earlier runs settled on the tasks it took over, which
    the run itself spent nothing on."""
    if all(entry.path != CARRY_FILE for entry in inputs.index(revision).files):
        return {}
    try:
        record = CarryRecord.model_validate(
            load_json(inputs.input_file(revision, CARRY_FILE).read_text("utf-8"))
        )
    except (ValueError, OSError):
        return {}
    return {item.id: item.spent_usd for item in record.every_carried() if item.spent_usd}


def read_earlier(
    records: Records, inputs: Inputs, evidence: EvidenceStore, run_id: str
) -> EarlierRun:
    """What `resolve` reads of `run_id`. Raises StoreUnavailableError when the request's time
    budget is spent before it is all read."""
    run = records.run(run_id)
    handoff = read_inputs(inputs, run.input_revision)
    held = records.tasks(run_id)
    candidate = records.candidate(run_id)
    origins: dict[str, CarriedFrom] = {}
    for record in held:
        if record.state is not TaskState.ACCEPTED or record.accepted_commit is None:
            continue
        _in_time()
        if (origin := _origin(records, run_id, record, candidate)) is not None:
            origins[record.task_id] = origin
    _in_time()
    taken_over = {
        record.task_id
        for record in held
        if record.carried is not None and record.state is TaskState.ACCEPTED
    }
    before = _carried_spend(inputs, run.input_revision)
    spent = {task_id: usd for task_id, usd in before.items() if task_id in taken_over} | {
        row.task_id: row.spent_usd for row in run_rows(records, inputs, evidence, run_id) or ()
    }
    _in_time()
    plans = plans_of(handoff.manifest, records, run_id)
    return EarlierRun(
        run_id=run_id,
        manifest=handoff.manifest,
        acceptance=handoff.acceptance,
        files=handoff.files,
        tasks=held,
        origins=origins,
        spent_usd=spent,
        plans=plans,
    )


def _adopted(
    earlier_run: EarlierRun, earlier: Handoff, new: Handoff, names: Mapping[str, str]
) -> tuple[dict[str, SplitPlan], dict[str, str]]:
    """The plans of the earlier run the new run splits by, and why each other split task is not
    split that way. A task is split by its earlier plan when its fingerprint is unchanged and the
    plan holds inside it as the new run has it. A task that was renamed is not split."""
    plans: dict[str, SplitPlan] = {}
    refused: dict[str, str] = {}
    taken = {task.id for task in new.manifest.tasks}
    olds = _renamed(earlier, names).tasks()
    prints, old_checks, new_checks = new.tasks(), earlier.checks(), new.checks()
    old_tasks = {task.id: task for task in earlier.manifest.tasks}
    for task in new.manifest.tasks:
        plan = earlier_run.plans.get(task.id)
        if plan is None or _paired(new.manifest, task.id) != task.id:
            continue
        if olds.get(task.id) != prints[task.id]:
            refused[task.id] = (
                _differs(old_tasks[task.id], task, old_checks, new_checks)
                or "an upstream task changed"
            )
            continue
        if found := plan_problems(task, plan, new, taken):
            refused[task.id] = f"its plan does not hold: {'; '.join(found)}"
            continue
        plans[task.id] = plan
        taken |= {plan.task_id(sub) for sub in plan.tasks}
    return plans, refused


def resolve(earlier_run: EarlierRun, source: Source, bundles: Bundles | None) -> CarryRecord:
    """The tasks of the earlier run the new run takes over, and each other task with its reason.

    A task is carried when the earlier run has it accepted with a kept bundle, its fingerprint is
    the one the new run gives it, every task it depends on is carried, and its commit applies onto
    the new source, and every check it was accepted by recorded its install digest. The digest is
    compared with the new run's when the run starts. A task is paired with the earlier one of the same id, or the one the manifest's
    carry map names. With no `bundles` the commits are not tried against the source; the
    controller does that when the run starts.

    A task the earlier run split is split by the same plan when its own fingerprint is unchanged
    and the plan holds inside it; its sub-tasks are then carried or left open one by one, under
    their own fingerprints, and the task itself stays open to be settled by its join. When none of
    its sub-tasks can be carried, the task is not split and runs as written.
    """
    from_run = earlier_run.run_id
    earlier = Handoff(earlier_run.manifest, earlier_run.acceptance, earlier_run.files)
    new = source.handoff
    if blocked := _refusals(earlier, new.manifest, from_run):
        raise CarryRefusedError("; ".join(blocked))
    names = {old: found for found, old in new.manifest.carry.items()}
    plans, unsplit = _adopted(earlier_run, earlier, source.handoff, names)
    earlier, new = extended(earlier, plans), extended(source.handoff, plans)
    old_tasks = {task.id: task for task in earlier.manifest.tasks}
    old_prints = _renamed(earlier, names).tasks()
    old_checks, new_prints, new_checks = earlier.checks(), new.tasks(), new.checks()
    held = {record.task_id: record for record in earlier_run.tasks}
    subs = {plan.task_id(sub): name for name, plan in plans.items() for sub in plan.tasks}
    open_: dict[str, OpenTask] = {}
    found: dict[str, tuple[TaskRecord, CarriedFrom]] = {}
    for task in in_order(new.manifest):
        old_id = _paired(new.manifest, task.id)
        old, record = old_tasks.get(old_id or ""), held.get(old_id or "")
        away = next((name for name in task.depends_on if name in open_), None)
        reason, changed = f"run {from_run} has no task {old_id}", False
        if old_id is None:
            reason = f"the carry map gives task {task.id} of run {from_run} to another task"
        if task.id in plans:
            open_[task.id] = OpenTask(id=task.id, reason=f"split as in run {from_run}")
            continue
        if old is not None and record is not None:
            reason, changed = f"it was {record.state.value} in run {from_run}", False
            if task.id in unsplit:
                reason = unsplit[task.id]
                earlier_plan = earlier_run.plans[task.id]
                changed = any(
                    (kept := held.get(earlier_plan.task_id(sub))) is not None
                    and kept.state is TaskState.ACCEPTED
                    for sub in earlier_plan.tasks
                )
            elif record.state is TaskState.ACCEPTED:
                changed = True
                if record.bundle is None or record.accepted_commit is None:
                    reason = "no bundle of its commit was kept"
                elif old_prints[task.id] != new_prints[task.id]:
                    reason = _differs(old, task, old_checks, new_checks) or (
                        f"its dependency {away} reopens" if away else "an upstream task changed"
                    )
                elif away is not None:
                    reason = f"its dependency {away} reopens"
                elif (origin := earlier_run.origins.get(record.task_id)) is None:
                    reason = "no accepted attempt produced its commit"
                elif unrecorded(origin.checks, task.acceptance_checks):
                    reason = "its dependencies were not recorded"
                else:
                    found[task.id] = (record, origin)
                    continue
        open_[task.id] = OpenTask(id=task.id, reason=reason, changed=changed)
    candidates = [
        Candidate(
            task_id,
            from_run,
            record.bundle,
            origin.commit,
            origin.base_commit,
            tuple(name for name in new.manifest.task(task_id).depends_on if name in found),
        )
        for task_id, (record, origin) in found.items()
        if record.bundle is not None
    ]
    refused = (
        {}
        if bundles is None
        else screen(source.bundle, source.commit, candidates, bundles, new.acceptance.checks)
    )
    for task_id, reason in refused.items():
        open_[task_id] = OpenTask(id=task_id, reason=reason, changed=True)
    taken_over: dict[str, CarriedTask] = {}
    for task in new.manifest.tasks:
        if task.id in found and task.id not in refused:
            record, origin = found[task.id]
            assert record.bundle is not None
            old_id = _paired(new.manifest, task.id) or task.id
            taken_over[task.id] = CarriedTask(
                id=task.id,
                source=_stamped(origin, task, new_prints, new_checks),
                bundle=record.bundle,
                spent_usd=earlier_run.spent_usd.get(old_id),
            )
    splits: list[CarriedSplit] = []
    for name, plan in plans.items():
        listed = [plan.task_id(sub) for sub in plan.tasks]
        if not any(each in taken_over for each in listed):
            open_[name] = OpenTask(
                id=name, reason=f"none of its sub-tasks could be carried: {open_[listed[0]].reason}"
            )
            continue
        splits.append(
            CarriedSplit(
                parent=name,
                plan=plan,
                fingerprint=new_prints[name],
                carried=tuple(taken_over[each] for each in listed if each in taken_over),
                open=tuple(open_[each] for each in listed if each not in taken_over),
            )
        )
    top = tuple(item for key, item in taken_over.items() if key not in subs)
    return CarryRecord(
        schema_version=schema_of(
            (*top, *(item for split in splits for item in split.carried)),
            bundles is None,
            tuple(splits),
        ),
        merge_untried=bundles is None,
        from_run=from_run,
        commit=source.commit,
        acceptance_sha256=source.acceptance_sha256,
        manifest_sha256=manifest_hash(source.handoff.manifest),
        carried=top,
        open=tuple(open_[task.id] for task in source.handoff.manifest.tasks if task.id in open_),
        splits=tuple(splits),
    )


def _stamped(
    origin: CarriedFrom, task: Task, prints: Mapping[str, str], checks: Mapping[str, str]
) -> CarriedFrom:
    """`origin` with the fingerprints the new run gives the task and its checks."""
    return origin.model_copy(
        update={
            "fingerprint": prints[task.id],
            "check_fingerprints": {name: checks[name] for name in task.acceptance_checks},
        }
    )


def _protected_digest(inputs: Inputs, revision: str) -> str:
    try:
        return narrow_digest(read_attached(inputs, revision))
    except ValueError:
        return narrow_digest(None)


def problems(
    records: Records, inputs: Inputs, index: BundleIndex, manifest: RunManifest
) -> list[str]:
    """What is wrong with the carry record the bundle holds when read against the store, as
    problems for the owner. A bundle that holds none has none."""
    entry = next((item for item in index.files if item.path == CARRY_FILE), None)
    if entry is None:
        return []
    data = inputs.input_file(index.content_sha256, CARRY_FILE).read_bytes()
    checks = manifest.acceptance.checks_manifest
    found = carry_problems(
        data,
        manifest,
        next(f.sha256 for f in index.files if f.path == checks),
        _protected_digest(inputs, index.content_sha256),
    )
    if found:
        return found
    try:
        return _unbacked(records, inputs, index, manifest, data)
    except UnknownRunError as error:
        return [f"{CARRY_FILE}: {error}"]
    except (ValueError, KeyError, DamagedRecordError) as error:
        return [f"{CARRY_FILE}: the records it names cannot be read: {type(error).__name__}"]


def _unbacked(
    records: Records, inputs: Inputs, index: BundleIndex, manifest: RunManifest, data: bytes
) -> list[str]:
    """What the store's records do not back in the carry record `data`. A store that cannot
    answer raises, and the caller tries again."""
    record = CarryRecord.model_validate(load_json(data.decode("utf-8")))
    run = records.run(record.from_run)
    earlier = read_inputs(inputs, run.input_revision)
    if refused := _refusals(earlier, manifest, record.from_run):
        return [f"{CARRY_FILE}: {item}" for item in refused]
    held = {item.task_id: item for item in records.tasks(record.from_run)}
    candidate = records.candidate(record.from_run)
    new = read_inputs(inputs, index.content_sha256)
    names = {old: each for each, old in manifest.carry.items()}
    out = _splits_unbacked(records, record, earlier, new, names)
    plans = {split.parent: split.plan for split in record.splits}
    earlier, new = extended(earlier, plans), extended(new, plans)
    wide = new.manifest
    old_prints = _renamed(earlier, names).tasks()
    new_prints, new_checks = new.tasks(), new.checks()
    carried = {item.id for item in record.every_carried()}
    for item in record.every_carried():
        task = wide.task(item.id)
        paired = _paired(wide, item.id)
        old = held.get(paired or "")
        origin = None if old is None else _origin(records, record.from_run, old, candidate)
        said = _bare(item.source)
        wanted = {name: new_checks[name] for name in task.acceptance_checks}
        if (
            old is None
            or old.state is not TaskState.ACCEPTED
            or old.bundle != item.bundle
            or old.accepted_commit != item.source.commit
            or origin is None
            or origin != said
        ):
            out.append(
                f"{CARRY_FILE}: task {item.id} is not accepted in run {record.from_run} as it says"
            )
        elif not (
            item.source.fingerprint == new_prints[item.id] == old_prints.get(item.id)
            and item.source.check_fingerprints == wanted
        ):
            out.append(f"{CARRY_FILE}: task {item.id} does not have the fingerprint it says")
        elif not set(task.depends_on) <= carried:
            out.append(f"{CARRY_FILE}: task {item.id} is carried without a dependency")
    return out


def _splits_unbacked(
    records: Records, record: CarryRecord, earlier: Handoff, new: Handoff, names: Mapping[str, str]
) -> list[str]:
    """What the store does not back in the splits of `record`: each split task must be the earlier
    run's, with its plan, an unchanged fingerprint, and a plan that holds inside it now."""
    accepted = plans_of(earlier.manifest, records, record.from_run)
    old_prints, new_prints = _renamed(earlier, names).tasks(), new.tasks()
    taken = {task.id for task in new.manifest.tasks}
    out = []
    for split in record.splits:
        task = new.manifest.task(split.parent)
        if accepted.get(split.parent) != split.plan or _paired(new.manifest, task.id) != task.id:
            out.append(
                f"{CARRY_FILE}: task {split.parent} was not split by that plan in run {record.from_run}"
            )
        elif not split.fingerprint == new_prints[task.id] == old_prints.get(task.id):
            out.append(f"{CARRY_FILE}: task {split.parent} does not have the fingerprint it says")
        elif found := plan_problems(task, split.plan, new, taken):
            out.append(
                f"{CARRY_FILE}: the plan of task {split.parent} does not hold: {'; '.join(found)}"
            )
        taken |= {split.plan.task_id(sub) for sub in split.plan.tasks}
    return out
