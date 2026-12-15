"""Model-written wrong implementations, taken through the real init, prepare, vet and review.
The model is a script that writes fixed files; the checks that run on them are real."""

import json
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

from relay_controller.main import main as controller
from relay_domain.vetting import VETTING_FILE, VettingRecord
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
    diff = Path(found.read[0].diff or "")
    assert diff.is_file()
    assert "-    raise NotImplementedError" in diff.read_text()
    assert "+    return max(low, min(value, high - 1))" in diff.read_text()
    assert diff.parent.parent.name == "handoff-wrong"
    text = screen(out, repo)
    assert (
        "wrong-1 (an off-by-one error at a boundary the checks may not reach) passed every" in text
    )
    assert "check: read it, diff at" in text
    assert str(diff) in text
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


def test_an_interrupted_run_writes_what_it_tried_and_spent(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = build(repo, tmp_path, ("exact",))
    with scripting(monkeypatch, THREE, interrupt=2), pytest.raises(KeyboardInterrupt):
        vet(out)
    found = recorded(out)
    assert found.stopped == "interrupted"
    assert [item.label for item in found.implementations] == ["wrong-1"]
    assert found.spent_usd == Decimal("0.02")
    assert "spent $0.02 on the wrong implementations" in capsys.readouterr().out
    assert "was interrupted after 1 attempts" in screen(out, repo)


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
    for assignment in made[0].assignments:
        seen = [
            assignment.brief,
            assignment.task.model_dump_json(),
            *(p.read_text(errors="replace") for p in assignment.tree.rglob("*") if p.is_file()),
        ]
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
