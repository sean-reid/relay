"""The combined check taking a Lean pass from the accepted attempt, through the whole controller
with only the containers scripted. The container starts are what each case counts: three proof
tasks take three each in their own attempts, and the combined check takes more only for the groups
it does not reuse."""

import hashlib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from lean_reuse_support import (
    IMAGE_B,
    Lean,
    Shell,
    attempt_file,
    carried,
    rewrite,
    submitted,
)
from lean_support import lean

from bundle_fixture import built
from relay_controller import combine
from relay_controller.check_result import Executed
from relay_controller.combine import Combining
from relay_controller.container import SandboxError
from relay_controller.lean_checks import _record
from relay_controller.lean_reuse import Earlier, Reuse, earlier_passes
from relay_controller.session import ControllerError
from relay_controller.workspace import Workspace
from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition, CheckOutcome
from relay_domain.fingerprint import check_fingerprints
from relay_domain.states import RunState
from relay_domain.tasks import REUSED_FROM, CandidateRecord, CheckRecord
from relay_publish.pulltext import body as pull_body
from relay_store.local import LocalStore
from relay_store.report import render
from repo_fixture import Repo

PER_GROUP = 3
PER_TASK = 3 * PER_GROUP
Before = Callable[[LocalStore, str, Lean], None]


class Run:
    def __init__(
        self, store: LocalStore, run_id: str, lean: Lean, state: RunState, shell: Shell | None
    ) -> None:
        self.store, self.run_id, self.lean, self.state, self.shell = (
            store,
            run_id,
            lean,
            state,
            shell,
        )

    @property
    def starts(self) -> int:
        return len(self.lean.calls)

    def combined(self) -> dict[str, CheckRecord]:
        candidate = self.store.candidate(self.run_id)
        assert candidate is not None
        return {item.check_id: item for item in candidate.checks}

    def reused(self, task: str) -> bool:
        found = [item for name, item in self.combined().items() if name.startswith(f"{task}-")]
        return bool(found) and all(item.detail.startswith("reused from attempt") for item in found)


@pytest.fixture
def scene(
    tmp_path: Path,
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Run]:
    def build(
        before: Before | None = None,
        changed: str | None = None,
        code: bool = False,
        lean: Lean | None = None,
        inside: Callable[[Combining], None] | None = None,
    ) -> Run:
        run_id = submitted(tmp_path, repo, store, code)
        lean = lean or Lean()
        shell = Shell() if code else None
        original = Combining._combined

        def combined(self: Combining) -> Any:
            if before is not None:
                before(store, run_id, lean)
            if inside is not None:
                inside(self)
            return original(self)

        monkeypatch.setattr(Combining, "_combined", combined)
        if changed is not None:
            exported = Workspace.export

            def export(self: Workspace, commit: str, name: str) -> Path:
                tree = exported(self, commit, name)
                if name == "combined":
                    with (tree / changed).open("a") as handle:
                        handle.write("-- changed after the attempts\n")
                return tree

            monkeypatch.setattr(Workspace, "export", export)
        run = carried(store, run_id, clock, lean, shell, code)
        return Run(store, run_id, lean, run.state, shell)

    return build


def test_a_combined_check_whose_inputs_are_unchanged_starts_no_container(
    scene: Callable[..., Run],
) -> None:
    run = scene()
    assert run.state is RunState.PUBLISHING
    assert run.starts == PER_TASK
    checks = run.combined()
    assert len(checks) == 12
    for task in ("one", "two", "solo"):
        assert run.reused(task)
        attempt = run.store.attempts(run.run_id, task)[0]
        for earlier in attempt.checks:
            now = checks[earlier.check_id]
            assert now.outcome is CheckOutcome.PASSED
            assert (
                now.detail == f"reused from attempt {attempt.attempt_id}: every input is unchanged"
            )
            assert now.input_digest == earlier.input_digest is not None
            assert (now.output, now.output_sha256) == (None, None)
    text = render(built(run.store, run.run_id))
    assert (
        "- Combined check one-kernel: passed (reused from attempt one-1: every input is unchanged)"
        in text
    )


