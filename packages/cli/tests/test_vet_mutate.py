"""Single edits to a reference solution, taken through the real init, prepare, vet and review.
The model is a script that answers with fixed edits; the checks that run on each edit are real."""

import json
import shutil
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from mutate_support import (
    BODY,
    HANGS,
    LINTED,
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
from vet_wrong_support import HIDDEN, agentctl, prepare, scripting

from relay_controller.main import main as controller
from relay_controller.mutate_prompt import ProposalError, SpendCapError
from relay_controller.mutate_reference import read_reference
from relay_controller.prove_fakes import targets
from relay_controller.prove_handoff import load_handoff
from relay_domain.vetting import VETTING_FILE, VettingRecord
from relay_domain.vetting_mutate import MutatedTask
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import run_app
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
    assert "+    return max(low, min(value, high + 1))" in (survivor.patch or "")
    assert not survivor.patch_cut
    assert found.model == "claude-opus-5-5"
    assert found.spent_usd == Decimal("0.10")
    assert len(model.asked) == 1
    text = screen(out, repo)
    assert "mutations: 2 run, 1 rejected, 1 survived, 0 did not build, 0 timed out" in text
    assert f'mutation-1 in src/clamp.py breaks "{UPPER_RULE}" and passes every check' in text
    assert "+ return max(low, min(value, high + 1))" in text

    closed, root = build(repo, tmp_path / "closed", ("basic", "upper"))
    with proposing(monkeypatch, [UPPER, LOWER]):
        assert vet(closed, root) == 0
    assert outcomes(recorded(closed)) == {"mutation-1": "rejected", "mutation-2": "rejected"}
    assert recorded(closed).mutations[0].rejected_by == "upper"
    assert recorded(closed).survivors == ()


def test_a_second_run_on_one_handoff_leaves_the_first_runs_survivors_in_its_record(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    first = tmp_path / "first-record.json"
    with proposing(monkeypatch, [UPPER]):
        assert vet(out, root) == 0
    shutil.copy(out / VETTING_FILE, first)
    second = edit("min(value, high))", "min(value, high + 2))")
    with proposing(monkeypatch, [second]):
        assert vet(out, root, "--mutate-model", "claude-sonnet-5-5") == 0
    (kept,) = VettingRecord.model_validate_json(first.read_text()).mutated
    (latest,) = recorded(out).survivors
    assert kept.model == "claude-opus-5-5"
    assert "high + 1" in (kept.survivors[0].patch or "")
    assert "high + 2" in (latest.patch or "")
    assert not list(tmp_path.glob("*.vet-mutate"))


def test_an_unquoted_proposal_keeps_its_rule_in_the_record(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    reworded = edit("min(value, high))", "min(value, high + 1))", "The result stays under the cap.")
    with proposing(monkeypatch, [reworded, LOWER]):
        assert vet(out, root) == 0
    found = recorded(out)
    assert found.dropped.unquoted == 1
    assert found.unquoted == ("The result stays under the cap.",)


def test_an_interrupted_pass_keeps_the_dropped_quotes_it_had_read(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_controller.vet_mutate import MutateAttack

    out, root = build(repo, tmp_path, ("basic",))
    reworded = edit("min(value, high))", "min(value, high + 1))", "The result stays under the cap.")

    def interrupted(self: MutateAttack, *args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(MutateAttack, "_one", interrupted)
    with proposing(monkeypatch, [UPPER, reworded]), pytest.raises(KeyboardInterrupt):
        vet(out, root)
    found = recorded(out)
    assert found.cut == "interrupted"
    assert (found.proposed, found.dropped.unquoted, found.not_run) == (2, 1, 1)
    assert found.unquoted == ("The result stays under the cap.",)


def test_an_oversized_record_cuts_the_patches_before_it_drops_a_task(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_controller import vet_main, vet_mutate_main

    long = edit("min(value, high))", "min(value, high + 1))  # " + "x" * 900)
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [long]):
        assert vet(out, root) == 0
    full = len((out / VETTING_FILE).read_bytes())
    assert len(recorded(out).survivors[0].patch or "") > 800
    (out / VETTING_FILE).unlink()
    monkeypatch.setattr(vet_main, "VETTING_MAX_BYTES", full - 400)
    monkeypatch.setattr(vet_mutate_main, "task_bytes", lambda mutations: 1)
    with proposing(monkeypatch, [long]):
        assert vet(out, root) == 0
    (survivor,) = recorded(out).survivors
    assert survivor.patch_cut
    assert len(survivor.patch or "") == 300
    assert len((out / VETTING_FILE).read_bytes()) <= full - 400


def test_control_characters_in_a_survivors_patch_do_not_reach_the_review_screen(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    escaped = edit("min(value, high))", "min(value, high + 1))  # \x1b[31mred\x07")
    with proposing(monkeypatch, [escaped]):
        assert vet(out, root) == 0
    assert "\x1b" in (recorded(out).survivors[0].patch or "")
    text = screen(out, repo)
    assert "red" in text
    assert "\x1b" not in text
    assert "\x07" not in text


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
    (root / "checks").mkdir()
    (root / "checks/boundary.py").write_text(f"# {HIDDEN}\n")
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
    assert (
        "task clamp: mutations left out: the provider refused the request"
        in capsys.readouterr().err
    )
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


def test_a_key_that_is_only_in_the_env_file_reaches_the_model(
    repo: Repo, tmp_path: Path, env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_controller import vet_main, vet_mutate_main
    from relay_controller.checks import LOCAL

    out, root = build(repo, tmp_path, ("basic",))
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "placeholder")
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY")
    env_file.parent.mkdir(mode=0o700, exist_ok=True)
    env_file.write_text("RELAY_PROVIDER_API_KEY=only-in-the-file\n")
    env_file.chmod(0o600)
    monkeypatch.setattr(vet_main, "available", lambda: True)
    monkeypatch.setattr(vet_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(vet_mutate_main, "container_runner", lambda sandboxes, handoff: LOCAL)
    fake = FakeUpstream()
    fake.responder = lambda body: [{"type": "text", "text": "[]"}]
    with run_app(fake.app) as port:
        assert vet(out, root, "--provider-base", f"http://127.0.0.1:{port}") == 0
    (sent,) = fake.sent()
    assert "only-in-the-file" in " ".join(sent["headers"].values())


def test_a_value_above_the_limit_is_refused_before_anything_runs() -> None:
    with pytest.raises(SystemExit) as stopped:
        controller(["vet", "somewhere", "--mutate-reference", "ref", "--mutate-max", "51"])
    assert stopped.value.code == 2
    with pytest.raises(SystemExit):
        controller(["vet", "somewhere", "--mutate-reference", "ref", "--mutate-max", "0"])


def test_a_check_that_is_no_test_runner_never_counts_though_it_fails_the_stubs(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",), lint=True)
    with proposing(monkeypatch, [LINTED]):
        assert vet(out, root) == 0
    found = recorded(out)
    assert (found.counted, found.ignored) == (("basic",), ("lint",))
    assert outcomes(found) == {"mutation-1": "survived"}
    with proposing(monkeypatch, [LINTED]):
        assert vet(out, root, "--mutate-also", "lint") == 0
    assert recorded(out).mutations[0].rejected_by == "lint"
    text = screen(out, repo)
    assert "counted: basic, lint" in text
    assert "ignored: none" in text


def test_a_task_with_nothing_that_counts_is_listed_as_left_out(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER]) as model:
        assert vet(out, root, "--mutate-skip", "basic") == 0
    assert model.asked == []
    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    assert record.mutated == ()
    assert [(item.task, item.reason) for item in record.omitted] == [
        ("clamp", "no check of the task counts: none fails as a test at the pinned commit")
    ]
    assert "mutations: left out: no check of the task counts" in screen(out, repo)


def test_a_failing_reference_stops_the_command_before_the_wrong_implementations_spend(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    (root / "src/clamp.py").write_text(
        REFERENCE.replace("min(value, high)", "min(value, high - 1)")
    )
    with scripting(monkeypatch, [None]) as made, proposing(monkeypatch, [UPPER]) as model:
        assert vet(out, root, "--wrong-implementations") == 5
    assert [item.assignments for item in made] == []
    assert model.asked == []


def test_a_wrong_implementation_pass_that_stops_early_says_the_reference_was_skipped(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with (
        scripting(monkeypatch, [None], interrupt=1),
        proposing(monkeypatch, [UPPER]) as model,
        pytest.raises(KeyboardInterrupt),
    ):
        vet(out, root, "--wrong-implementations")
    assert model.asked == []
    assert (
        "--mutate-reference was skipped: the wrong-implementation pass stopped early"
        in capsys.readouterr().err
    )
    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    assert [item.task for item in record.omitted] == ["clamp"]


def test_a_changed_limit_or_context_list_discards_a_finished_result_and_the_review_names_the_reference(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER], [UPPER], [UPPER]) as model:
        assert vet(out, root) == 0
        assert vet(out, root, "--mutate-max", "29") == 0
        assert len(model.asked) == 2
        assert recorded(out).max_mutations == 29
        context = out / "context.json"
        context.write_text(context.read_text() + " ")
        prepare(out, repo)
        assert vet(out, root, "--mutate-max", "29") == 0
        assert len(model.asked) == 3
    assert f"against: {root}" in screen(out, repo)


def test_a_result_is_dropped_on_a_plain_rerun_when_its_reference_has_changed(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    with proposing(monkeypatch, [UPPER]):
        assert vet(out, root) == 0
    assert controller(["vet", str(out)]) == 0
    assert len(recorded(out).mutations) == 1
    (root / "src/clamp.py").write_text(REFERENCE + "\n\nVALUE = 1\n")
    assert controller(["vet", str(out)]) == 0
    record = VettingRecord.model_validate_json((out / VETTING_FILE).read_text())
    assert record.mutated == ()


def test_a_file_a_check_holds_out_inside_a_writable_path_is_neither_read_nor_shown(
    repo: Repo, tmp_path: Path
) -> None:
    out, root = build(repo, tmp_path, ("basic",), held=True)
    (root / "src/secret_helper.py").write_text(f"# {HIDDEN}\n")
    handoff = load_handoff(out)
    landed = {"boundary": {"src/secret_helper.py": root / "src/secret_helper.py"}}
    held = replace(handoff, held_out={**handoff.held_out, **landed})
    assert "src/secret_helper.py" in read_reference(root, handoff).files
    assert "src/secret_helper.py" not in read_reference(root, held).files
    task = held.manifest.tasks[0]
    definitions = [held.acceptance.check(name) for name in task.acceptance_checks]
    paths = ["src/clamp.py", "src/secret_helper.py"]
    assert targets(task, definitions, [], paths, handoff.held_out) == paths
    assert targets(task, definitions, [], paths, held.held_out) == ["src/clamp.py"]


@pytest.mark.parametrize(
    ("error", "code"), [(RuntimeError("no image"), 3), (KeyboardInterrupt(), None)]
)
def test_a_failure_while_the_reference_runs_removes_the_containers_and_exits_broke(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    code: int | None,
) -> None:
    from relay_controller import vet_mutate_main
    from relay_controller.vet_mutate import MutateAttack

    out, root = build(repo, tmp_path, ("basic",))
    removed: list[bool] = []

    def failing(self: MutateAttack) -> None:
        raise error

    monkeypatch.setattr(MutateAttack, "prepare", failing)
    monkeypatch.setattr(vet_mutate_main, "remove_ours", lambda: removed.append(True))
    with proposing(monkeypatch, [UPPER]) as model:
        if code is None:
            with pytest.raises(KeyboardInterrupt):
                vet(out, root)
        else:
            assert vet(out, root) == code
    assert removed == [True]
    assert model.asked == []
    if code is not None:
        assert "cannot prepare the mutations: RuntimeError: no image" in capsys.readouterr().err


def test_an_early_stop_keeps_the_left_out_tasks_the_earlier_record_listed(
    repo: Repo, tmp_path: Path
) -> None:
    from relay_controller.vet_mutate_main import Mutating
    from relay_domain.vetting_mutate import Omitted

    out, _ = build(repo, tmp_path, ("basic",))
    task = load_handoff(out).manifest.tasks[0]
    older = (Omitted(task="elsewhere", reason="no room"), Omitted(task="clamp", reason="old"))
    result = Mutating((), older, None, [task]).skip("the proof attempts stopped early")
    assert [(item.task, item.reason) for item in result.omitted] == [
        ("elsewhere", "no room"),
        ("clamp", "the proof attempts stopped early"),
    ]
    assert [(item.task, item.reason) for item in Mutating((), older).skip("x").omitted] == [
        ("elsewhere", "no room"),
        ("clamp", "old"),
    ]
