"""Model-written wrong implementations, taken through the real init, prepare, vet and review.
The model is a script that writes fixed files; the checks that run on them are real."""

import json
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from vet_wrong_support import (
    HARD_CODED,
    HIDDEN,
    MISSED_LOW,
    NO_DESCRIBE,
    OFF_BY_ONE,
    agentctl,
    build,
    prepare,
    scripting,
)

from relay_controller import vet_main, vet_wrong, vet_wrong_main
from relay_controller.main import main as controller
from relay_controller.prove_handoff import load_handoff
from relay_controller.vet_attack import Tried
from relay_controller.vet_wrong import task_bytes, wrong_key
from relay_domain.vetting import VETTING_FILE, VettedStatement, VettingRecord
from relay_domain.vetting_wrong import WrongTask
from repo_fixture import Repo

THREE: list[str | dict[str, str] | None] = [OFF_BY_ONE, MISSED_LOW, HARD_CODED]


def vet(out: Path, *flags: str) -> int:
    return controller(["vet", str(out), "--wrong-implementations", *flags])


def recorded(out: Path) -> WrongTask:
    (found,) = VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).wrong
    return found


def screen(out: Path, repo: Repo) -> str:
    prepare(out, repo)
    return " ".join(agentctl("review", str(out), "--repo", str(repo.root))[1].split())


def checks_of(found: WrongTask) -> dict[str, Any]:
    return {item.id: item.rejects for item in found.checks}


def test_a_check_that_rejects_every_wrong_implementation_reads_clean(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE):
        assert vet(out) == 0
    found = recorded(out)
    assert [item.verdict for item in found.implementations] == ["rejected"] * 3
    exact = checks_of(found)["exact"]
    assert (exact.rejected, exact.total, exact.accepted) == (3, 3, ())
    assert found.weak == ()
    assert found.unproven is None
    assert found.spent_usd == Decimal("0.06")
    text = screen(out, repo)
    assert "3 written, 3 rejected by a check (spent $0.06)" in text
    assert "written wrong: rejects 3/3" in text
    assert "WEAK" not in text


def test_a_check_that_passes_a_wrong_implementation_another_check_rejects_reads_weak(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "upper", "exact"))
    with scripting(monkeypatch, THREE):
        assert vet(out) == 0
    found = recorded(out)
    seen = checks_of(found)
    assert (seen["basic"].rejected, seen["basic"].accepted) == (1, ("wrong-1", "wrong-3"))
    assert (seen["upper"].rejected, seen["upper"].accepted) == (1, ("wrong-2", "wrong-3"))
    assert seen["exact"].accepted == ()
    assert sorted(item.id for item in found.weak) == ["basic", "upper"]
    assert found.unproven is None
    text = screen(out, repo)
    assert "check basic command not proven written wrong: rejects 1/3, WEAK" in text
    assert "check exact command not proven written wrong: rejects 3/3 runs:" in text
    assert "check basic passes wrong-1 (an off-by-one error" in text
    assert "that upper rejects, so it reads WEAK" in text
    assert "reads UNPROVEN" not in text


def test_a_sole_check_that_passes_what_only_a_guard_rejects_leaves_the_task_unproven(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "guard"), guards=("guard",))
    with scripting(monkeypatch, [NO_DESCRIBE, MISSED_LOW, HARD_CODED]):
        assert vet(out) == 0
    found = recorded(out)
    assert found.unproven is not None
    assert (found.unproven.label, found.unproven.rejected_by) == ("wrong-1", ("guard",))
    assert [item.id for item in found.weak] == ["basic"]
    assert checks_of(found)["guard"].accepted == ("wrong-2",)
    text = screen(out, repo)
    assert "reads UNPROVEN" in text
    assert (
        "wrong-1 (an off-by-one error at a boundary the checks may not reach) passes every" in text
    )