def test_the_pull_request_says_which_combined_checks_were_not_run_again(
    scene: Callable[..., Run],
) -> None:
    whole = scene()
    data = built(whole.store, whole.run_id)
    manifest = whole.store.manifest(whole.store.run(whole.run_id).input_revision)
    assert pull_body(data, manifest, "").endswith(
        "All checks passed on each task and on the combined result.\n"
        "12 of the 12 combined checks were not run again, "
        "because their inputs had not changed since each task passed them.\n\n"
        f"The full record is in `agentctl report {whole.run_id}`.\n"
    )


def test_the_pull_request_counts_only_the_combined_checks_that_were_not_run_again(
    scene: Callable[..., Run],
) -> None:
    part = scene(changed="Lib/One.lean")
    data = built(part.store, part.run_id)
    manifest = part.store.manifest(part.store.run(part.run_id).input_revision)
    taken = sum(item.detail.startswith(REUSED_FROM) for item in part.combined().values())
    assert 0 < taken < 12
    text = pull_body(data, manifest, "")
    assert f"{taken} of the 12 combined checks were not run again" in text
    assert "All checks passed on each task and on the combined result." in text


def test_an_upstream_byte_that_changed_runs_its_group_and_the_groups_that_import_it(
    scene: Callable[..., Run],
) -> None:
    run = scene(changed="Lib/One.lean")
    assert run.state is RunState.PUBLISHING
    assert run.starts == PER_TASK + 2 * PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (False, False, True)
    attempt = run.store.attempts(run.run_id, "one")[0]
    now = run.combined()
    assert all(now[c.check_id].input_digest != c.input_digest for c in attempt.checks)
    assert all(now[c.check_id].input_digest is not None for c in attempt.checks)


def test_an_image_rebuilt_since_the_attempts_runs_every_group(scene: Callable[..., Run]) -> None:
    def rebuilt(store: LocalStore, run_id: str, lean: Lean) -> None:
        lean.image = IMAGE_B

    run = scene(before=rebuilt)
    assert run.starts == 2 * PER_TASK
    assert not any(run.reused(task) for task in ("one", "two", "solo"))


@pytest.mark.parametrize("outcome", ["failed", "inconclusive", "environment_error", "not_run"])
def test_a_record_that_did_not_pass_is_never_reused(
    scene: Callable[..., Run], outcome: str
) -> None:
    def spoil(store: LocalStore, run_id: str, lean: Lean) -> None:
        def change(data: dict[str, Any]) -> None:
            data["checks"][3]["outcome"] = outcome

        rewrite(attempt_file(store, run_id, "two"), change)

    run = scene(before=spoil)
    assert run.state is RunState.PUBLISHING
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, False, True)


def test_a_record_of_an_attempt_that_was_not_accepted_is_never_reused(
    scene: Callable[..., Run],
) -> None:
    def reject(store: LocalStore, run_id: str, lean: Lean) -> None:
        def change(data: dict[str, Any]) -> None:
            data["state"] = "rejected"
            data["failure_category"] = "semantic"

        rewrite(attempt_file(store, run_id, "two"), change)

    run = scene(before=reject)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, False, True)


def test_an_attempt_the_run_branch_did_not_integrate_for_that_task_is_never_reused(
    scene: Callable[..., Run],
) -> None:
    def swap(store: LocalStore, run_id: str, lean: Lean) -> None:
        def change(data: dict[str, Any]) -> None:
            first, second = data["integrated"][:2]
            first["attempt_id"], second["attempt_id"] = second["attempt_id"], first["attempt_id"]

        rewrite(store.root / "runs" / run_id / "candidate.json", change)

    run = scene(before=swap)
    assert run.starts == PER_TASK + 2 * PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (False, False, True)


def test_a_record_without_a_digest_is_never_reused(scene: Callable[..., Run]) -> None:
    def forget(store: LocalStore, run_id: str, lean: Lean) -> None:
        def change(data: dict[str, Any]) -> None:
            for item in data["checks"]:
                item.pop("input_digest", None)

        rewrite(attempt_file(store, run_id, "solo"), change)

    run = scene(before=forget)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, True, False)


