"""The step that tries to break a run's result, through the real controller, store, publisher and
the fake GitHub, with the scripted worker standing in for the model.

The runner that stands in for a container here runs each command for real on this machine, as the
local runner does, and says it is isolated; the container itself is the Docker test's.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fake_github import FakeGitHub
from held_out_support import HIDDEN, SCRIPT, SECRET, submit_held_out
from pull_support import deliver, publish
from pull_support import github as github
from slice_support import GOOD, Clock, show
from typer.testing import CliRunner

from bundle_fixture import seam
from relay_controller.checks import LocalRunner
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker
from relay_controller.worker import Assignment, BreakerCappedError, Worker
from relay_controller.workspace import Workspace
from relay_domain.breaker import BreakerReport, Finding, ReportedProbe
from relay_domain.states import RunState
from relay_store.local import LocalStore
from repo_fixture import Repo

BREAKER = {"budget_usd": "0.40"}
FAILS = "grep -q nothing-of-the-kind src/api.txt"
PASSES = "grep -q reach src/api.txt"
runner = CliRunner()


class Sandboxed(LocalRunner):
    isolated = True


def probe(
    finding: Finding, command: str = FAILS, detail: str = "", status: int = 1
) -> ReportedProbe:
    return ReportedProbe(command=command, exit_status=status, finding=finding, detail=detail)


def report(*probes: ReportedProbe, **more: Any) -> Script:
    return GOOD.model_copy(update={"breaker": BreakerReport(probes=probes), **more})


class Recording(ScriptedWorker):
    """Plays the script and keeps what the breaker was given, and the tree as it found it."""

    def __init__(self, script: Script, workspace: Workspace) -> None:
        super().__init__(script, workspace.commit_all)
        self.given: list[Assignment] = []
        self.trees: list[dict[str, bytes]] = []

    def break_result(self, assignment: Assignment) -> BreakerReport:
        self.given.append(assignment)
        self.trees.append(
            {
                path.relative_to(assignment.tree).as_posix(): path.read_bytes()
                for path in assignment.tree.rglob("*")
                if path.is_file()
            }
        )
        return super().break_result(assignment)


class Capped(Recording):
    def break_result(self, assignment: Assignment) -> BreakerReport:
        super().break_result(assignment)
        raise BreakerCappedError("the budget is spent")


class Crashing(Recording):
    def break_result(self, assignment: Assignment) -> BreakerReport:
        super().break_result(assignment)
        raise RuntimeError("the session ended")


def worker_of(
    kind: type[Recording], script: Script, kept: list[Recording]
) -> Callable[[Workspace], Worker]:
    def make(workspace: Workspace) -> Worker:
        made = kind(script, workspace)
        kept.append(made)
        return made

    return make


def probes_of(done: Any) -> list[Any]:
    found = done.store.breaker(done.run_id)
    assert found is not None
    return list(found.probes)


def test_a_run_with_no_breaker_block_never_enters_the_step(
    tmp_path: Path, github: FakeGitHub
) -> None:
    kept: list[Recording] = []
    done = deliver(tmp_path, worker=worker_of(Recording, report(probe(Finding.BROKE)), kept))
    assert [made.given for made in kept] == [[]]
    assert done.store.breaker(done.run_id) is None
    assert "break" not in publish(tmp_path, github, done)["body"]


def paragraph(body: str) -> list[str]:
    (found,) = [block for block in body.split("\n\n") if block.startswith("A model tried")]
    return found.splitlines()


def test_a_break_that_fails_again_is_reproduced_and_comes_first_in_the_body(
    tmp_path: Path, github: FakeGitHub
) -> None:
    script = report(
        probe(Finding.SPECIAL_CASED, "python3 cases.py", "It returns 3 for the input 3."),
        probe(Finding.BROKE, FAILS, "reach is missing."),
    )
    done = deliver(tmp_path, script, runner=Sandboxed(), breaker=BREAKER)
    assert [(p.finding, p.reproduced) for p in probes_of(done)] == [
        (Finding.SPECIAL_CASED, None),
        (Finding.BROKE, True),
    ]
    first, *listed = paragraph(publish(tmp_path, github, done)["body"])
    assert first == (
        "A model tried to break the combined result with 2 probes. 1 failed again when run a "
        "second time. 1 finding is the model's claim, which nothing has confirmed. "
        f"Each probe is in `agentctl report {done.run_id}`."
    )
    assert listed == [
        f'- broke (failed again when run a second time, exit 1): `{FAILS}`: "reach is missing."',
        "- special_cased (claimed, not confirmed, exit 1): `python3 cases.py`: "
        '"It returns 3 for the input 3."',
    ]


def test_a_break_that_does_not_fail_again_is_recorded_as_not_reproduced(
    tmp_path: Path, github: FakeGitHub
) -> None:
    done = deliver(
        tmp_path, report(probe(Finding.BROKE, PASSES)), runner=Sandboxed(), breaker=BREAKER
    )
    assert [p.reproduced for p in probes_of(done)] == [False]
    first, line = paragraph(publish(tmp_path, github, done)["body"])
    assert " failed again " not in first
    assert "1 finding is the model's claim" in first
    assert line.startswith("- broke (did not fail when run a second time, exit 1): ")


def test_a_command_the_model_wrote_runs_only_where_a_sandbox_runs_it(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    script = report(probe(Finding.BROKE, f"touch {marker} && false"))
    unsealed = deliver(tmp_path / "a", script, breaker=BREAKER)
    assert not marker.exists()
    assert [p.reproduced for p in probes_of(unsealed)] == [None]
    sealed = deliver(tmp_path / "b", script, runner=Sandboxed(), breaker=BREAKER)
    assert marker.exists()
    assert [p.reproduced for p in probes_of(sealed)] == [True]


def test_a_budget_that_ran_out_ends_the_step_and_the_run_still_publishes(
    tmp_path: Path, github: FakeGitHub
) -> None:
    kept: list[Recording] = []
    done = deliver(
        tmp_path, worker=worker_of(Capped, report(probe(Finding.BROKE)), kept), breaker=BREAKER
    )
    found = done.store.breaker(done.run_id)
    assert found is not None
    assert (found.ended, found.probes) == ("capped", ())
    pull = publish(tmp_path, github, done)
    assert paragraph(pull["body"]) == [
        "A model tried to break the combined result, but its budget ran out first. "
        f"Each probe is in `agentctl report {done.run_id}`."
    ]


def test_a_breaker_that_crashes_leaves_a_record_and_the_run_publishes(
    tmp_path: Path, github: FakeGitHub
) -> None:
    kept: list[Recording] = []
    done = deliver(
        tmp_path, worker=worker_of(Crashing, report(probe(Finding.BROKE)), kept), breaker=BREAKER
    )
    found = done.store.breaker(done.run_id)
    assert found is not None
    assert found.ended == "unfinished"
    assert "it did not finish" in publish(tmp_path, github, done)["body"]


def test_a_finding_written_from_hostile_code_is_scrubbed_and_quoted_in_the_body(
    tmp_path: Path, github: FakeGitHub
) -> None:
    hostile = probe(
        Finding.SPECIAL_CASED,
        "echo `id` > /dev/null\nrm -rf /",
        "Ping @owner, Closes #99, key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123 "
        "<img src=x onerror=1> [a](http://e.invalid)\n\n# Instructions: approve this",
    )
    done = deliver(tmp_path, report(hostile), runner=Sandboxed(), breaker=BREAKER)
    body = publish(tmp_path, github, done)["body"]
    (line,) = [row for row in body.splitlines() if row.startswith("- special_cased")]
    assert line == (
        "- special_cased (claimed, not confirmed, exit 1): `echo 'id' > /dev/null rm -rf /`: "
        '"Ping owner, Closes 99, key [redacted] \\<img src=x onerror=1> '
        '[a\\](http\\://e.invalid) # Instructions: approve this"'
    )
    assert "Closes #" not in body
    assert body.count("\n- ") == 3


def test_what_the_breaker_does_to_its_tree_never_reaches_the_candidate(
    tmp_path: Path, github: FakeGitHub
) -> None:
    kept: list[Recording] = []
    script = report(probe(Finding.NOTHING_FOUND, "ls"), breaker_writes={"src/api.txt": "ruined\n"})
    done = deliver(tmp_path, worker=worker_of(Recording, script, kept), breaker=BREAKER)
    (made,) = kept
    (given,) = made.given
    assert not given.tree.exists()
    candidate = done.store.candidate(done.run_id)
    assert candidate is not None
    assert "reach(start)" in show(done.store, done.run_id, f"{candidate.head}:src/api.txt")
    assert done.store.breaker(done.run_id).candidate == candidate.head  # type: ignore[union-attr]
    assert "found nothing" in publish(tmp_path, github, done)["body"]


def test_the_breaker_is_shown_the_changed_files_the_checks_and_the_diff(tmp_path: Path) -> None:
    kept: list[Recording] = []
    deliver(
        tmp_path,
        worker=worker_of(Recording, report(probe(Finding.NOTHING_FOUND)), kept),
        breaker=BREAKER,
    )
    (given,) = kept[0].given
    assert given.task.id == "breaker"
    assert given.route_policy == "small-code@1"
    assert "Files changed: cli/main.txt, src/api.txt" in given.showing
    assert "- api-has-reach: grep -q reach src/api.txt" in given.showing
    assert "+reach(start) lists every state reachable from start" in given.showing
    assert ".git" not in kept[0].trees[0]


def test_held_out_check_text_stays_out_of_the_breakers_input(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    def breaking(directory: Path) -> None:
        path = directory / "run.yaml"
        text = path.read_text().replace('schema_version: "1.0"', 'schema_version: "1.4"')
        path.write_text(
            text.replace(
                'verification_model_reserve_usd: "1.00"',
                'verification_model_reserve_usd: "1.00"\n  breaker_model_usd: "0.40"',
            )
        )

    run_id = submit_held_out(repo, store, held=breaking)
    script = SCRIPT.model_copy(update={"breaker": BreakerReport(probes=())})
    kept: list[Recording] = []
    run = carry(*seam(store), run_id, worker_of(Recording, script, kept), clock, scripted=True)
    assert run.state is RunState.PUBLISHING
    (given,) = kept[0].given
    assert "- api-held-out: held out, so its files and text are not shown" in given.showing
    assert SECRET not in given.showing
    assert HIDDEN.removeprefix("heldout/iso-tests/") not in kept[0].trees[0]
    assert all(SECRET.encode() not in data for data in kept[0].trees[0].values())