def test_an_implementation_every_check_passes_is_for_the_owner_to_read_and_counts_against_no_check(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    found = recorded(out)
    assert [item.verdict for item in found.implementations] == ["read_it"] * 3
    assert found.checks == ()
    assert found.weak == ()
    assert found.unproven is None
    diff = out.parent / (found.read[0].diff or "")
    assert diff.is_file()
    assert "-    raise NotImplementedError" in diff.read_text()
    assert "+    return max(low, min(value, high - 1))" in diff.read_text()
    assert diff.parent.parent.name == "handoff.vet-wrong"
    text = screen(out, repo)
    assert (
        "wrong-1 (an off-by-one error at a boundary the checks may not reach) passed every" in text
    )
    assert "check: read it, diff at" in text
    assert (found.read[0].diff or "") in text
    assert "WEAK" not in text


def test_the_spend_cap_stops_the_attempts_and_the_record_keeps_what_was_spent(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE, spend="0.30") as made:
        assert vet(out) == 0
    budgets = [item.task.model_budget_usd for item in made[0].assignments]
    assert budgets == [Decimal("0.133333"), Decimal("0.05")]
    found = recorded(out)
    assert found.stopped == "cap"
    assert found.limit_usd == Decimal("0.40")
    assert len(found.implementations) == 2
    assert found.spent_usd == Decimal("0.60")
    assert "stopped at the spend cap after 2 attempts and $0.60" in screen(out, repo)


def test_a_lower_cap_is_taken_from_its_own_flag(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE) as made:
        assert vet(out, "--wrong-spend-usd", "0.09") == 0
    budgets = [item.task.model_budget_usd for item in made[0].assignments]
    assert budgets == [Decimal("0.03"), Decimal("0.035"), Decimal("0.05")]
    assert recorded(out).limit_usd == Decimal("0.09")


def test_an_interrupted_run_writes_what_it_tried_and_the_spend_of_the_attempt_in_flight(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("exact",))
    cost = Tried(None, 2, Decimal("0.05"), "interrupted", True)
    with scripting(monkeypatch, THREE, interrupt=2, cost=cost), pytest.raises(KeyboardInterrupt):
        vet(out)
    found = recorded(out)
    assert found.stopped == "interrupted"
    assert [item.label for item in found.implementations] == ["wrong-1", "wrong-2"]
    assert found.implementations[1].made is False
    assert found.implementations[1].estimated is True
    assert found.spent_usd == Decimal("0.07")
    assert "spent $0.07 on the wrong implementations" in capsys.readouterr().out
    text = screen(out, repo)
    assert "was interrupted after 2 attempts and up to $0.07" in text
    assert "(spent up to $0.07)" in text


def test_an_interrupt_in_the_first_attempt_still_writes_its_spend(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    cost = Tried(None, 1, Decimal("0.04"), "interrupted")
    with scripting(monkeypatch, THREE, interrupt=1, cost=cost), pytest.raises(KeyboardInterrupt):
        vet(out)
    found = recorded(out)
    assert [item.label for item in found.implementations] == ["wrong-1"]
    assert found.spent_usd == Decimal("0.04")
    assert found.estimated is False


def test_an_attempt_with_no_candidate_or_a_test_edit_is_listed_as_not_made(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    edits_a_test = {"src/clamp.py": OFF_BY_ONE, "tests/exact.py": "import sys\nsys.exit(0)\n"}
    with scripting(monkeypatch, [None, edits_a_test, MISSED_LOW]):
        assert vet(out) == 0
    found = recorded(out)
    first, second, third = found.implementations
    assert (first.made, first.verdict, first.detail) == (
        False,
        "not_made",
        "the model wrote nothing",
    )
    assert first.spent_usd == Decimal("0.02")
    assert (second.made, second.detail) == (
        False,
        "the candidate changes files it may not: tests/exact.py",
    )
    assert third.verdict == "rejected"
    assert checks_of(found)["exact"].total == 1


def test_nothing_of_a_held_out_check_reaches_the_model_and_the_check_still_runs(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "upper"), held="boundary-edge")
    with scripting(monkeypatch, [HARD_CODED, OFF_BY_ONE, MISSED_LOW]) as made:
        assert vet(out) == 0
    assert len(made[0].trees) == 3
    assert all("tests/basic.py" in files for files in made[0].trees)
    for assignment, files in zip(made[0].assignments, made[0].trees, strict=True):
        seen = [assignment.brief, assignment.task.model_dump_json(), *files.values(), *files]
        for text in seen:
            for secret in (HIDDEN, "boundary-edge", "checks/boundary-edge.py", "held-boundary"):
                assert secret not in text
        assert "1 more checks are held out and cannot be shown" in assignment.brief
    found = recorded(out)
    hard = found.implementations[0]
    assert hard.passed_by == ("basic", "upper")
    assert hard.rejected_by == ("boundary-edge",)
    record = (out / VETTING_FILE).read_text()
    for secret in (HIDDEN, "held-boundary", "checks/boundary-edge.py"):
        assert secret not in record


def test_a_plain_rerun_keeps_the_result_and_a_changed_acceptance_file_discards_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
        before = (out / VETTING_FILE).read_text()
        assert vet(out) == 0
        assert controller(["vet", str(out)]) == 0
    assert [len(item.assignments) for item in made] == [3, 0]
    assert (out / VETTING_FILE).read_text() == before
    prepare(out, repo)
    path = out / "acceptance.json"
    document = json.loads(path.read_text())
    document["checks"][0]["timeout_seconds"] = 61
    path.write_text(json.dumps(document))
    prepare(out, repo)
    stale = agentctl("review", str(out), "--repo", str(repo.root), "--json")[1]
    assert json.loads(stale)["vetting"]["state"] == "stale"
    assert (
        "Not vetted; run relay-controller vet again."
        in agentctl("review", str(out), "--repo", str(repo.root))[1]
    )
    with scripting(monkeypatch, THREE) as again:
        assert vet(out) == 0
    assert len(again[0].assignments) == 3
    assert recorded(out).key != json.loads(before)["wrong"][0]["key"]


def test_a_capped_result_is_not_kept_when_the_cap_changes(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE, spend="0.30"):
        assert vet(out) == 0
    with scripting(monkeypatch, THREE) as made:
        assert vet(out, "--wrong-spend-usd", "0.90") == 0
    assert len(made[0].assignments) == 3
    assert recorded(out).stopped == "none"


def test_without_the_flag_no_model_is_asked_and_the_review_shows_nothing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE) as made:
        assert controller(["vet", str(out)]) == 0
    assert made == []
    assert "wrong code" not in screen(out, repo)
    assert VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).wrong == ()