def test_a_digest_that_cannot_be_worked_out_now_reuses_nothing(
    scene: Callable[..., Run],
) -> None:
    def unknown(store: LocalStore, run_id: str, lean: Lean) -> None:
        lean.image = None

    run = scene(before=unknown)
    assert run.state is RunState.PUBLISHING
    assert run.starts == 2 * PER_TASK


def test_no_digest_on_either_side_is_not_a_match(scene: Callable[..., Run]) -> None:
    def neither(store: LocalStore, run_id: str, lean: Lean) -> None:
        lean.image = None
        for task in ("one", "two", "solo"):

            def change(data: dict[str, Any]) -> None:
                for item in data["checks"]:
                    item.pop("input_digest", None)

            rewrite(attempt_file(store, run_id, task), change)

    run = scene(before=neither)
    assert run.starts == 2 * PER_TASK


def test_a_docker_error_while_deciding_runs_the_checks_and_changes_nothing(
    scene: Callable[..., Run],
) -> None:
    def broken(store: LocalStore, run_id: str, lean: Lean) -> None:
        lean.unreadable = True

    run = scene(before=broken)
    assert run.state is RunState.PUBLISHING
    assert run.starts == 2 * PER_TASK
    assert {item.outcome for item in run.combined().values()} == {CheckOutcome.PASSED}


