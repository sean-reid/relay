"""Single edits to a reference solution, taken through the real init, prepare, vet and review.
The model is a script that answers with fixed edits; the checks that run on each edit are real."""

import json
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from mutate_support import (
    BODY,
    HANGS,
    LOWER,
    NO_BUILD,
    REFERENCE,
    SPACING,
    UPPER,
    UPPER_RULE,
    build,
    edit,
    proposing,
)
from vet_wrong_support import HIDDEN, agentctl, prepare

from relay_controller.main import main as controller
from relay_controller.mutate_prompt import ProposalError, SpendCapError
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_mutate import MutatedTask
from repo_fixture import Repo


def vet(out: Path, root: Path, *flags: str) -> int:
    return controller(["vet", str(out), "--mutate-reference", str(root), *flags])


def recorded(out: Path) -> MutatedTask:
    (found,) = VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).mutated
    return found


def screen(out: Path, repo: Repo) -> str:
    prepare(out, repo)
    return " ".join(agentctl("review", str(out), "--repo", str(repo.root))[1].split())


def outcomes(found: MutatedTask) -> dict[str, str]:
    return {item.label: item.outcome for item in found.mutations}


def test_a_reference_that_fails_a_check_stops_the_command_and_names_the_check(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    (root / "src/clamp.py").write_text(
        REFERENCE.replace("min(value, high)", "min(value, high - 1)")
    )
    with proposing(monkeypatch, [UPPER]) as model:
        assert vet(out, root) == 5
    assert model.asked == []
    assert "check upper does not pass the reference" in capsys.readouterr().err
    assert not (out / VETTING_FILE).exists()


def test_a_check_with_a_known_hole_gives_a_survivor_and_closing_the_hole_removes_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER, LOWER]) as model:
        assert vet(out, root) == 0
    found = recorded(out)
    assert outcomes(found) == {"mutation-1": "survived", "mutation-2": "rejected"}
    assert found.mutations[1].rejected_by == "basic"
    (survivor,) = found.survivors
    assert (survivor.file, survivor.rule) == ("src/clamp.py", UPPER_RULE)
    diff = out.parent / (survivor.diff or "")
    assert "+    return max(low, min(value, high + 1))" in diff.read_text()
    assert found.model == "claude-opus-5-5"
    assert found.spent_usd == Decimal("0.10")
    assert len(model.asked) == 1
    text = screen(out, repo)
    assert "mutations: 2 run, 1 rejected, 1 survived, 0 did not build, 0 timed out" in text
    assert f'mutation-1 in src/clamp.py breaks "{UPPER_RULE}" and passes every check' in text
    assert survivor.diff
    assert survivor.diff in text

    closed, root = build(repo, tmp_path / "closed", ("basic", "upper"))
    with proposing(monkeypatch, [UPPER, LOWER]):
        assert vet(closed, root) == 0
    assert outcomes(recorded(closed)) == {"mutation-1": "rejected", "mutation-2": "rejected"}
    assert recorded(closed).mutations[0].rejected_by == "upper"
    assert recorded(closed).survivors == ()


