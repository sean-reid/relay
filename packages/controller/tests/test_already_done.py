"""A no-change attempt is accepted only when earlier work made the task's failing checks pass.

Each test runs the real order: init, prepare, prove, scope, prepare, submit, carry, and for the
accepted case publish to the fake GitHub. The proof is what prove measured at the source commit.
"""

import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fake_github import FakeGitHub
from pull_support import START, Delivered, publish
from pull_support import github as github
from pull_support import handoff as init_handoff
from slice_support import OWNER
from typer.testing import CliRunner

from bundle_fixture import seam
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.local import carry
from relay_controller.main import main as controller
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_domain.states import AttemptState, RunState
from relay_store import report
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore

cli = CliRunner()
SAME = "the attempt changed no file"


def task(name: str, check: str, *after: str) -> dict[str, Any]:
    return {
        "id": name,
        "kind": "code",
        "goal": f"Write the {name} notes.",
        "writable_paths": ["src/**"],
        "checks": [check],
        **({"depends_on": list(after)} if after else {}),
    }


def check(name: str, argv: list[str], **more: Any) -> dict[str, Any]:
    return {"id": name, "argv": argv, "timeout_seconds": 30, **more}


CHAIN = [task("a", "has-a"), task("b", "has-b", "a"), task("c", "has-c", "b")]
CHAIN_CHECKS = [
    check("has-a", ["test", "-s", "src/a.txt"]),
    check("has-b", ["test", "-s", "src/b.txt"]),
    check("has-c", ["test", "-s", "src/c.txt"]),
]
FIRST_DOES_THIRDS_WORK = Script(
    tasks={
        "a": (Step(write={"src/a.txt": "a\n", "src/c.txt": "c\n"}),),
        "b": (Step(write={"src/b.txt": "b\n"}),),
        "c": (Step(), Step(), Step()),
    }
)


def run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    tasks: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    script: Script,
    unproven: bool = False,
) -> tuple[Delivered, RunState]:
    project, out, problems = init_handoff(tmp_path, tasks=tasks, checks=checks)
    assert not problems, problems
    assert prepare(out, project).ready
    assert controller(["prove", str(out), "--runner", "local", "--json"]) in (0, 1)
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    scoped = cli.invoke(
        app, ["scope", str(out), "--proof", str(proof), *(["--allow-unproven"] if unproven else [])]
    )
    assert scoped.exit_code == 0, scoped.output
    prepared = prepare(out, project)
    assert prepared.ready, prepared.problems
    assert prepared.manifest is not None
    store = LocalStore(tmp_path / "store")
    ceiling = str(prepared.manifest.budget.gross_ceiling_usd)
    queued = submit(
        out, store, store, OWNER, START, approve_ceiling=ceiling, allow_unproven=unproven
    )
    ticks = iter(range(100_000))
    finished = carry(
        *seam(store),
        queued.run.run_id,
        lambda workspace: ScriptedWorker(script, workspace.commit_all),
        lambda: START + timedelta(seconds=next(ticks)),
    )
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "-C", str(tmp_path), "init", "--quiet", "--bare", str(remote)],
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(project), "push", "--quiet", str(remote), "HEAD:refs/heads/main"],
        capture_output=True,
        check=True,
    )
    return Delivered({}, "", "", finished.run_id, store), finished.state


def test_work_the_first_task_did_for_the_third_is_accepted_and_ships(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], github: FakeGitHub
) -> None:
    done, state = run(tmp_path, capsys, CHAIN, CHAIN_CHECKS, FIRST_DOES_THIRDS_WORK)
    assert state is RunState.PUBLISHING
    (third,) = done.store.attempts(done.run_id, "c")
    assert third.state is AttemptState.ACCEPTED
    assert third.satisfied_earlier
    assert "changes no file" in third.detail
    (first,) = done.store.attempts(done.run_id, "a")
    assert not first.satisfied_earlier
    candidate = done.store.candidate(done.run_id)
    assert candidate is not None
    heads = [step.head for step in candidate.integrated]
    repository = done.store.scratch.workspace(done.run_id) / "repo.git"

    def moved(old: str, new: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repository), "diff", "--name-only", old, new],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    assert moved(heads[1], heads[2]) == ""
    assert moved(heads[0], heads[1]) == "src/b.txt\n"

    data = report.build(done.store, done.store, FileEvidence(done.store.scratch), done.run_id)
    shown = report.render(data)
    assert "accepted (satisfied by earlier work, no change)" in shown
    assert "satisfied by earlier work; its commit adds no change" in report.status(data)

    pull = publish(tmp_path, github, done)
    assert (
        "Task c was already done by earlier work in this run, so its commit adds no change."
        in (pull["body"])
    )
    assert "Task a was already done" not in pull["body"]


def test_a_no_change_attempt_is_refused_when_the_checks_passed_at_the_source_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guard = [check("has-readme", ["test", "-s", "README.md"])]
    done, state = run(
        tmp_path,
        capsys,
        [task("c", "has-readme")],
        guard,
        Script(tasks={"c": (Step(), Step(), Step())}),
        unproven=True,
    )
    assert state is RunState.FAILED
    attempts = done.store.attempts(done.run_id, "c")
    assert {item.detail for item in attempts} == {SAME}
    assert not any(item.satisfied_earlier for item in attempts)


def test_a_no_change_attempt_is_refused_when_a_check_still_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    done, state = run(
        tmp_path,
        capsys,
        [task("c", "has-c")],
        [CHAIN_CHECKS[2]],
        Script(tasks={"c": (Step(), Step(), Step())}),
    )
    assert state is RunState.FAILED
    attempts = done.store.attempts(done.run_id, "c")
    assert {item.detail for item in attempts} == {SAME}
    assert not any(item.satisfied_earlier for item in attempts)