def test_records_that_cannot_be_read_while_deciding_run_the_checks(
    scene: Callable[..., Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*args: Any) -> Any:
        raise OSError("the store is not answering")

    monkeypatch.setattr(combine, "earlier_passes", unreadable)
    run = scene()
    assert run.state is RunState.PUBLISHING
    assert run.starts == 2 * PER_TASK


def test_a_code_task_beside_the_proofs_still_runs_its_check_in_the_combined_check(
    scene: Callable[..., Run],
) -> None:
    run = scene(code=True)
    assert run.state is RunState.PUBLISHING
    assert run.starts == PER_TASK
    assert run.shell is not None
    assert run.shell.runs == 2
    notes = run.combined()["notes-exist"]
    assert (notes.outcome, notes.detail) == (CheckOutcome.PASSED, "")
    assert all(run.reused(task) for task in ("one", "two", "solo"))


def candidate_and_attempts(
    scene: Callable[..., Run],
) -> tuple[CandidateRecord, dict[str, Any], Run]:
    run = scene()
    candidate = run.store.candidate(run.run_id)
    assert candidate is not None
    return candidate, {t: run.store.attempts(run.run_id, t) for t in ("one", "two", "solo")}, run


def test_attempts_of_another_run_or_input_are_not_taken(scene: Callable[..., Run]) -> None:
    candidate, found, run = candidate_and_attempts(scene)
    revision = found["one"][0].input_revision
    taken = earlier_passes(lambda task: found[task], candidate, run.run_id, revision)
    assert sorted(taken) == ["one", "solo", "two"]
    elsewhere = earlier_passes(lambda task: found[task], candidate, "another-run", revision)
    assert elsewhere == {}
    other_input = earlier_passes(lambda task: found[task], candidate, run.run_id, "f" * 64)
    assert other_input == {}


def test_a_task_integrated_twice_is_not_taken(scene: Callable[..., Run]) -> None:
    candidate, found, run = candidate_and_attempts(scene)
    again = candidate.model_copy(
        update={"integrated": (*candidate.integrated, candidate.integrated[0])}
    )
    taken = earlier_passes(
        lambda task: found[task], again, run.run_id, found["one"][0].input_revision
    )
    assert sorted(taken) == ["solo", "two"]


def test_a_record_from_another_commit_than_the_one_integrated_is_not_taken(
    scene: Callable[..., Run],
) -> None:
    candidate, found, run = candidate_and_attempts(scene)
    moved = found["one"][0].model_copy(
        update={
            "checks": tuple(
                c.model_copy(update={"commit": "9" * 40}) for c in found["one"][0].checks
            )
        }
    )
    taken = earlier_passes(
        lambda task: [moved] if task == "one" else found[task],
        candidate,
        run.run_id,
        moved.input_revision,
    )
    assert taken["one"].checks == {}


def test_a_record_that_names_another_task_is_not_taken(scene: Callable[..., Run]) -> None:
    candidate, found, run = candidate_and_attempts(scene)
    strange = found["one"][0].model_copy(update={"task_id": "two"})
    taken = earlier_passes(
        lambda task: [strange] if task == "one" else found[task],
        candidate,
        run.run_id,
        strange.input_revision,
    )
    assert "one" not in taken


def prints(*group: CheckDefinition) -> dict[str, str]:
    return check_fingerprints(AcceptanceManifest(schema_version="1.0", checks=group), [])


def test_none_matches_nothing_not_even_none() -> None:
    group = [lean("lean_build", 600, id="x-build"), lean("lean_challenge", 700, id="x-challenge")]
    owners = {"x-build": "x", "x-challenge": "x"}
    now = prints(*group)
    records = {
        item.id: CheckRecord(
            check_id=item.id,
            version=1,
            adapter=item.adapter,
            outcome=CheckOutcome.PASSED,
            commit="1" * 40,
            input_digest=None,
            fingerprint=now[item.id],
        )
        for item in group
    }
    standing = Reuse({"x": Earlier("x-1", records)}, owners, now)
    asked = standing.for_group(group)
    assert asked(None) is None
    assert asked("a" * 64) is None
    stamped = {k: v.model_copy(update={"input_digest": "a" * 64}) for k, v in records.items()}
    asked = Reuse({"x": Earlier("x-1", stamped)}, owners, now).for_group(group)
    assert asked(None) is None
    assert asked("b" * 64) is None
    assert asked("a" * 64) is not None
    half = {**stamped, "x-challenge": records["x-challenge"]}
    mixed = Reuse({"x": Earlier("x-1", half)}, owners, now)
    assert mixed.for_group(group)("a" * 64) is None


def test_a_record_without_a_fingerprint_is_never_reused() -> None:
    group = [lean("lean_build", 600, id="x-build")]
    unmarked = CheckRecord(
        check_id="x-build",
        version=1,
        adapter=group[0].adapter,
        outcome=CheckOutcome.PASSED,
        commit="1" * 40,
        input_digest="a" * 64,
    )
    reuse = Reuse({"x": Earlier("x-1", {"x-build": unmarked})}, {"x-build": "x"}, prints(*group))
    assert reuse.for_group(group)("a" * 64) is None


def test_a_record_of_another_adapter_or_version_is_not_taken() -> None:
    group = [lean("lean_build", 600, id="x-build")]
    names = {"x-build": "x"}
    base = CheckRecord(
        check_id="x-build",
        version=1,
        adapter=group[0].adapter,
        outcome=CheckOutcome.PASSED,
        commit="1" * 40,
        input_digest="a" * 64,
        fingerprint=prints(*group)["x-build"],
    )
    same = Reuse({"x": Earlier("x-1", {"x-build": base})}, names, prints(*group))
    assert same.for_group(group)("a" * 64) is not None
    for change in ({"adapter": CheckAdapter.LEAN_RECHECK}, {"version": 2}):
        now = [group[0].model_copy(update=change)]
        other = Reuse({"x": Earlier("x-1", {"x-build": base})}, names, prints(*now))
        assert other.for_group(now)("a" * 64) is None


def other_manifest(session: Combining, check_id: str, **changes: Any) -> None:
    session.acceptance = session.acceptance.model_copy(
        update={
            "checks": tuple(
                item.model_copy(update=changes) if item.id == check_id else item
                for item in session.acceptance.checks
            )
        }
    )
    session.fingerprints = check_fingerprints(
        session.acceptance, session.inputs.index(session.revision).files
    )


def test_a_sandbox_with_other_settings_runs_every_group(scene: Callable[..., Run]) -> None:
    def smaller(store: LocalStore, run_id: str, lean: Lean) -> None:
        lean.memory = "4g"

    run = scene(before=smaller)
    assert run.starts == 2 * PER_TASK
    assert not any(run.reused(task) for task in ("one", "two", "solo"))


def test_other_held_out_trusted_bytes_run_the_group_they_belong_to(
    scene: Callable[..., Run], tmp_path: Path
) -> None:
    statement = tmp_path / "other.lean"
    statement.write_text("import Lib.Defs\n\ntheorem solo (n : Nat) : n = n := by\n  sorry\n")
    digest = hashlib.sha256(statement.read_bytes()).hexdigest()

    def swap(session: Combining) -> None:
        challenge = session.acceptance.check("solo-statement")
        assert challenge.target is not None
        held = session.held_out["solo-statement"]
        session.held_out = {
            **session.held_out,
            "solo-statement": {**held, challenge.target: statement},
        }
        other_manifest(session, "solo-statement", target_sha256=digest)

    run = scene(inside=swap)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, True, False)