def test_an_edit_that_only_breaks_formatting_is_not_counted_as_rejected(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"), formatted=True)
    spaced = tmp_path / "spaced"
    shutil.copytree(repo.root / "scripts", spaced / "scripts")
    (spaced / "src").mkdir()
    (spaced / "src/clamp.py").write_text(REFERENCE.replace(BODY, BODY.rstrip("\n") + "   \n"))
    format_check = [sys.executable, "scripts/format_check.py"]
    assert subprocess.run(format_check, cwd=spaced, check=False).returncode == 1
    with proposing(monkeypatch, [SPACING]):
        assert vet(out, root) == 0
    found = recorded(out)
    assert outcomes(found) == {"mutation-1": "survived"}
    assert (found.counted, found.ignored) == (("basic", "upper"), ("fmt",))
    assert "check fmt" not in " ".join(found.mutations[0].detail.split())
    with proposing(monkeypatch, [SPACING]):
        assert vet(out, root, "--mutate-model", "claude-sonnet-5-5", "--mutate-also", "fmt") == 0
    again = recorded(out)
    assert outcomes(again) == {"mutation-1": "rejected"}
    assert again.mutations[0].rejected_by == "fmt"


def test_a_check_the_owner_skips_never_counts(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    with proposing(monkeypatch, [UPPER, LOWER]):
        assert vet(out, root, "--mutate-skip", "upper") == 0
    found = recorded(out)
    assert outcomes(found) == {"mutation-1": "survived", "mutation-2": "rejected"}
    assert (found.counted, found.ignored) == (("basic",), ("upper",))


def test_each_kind_of_edit_lands_in_its_own_count(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    twice = edit("(", "(", file="src/clamp.py")
    proposals = [
        UPPER,
        NO_BUILD,
        HANGS,
        twice | {"new": "[", "old": "("},
        edit(BODY, "    return 0\n", file="tests/test_basic.py"),
        edit(BODY, "    return 0\n", rule="The result is always zero."),
        edit("this text is not there", "x"),
        edit(BODY, BODY),
        UPPER,
        "not an object",
    ]
    with proposing(monkeypatch, proposals):
        assert vet(out, root, "--mutate-seconds", "4") == 0
    found = recorded(out)
    assert outcomes(found) == {
        "mutation-1": "rejected",
        "mutation-2": "did_not_build",
        "mutation-3": "timed_out",
    }
    assert found.proposed == 10
    assert found.dropped.model_dump() == {
        "malformed": 1,
        "out_of_scope": 1,
        "not_found": 1,
        "ambiguous": 1,
        "unchanged": 1,
        "unquoted": 1,
        "repeated": 1,
    }
    assert found.cut == "none"
    text = screen(out, repo)
    assert "3 run, 1 rejected, 0 survived, 1 did not build, 1 timed out" in text
    assert "7 of 10 proposals dropped" in text


def test_nothing_of_a_held_out_check_reaches_the_model_or_the_record(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",), held=True)
    leak = root / "checks"
    leak.mkdir()
    (leak / "boundary.py").write_text(f"# {HIDDEN}\n")
    with proposing(monkeypatch, [UPPER]) as model:
        assert vet(out, root) == 0
    (asked,) = model.asked
    for text in (asked["prompt"], asked["system"]):
        for secret in (HIDDEN, "boundary", "held-boundary", "checks/boundary.py"):
            assert secret not in text
    assert "1 further checks are held out and cannot be shown" in asked["prompt"]
    assert "tests/test_basic.py" not in asked["prompt"]
    record = (out / VETTING_FILE).read_text()
    for secret in (HIDDEN, "held-boundary", "checks/boundary.py"):
        assert secret not in record
    found = recorded(out)
    assert found.counted == ("basic", "boundary")
    assert outcomes(found) == {"mutation-1": "rejected"}
    assert found.mutations[0].rejected_by == "boundary"


def test_a_plain_rerun_keeps_the_result_and_a_changed_input_discards_it(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER], [UPPER, LOWER], [UPPER]) as model:
        assert vet(out, root) == 0
        before = (out / VETTING_FILE).read_text()
        assert vet(out, root) == 0
        assert controller(["vet", str(out)]) == 0
        assert (out / VETTING_FILE).read_text() == before
        assert len(model.asked) == 1
        (root / "src/clamp.py").write_text(REFERENCE + "\n\nVALUE = 1\n")
        assert vet(out, root) == 0
    assert len(model.asked) == 2
    assert recorded(out).inputs != json.loads(before)["mutated"][0]["inputs"]


def test_the_limits_say_so_when_they_cut_the_work_short(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER, LOWER, UPPER | {"new": "min(value, high + 2))"}]):
        assert vet(out, root, "--mutate-max", "2") == 0
    found = recorded(out)
    assert (found.cut, found.not_run, len(found.mutations)) == ("count", 1, 2)
    assert "stopped at the mutation limit after 2 mutations" in screen(out, repo)

    with proposing(monkeypatch, [HANGS, HANGS | {"new": "    while True:\n        continue\n"}]):
        assert vet(out, root, "--mutate-task-seconds", "1", "--mutate-jobs", "1") == 0
    timed = recorded(out)
    assert (timed.cut, timed.not_run) == ("time", 1)
    assert outcomes(timed) == {"mutation-1": "timed_out"}
    assert "stopped at the time limit" in screen(out, repo)


def test_a_proposal_that_cannot_fit_the_spend_cap_is_recorded_and_costs_nothing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, SpendCapError("too large")) as model:
        assert vet(out, root, "--mutate-spend-usd", "0.05") == 0
    found = recorded(out)
    assert (found.cut, found.spent_usd, found.mutations) == ("spend", Decimal("0"), ())
    assert model.asked[0]["limit_usd"] == Decimal("0.05")
    assert "stopped at the spend cap" in screen(out, repo)


def test_a_failed_proposal_writes_no_mutations_and_the_exit_says_so(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, ProposalError("the provider refused the request")):
        assert vet(out, root) == 3
    assert "task clamp: no mutations: the provider refused the request" in capsys.readouterr().err
    assert VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).mutated == ()


def test_survivors_never_block_and_a_reply_with_no_list_counts_as_one_dropped_proposal(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, "I could not think of any."):
        assert vet(out, root) == 0
    found = recorded(out)
    assert (found.proposed, found.dropped.malformed, found.mutations) == (1, 1, ())
    assert found.spent_usd == Decimal("0.10")


def test_without_the_flag_nothing_is_asked_and_the_review_shows_nothing(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, _ = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER]) as model:
        assert controller(["vet", str(out)]) == 0
    assert model.asked == []
    assert "mutations" not in screen(out, repo)
    assert VettingRecord.model_validate_json((out / VETTING_FILE).read_text()).mutated == ()


def test_without_a_provider_key_it_refuses_and_writes_nothing(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from relay_controller import vet_main, vet_mutate_main
    from relay_controller.checks import LOCAL

    out, root = build(repo, tmp_path, ("basic",))
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY", raising=False)
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(vet_mutate_main, "container_runner", lambda sandboxes, handoff: LOCAL)
    assert vet(out, root) == 4
    assert "cannot propose mutations" in capsys.readouterr().err
    assert not (out / VETTING_FILE).exists()