def test_without_a_provider_key_it_refuses_and_writes_nothing(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from relay_controller import vet_main, vet_wrong_main
    from relay_controller.checks import LOCAL

    out = build(repo, tmp_path, ("exact",))
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY", raising=False)
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(vet_wrong_main, "container_runner", lambda sandboxes, handoff: LOCAL)
    assert vet(out) == 4
    assert "cannot write wrong implementations" in capsys.readouterr().err
    assert not (out / VETTING_FILE).exists()


def test_a_candidate_with_many_long_paths_and_a_noisy_detail_is_recorded_with_its_spend(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    deep = "src/" + "/".join("d" * 100 for _ in range(4)) + "/module.py"
    many = {f"src/part{i}.py": "VALUE = 1\n" for i in range(25)} | {deep: "VALUE = 2\n"}
    written: list[str | dict[str, str] | None] = [many, None, OFF_BY_ONE]
    with scripting(monkeypatch, written):
        assert vet(out) == 0
    found = recorded(out)
    first = found.implementations[0]
    assert first.made
    assert len(first.files) == 10
    assert first.more_files == 16
    assert all(len(path) <= 120 for path in first.files)
    assert found.spent_usd == Decimal("0.06")


def test_a_detail_with_control_characters_is_cleaned_and_keeps_the_spend(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, [None, None, None]):

        def noisy(self: Any, assignment: Any) -> Tried:
            return Tried(None, 1, Decimal("0.03"), "bad \x1b[31m\x00 text\x7f\nmore")

        monkeypatch.setattr("vet_wrong_support.Scripted.__call__", noisy)
        assert vet(out) == 0
    found = recorded(out)
    assert {item.detail for item in found.implementations} == {"bad [31m text more"}
    assert found.spent_usd == Decimal("0.09")


def test_a_file_a_guard_runs_is_not_one_the_model_may_change(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",), sh_guard=True)
    edits = {"src/clamp.py": OFF_BY_ONE, "scripts/guard.sh": "exit 0\n# edited\n"}
    with scripting(monkeypatch, [edits, OFF_BY_ONE, MISSED_LOW]):
        assert vet(out) == 0
    first = recorded(out).implementations[0]
    assert first.made is False
    assert first.detail == "the candidate changes files it may not: scripts/guard.sh"


def test_a_task_whose_checks_are_all_held_out_shows_the_model_no_check_id(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, (), held="boundary-edge")
    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
    for assignment in made[0].assignments:
        assert assignment.task.acceptance_checks == ()
        assert "boundary-edge" not in assignment.task.model_dump_json()
        assert "boundary-edge" not in assignment.brief
    assert recorded(out).implementations[0].rejected_by == ("boundary-edge",)


def test_a_sibling_that_is_a_handoff_or_a_link_is_never_written_and_old_diffs_go(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    stale = tmp_path / "handoff.vet-wrong" / "clamp"
    stale.mkdir(parents=True)
    (stale / "wrong-9.diff").write_text("old\n")
    (stale / "wrong-1.diff").write_text("older\n")
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert not (stale / "wrong-9.diff").exists()
    assert "older" not in (stale / "wrong-1.diff").read_text()
    shutil.rmtree(tmp_path / "handoff.vet-wrong")
    (out / VETTING_FILE).unlink()

    (tmp_path / "handoff.vet-wrong").mkdir()
    (tmp_path / "handoff.vet-wrong" / "bundle.json").write_text("{}\n")
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert [item.diff for item in recorded(out).implementations] == [None] * 3
    assert sorted(p.name for p in (tmp_path / "handoff.vet-wrong").iterdir()) == ["bundle.json"]
    shutil.rmtree(tmp_path / "handoff.vet-wrong")
    (out / VETTING_FILE).unlink()

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "handoff.vet-wrong").symlink_to(elsewhere)
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert list(elsewhere.iterdir()) == []
    assert "no diff was kept" in screen(out, repo)


def test_the_diff_path_in_the_record_is_relative_to_the_handoffs_parent(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert recorded(out).implementations[0].diff == "handoff.vet-wrong/clamp/wrong-1.diff"
    assert str(tmp_path) not in (out / VETTING_FILE).read_text()


def test_a_record_with_no_room_for_a_task_spends_nothing_and_a_record_that_overflows_drops_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("exact",))
    assert controller(["vet", str(out)]) == 0
    base = len((out / VETTING_FILE).read_bytes())
    monkeypatch.setattr(vet_main, "VETTING_MAX_BYTES", base + 100)
    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
    assert made[0].assignments == []
    assert "not trying task clamp: the vetting record has no room for it" in capsys.readouterr().err

    monkeypatch.setattr(vet_wrong_main, "task_bytes", lambda checks: 1)
    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
    assert len(made[0].assignments) == 3
    err = capsys.readouterr().err
    assert "leaving out the wrong implementations of task clamp" in err
    assert VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).wrong == ()
    assert not (tmp_path / "handoff.vet-wrong" / "clamp").exists()


def test_the_review_screen_says_each_finding_about_wrong_code_once(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "upper", "exact"))
    with scripting(monkeypatch, THREE):
        assert vet(out) == 0
    text = screen(out, repo)
    assert text.count("so it reads WEAK") == 2
    assert text.count("check basic passes wrong-1") == 1


def test_two_checks_that_fail_now_with_only_one_passing_leave_the_task_proven(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic", "exact", "guard"), guards=("guard",))
    with scripting(monkeypatch, [NO_DESCRIBE, MISSED_LOW, HARD_CODED]):
        assert vet(out) == 0
    found = recorded(out)
    assert found.implementations[0].rejected_by == ("exact", "guard")
    assert [item.id for item in found.weak] == ["basic"]
    assert found.unproven is None
    assert "reads UNPROVEN" not in screen(out, repo)


def keys(out: Path) -> str:
    return wrong_key(load_handoff(out, (VETTING_FILE,)), "clamp")


def test_the_kept_result_is_discarded_when_the_brief_a_held_out_file_or_the_commit_changes(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("exact",), held="boundary-edge")
    before = keys(out)
    held = next(out.rglob("boundary-edge.py"))
    held.write_text(held.read_text() + "# changed\n")
    prepare(out, repo)
    after_held = keys(out)
    assert after_held != before
    (out / "brief.md").write_text("# Goal\n\nClamp a value into a range.\n")
    prepare(out, repo)
    after_brief = keys(out)
    assert after_brief not in (before, after_held)

    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
        assert vet(out) == 0
    assert [len(item.assignments) for item in made] == [3, 0]
    repo.write("src/other.py", "VALUE = 1\n")
    repo.commit("add a file")
    again = tmp_path / "again"
    code, output = agentctl(
        "init", str(tmp_path / "spec" / "spec.yaml"), "--out", str(again), "--repo", str(repo.root)
    )
    assert code == 0, output
    prepare(again, repo)
    assert keys(again) != after_brief


def test_a_proof_run_that_stopped_early_says_the_wrong_implementations_were_skipped(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("exact",))

    def stopped(*_: object, **__: object) -> None:
        raise OSError("the disk is full")

    with scripting(monkeypatch, THREE) as made:
        monkeypatch.setattr(
            vet_main,
            "statements",
            lambda handoff, run: (VettedStatement(task="clamp", evaluated=False),),
        )
        monkeypatch.setattr(vet_main, "_tried", stopped)
        assert controller(["vet", str(out), "--try-proofs", "--wrong-implementations"]) == 3
    assert made == []
    assert "--wrong-implementations was skipped: the proof attempts stopped early" in (
        capsys.readouterr().err
    )


def test_a_link_at_the_diff_or_its_task_directory_is_never_written_through(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    victim = elsewhere / "victim.txt"
    victim.write_text("keep\n")
    root = tmp_path / "handoff.vet-wrong"
    (root / "clamp").mkdir(parents=True)
    (root / "clamp" / "wrong-1.diff").symlink_to(victim)
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert victim.read_text() == "keep\n"
    diffs = [item.diff for item in recorded(out).implementations]
    assert diffs[0] is None
    assert diffs[1:] == [
        "handoff.vet-wrong/clamp/wrong-2.diff",
        "handoff.vet-wrong/clamp/wrong-3.diff",
    ]
    shutil.rmtree(root)
    (out / VETTING_FILE).unlink()

    root.mkdir()
    (root / "clamp").symlink_to(elsewhere)
    (elsewhere / "wrong-9.diff").write_text("keep\n")
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert sorted(p.name for p in elsewhere.iterdir()) == ["victim.txt", "wrong-9.diff"]
    assert [item.diff for item in recorded(out).implementations] == [None] * 3


def test_a_sibling_that_is_another_handoff_keeps_every_diff_it_holds(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    other = tmp_path / "handoff.vet-wrong"
    (other / "clamp").mkdir(parents=True)
    (other / "bundle.json").write_text("{}\n")
    (other / "clamp" / "wrong-9.diff").write_text("theirs\n")
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    assert (other / "clamp" / "wrong-9.diff").read_text() == "theirs\n"


def test_room_for_one_of_two_tasks_attempts_exactly_one(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("exact",), twice=True)
    assert controller(["vet", str(out)]) == 0
    base = len((out / VETTING_FILE).read_bytes())
    one = task_bytes(1)
    monkeypatch.setattr(vet_main, "VETTING_MAX_BYTES", base + one + one // 2)
    with scripting(monkeypatch, [*THREE, *THREE]) as made:
        assert vet(out) == 0
    assert len(made[0].assignments) == 3
    assert {a.task.id for a in made[0].assignments} == {
        "clamp-wrong-1",
        "clamp-wrong-2",
        "clamp-wrong-3",
    }
    assert "not trying task clamp-two: the vetting record has no room for it" in (
        capsys.readouterr().err
    )
    assert [
        item.task
        for item in VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).wrong
    ] == ["clamp"]


def test_a_task_with_more_checks_than_a_record_lists_is_skipped_before_any_spend(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("basic", "upper", "exact"))
    monkeypatch.setattr(vet_wrong, "MAX_CHECKS", 2)
    with scripting(monkeypatch, THREE) as made:
        assert vet(out) == 0
    assert made[0].assignments == []
    assert (
        "wrong implementations skipped: the task has more than 2 checks" in capsys.readouterr().err
    )


def test_the_review_names_the_diff_by_its_full_path(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = build(repo, tmp_path, ("basic",))
    with scripting(monkeypatch, [OFF_BY_ONE, HARD_CODED, OFF_BY_ONE]):
        assert vet(out) == 0
    prepare(out, repo)
    data = json.loads(agentctl("review", str(out), "--repo", str(repo.root), "--json")[1])
    (task,) = [item for item in data["tasks"] if item["id"] == "clamp"]
    where = str((tmp_path / "handoff.vet-wrong" / "clamp" / "wrong-1.diff").resolve())
    assert task["wrong"]["read"][0]["diff"] == where
    assert any(where in line for line in task["wrong"]["flags"])
    assert recorded(out).read[0].diff == "handoff.vet-wrong/clamp/wrong-1.diff"