def test_another_version_of_a_check_runs_its_group(scene: Callable[..., Run]) -> None:
    def newer(session: Combining) -> None:
        other_manifest(session, "two-axioms", version=2)

    run = scene(inside=newer)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, False, True)


def test_a_changed_fingerprint_alone_runs_its_group(scene: Callable[..., Run]) -> None:
    def other(session: Combining) -> None:
        session.fingerprints = {**session.fingerprints, "two-axioms": "e" * 64}

    run = scene(inside=other)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, False, True)


def test_another_timeout_on_a_check_runs_its_group(scene: Callable[..., Run]) -> None:
    def longer(session: Combining) -> None:
        other_manifest(session, "two-axioms", timeout_seconds=1501)

    run = scene(inside=longer)
    assert run.starts == PER_TASK + PER_GROUP
    assert (run.reused("one"), run.reused("two"), run.reused("solo")) == (True, False, True)


def test_a_group_reused_after_an_unjudged_try_has_no_output_and_no_leftover_log(
    tmp_path: Path,
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = submitted(tmp_path, repo, store)
    tries = {"count": 0}

    class Failing(Lean):
        def run_finished(self, argv: Any, tree: Any, **kwargs: Any) -> Any:
            proof = kwargs["files"].get("Proof.lean")
            if tries["count"] == 1 and proof is not None and b"theorem two" in proof.read_bytes():
                raise SandboxError("docker went away")
            return super().run_finished(argv, tree, **kwargs)

    lean = Failing()
    original = Combining._combined

    def counted(self: Combining) -> Any:
        tries["count"] += 1
        return original(self)

    monkeypatch.setattr(Combining, "_combined", counted)
    exported = Workspace.export

    def export(self: Workspace, commit: str, name: str) -> Path:
        tree = exported(self, commit, name)
        if name == "combined" and tries["count"] == 1:
            with (tree / "Lib/One.lean").open("a") as handle:
                handle.write("-- changed on the first try\n")
        return tree

    monkeypatch.setattr(Workspace, "export", export)
    with pytest.raises(ControllerError):
        carried(store, run_id, clock, lean, enduring=True)
    logs = store.scratch.run_directory(run_id) / "combined"
    assert sorted(path.name for path in logs.glob("one-*.log")) != []
    started = len(lean.calls)
    final = carried(store, run_id, clock, lean, enduring=True)
    assert final.state is RunState.PUBLISHING
    assert len(lean.calls) == started
    candidate = store.candidate(run_id)
    assert candidate is not None
    for item in candidate.checks:
        assert item.detail.startswith("reused from attempt")
        assert (item.output, item.output_sha256) == (None, None)
    assert sorted(logs.glob("*.log")) == []


def test_a_reused_result_has_no_output_even_when_a_log_is_there(tmp_path: Path) -> None:
    item = lean("lean_build", 600, id="x-build")
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence/x-build.log").write_text("an older try\n")
    stale = Executed(CheckOutcome.PASSED, 0, "kept", reused=True)
    kept = _record(item, "1" * 40, stale, tmp_path, "evidence/x-build.log")
    assert (kept.output, kept.output_sha256) == (None, None)
    ran = _record(
        item, "1" * 40, Executed(CheckOutcome.PASSED, 0, ""), tmp_path, "evidence/x-build.log"
    )
    assert ran.output == "evidence/x-build.log"
    assert ran.output_sha256 is not None
