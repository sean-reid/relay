import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.bundle import BundleIndex, SourceRecord
from relay_domain.loading import load_yaml
from repo_fixture import OWNERS, Repo


def test_a_clean_checkout_prepares_a_complete_bundle(repo: Repo, handoff: Path) -> None:
    head = repo.git("rev-parse", "HEAD")
    before = repo.snapshot()
    result = prepare(handoff, repo.root)
    assert result.problems == []
    assert result.ready
    assert repo.snapshot()[0] == before[0]

    assert load_yaml((handoff / "run.yaml").read_text())["source"]["commit"] == head
    assert f"run.yaml: source.commit set to {head}" in result.warnings
    record = SourceRecord.model_validate_json((handoff / "source.json").read_text())
    assert (record.commit, record.checkpoint, record.excluded_paths) == (head, False, ())
    bundle = (handoff / "source.bundle").read_bytes()
    assert hashlib.sha256(bundle).hexdigest() == record.source_bundle_sha256

    index = BundleIndex.model_validate_json((handoff / "bundle.json").read_text())
    assert [entry.path for entry in index.files] == [
        "acceptance.json",
        "brief.md",
        "context.json",
        "decisions.jsonl",
        "heldout/lean/challenges/Reachability.lean",
        "run.yaml",
        "source.bundle",
        "source.json",
    ]
    report = json.loads((handoff / "preflight.json").read_text())
    assert report["ready"] is True
    assert report["run"]["gross_ceiling_usd"] == "20.00"
    assert report["run"]["needs_run_approval"] is False
    assert report["run"]["publication"] == "auto_merge_after_checks"
    assert report["bundle"]["content_sha256"] == index.content_sha256
    markdown = (handoff / "preflight.md").read_text()
    assert "Ready to submit." in markdown
    assert (
        "- Publication: relay opens the pull request after checks and does not merge it" in markdown
    )


def test_preparing_again_gives_the_same_bundle(repo: Repo, handoff: Path) -> None:
    first = prepare(handoff, repo.root).index
    second = prepare(handoff, repo.root).index
    assert first is not None
    assert first == second


def test_a_dirty_checkout_is_rejected_with_the_missing_choices(repo: Repo, handoff: Path) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert result.problems == [
        "src/lib.rs has uncommitted changes; pass --include src/lib.rs to capture them "
        "or --exclude src/lib.rs to leave them out"
    ]
    assert not (handoff / "bundle.json").exists()
    assert not (handoff / "source.bundle").exists()
    report = json.loads((handoff / "preflight.json").read_text())
    assert (report["ready"], report["problems"]) == (False, result.problems)


def test_selected_dirty_work_is_bundled_as_a_checkpoint(repo: Repo, handoff: Path) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    repo.write("scratch.txt", "not part of this\n")
    digest = hashlib.sha256(b"pub fn reach() { todo!() }\n").hexdigest()
    context = json.loads((handoff / "context.json").read_text())
    context["tasks"]["rust-implementation"][0]["sha256"] = digest
    (handoff / "context.json").write_text(json.dumps(context))

    result = prepare(handoff, repo.root, include=("src/lib.rs",), owner_emails=OWNERS)
    assert result.problems == []
    record = SourceRecord.model_validate_json((handoff / "source.json").read_text())
    assert record.checkpoint
    assert record.captured_paths == ("src/lib.rs",)
    assert record.excluded_paths == ("scratch.txt",)
    assert record.base_commit == repo.git("rev-parse", "HEAD")
    assert load_yaml((handoff / "run.yaml").read_text())["source"]["commit"] == record.commit


def test_context_must_match_the_captured_source(repo: Repo, handoff: Path) -> None:
    context = json.loads((handoff / "context.json").read_text())
    context["tasks"]["rust-implementation"][0]["sha256"] = "0" * 64
    context["tasks"]["rust-implementation"].append({"path": "src/gone.rs", "sha256": "1" * 64})
    context["tasks"]["other-task"] = []
    (handoff / "context.json").write_text(json.dumps(context))
    assert prepare(handoff, repo.root).problems == [
        "context names unknown task other-task",
        "context for rust-implementation: src/lib.rs changed since its hash was recorded",
        "context for rust-implementation: src/gone.rs is not in the source commit",
    ]


def test_an_open_decision_blocks_the_handoff(repo: Repo, handoff: Path) -> None:
    extra = {"id": "error-type", "summary": "Result or panic on a missing node?", "status": "open"}
    with (handoff / "decisions.jsonl").open("a") as file:
        file.write(json.dumps(extra) + "\n")
    result = prepare(handoff, repo.root)
    assert result.problems == [
        "decision error-type is still open: Result or panic on a missing node?"
    ]
    assert json.loads((handoff / "preflight.json").read_text())["unresolved_decisions"] == [
        "error-type"
    ]


def test_attachments_are_hashed_and_stray_files_are_refused(repo: Repo, handoff: Path) -> None:
    (handoff / "attachments").mkdir()
    (handoff / "attachments" / "notes.pdf").write_bytes(b"%PDF-1.7 demo")
    result = prepare(handoff, repo.root)
    assert result.ready
    assert result.index is not None
    assert "attachments/notes.pdf" in [entry.path for entry in result.index.files]
    first = result.index.content_sha256

    (handoff / "attachments" / "notes.pdf").write_bytes(b"%PDF-1.7 edited")
    edited = prepare(handoff, repo.root).index
    assert edited is not None
    assert edited.content_sha256 != first

    (handoff / "stray.txt").write_text("left here by accident\n")
    (handoff / "attachments" / "link").symlink_to("/etc/hosts")
    assert prepare(handoff, repo.root).problems == [
        "attachments/link is a symlink; bundles hold plain files",
        "stray.txt is not part of a bundle; move it under attachments/ or remove it",
    ]


def test_a_missing_bundle_file_is_named(repo: Repo, handoff: Path) -> None:
    (handoff / "acceptance.json").unlink()
    (handoff / "brief.md").unlink()
    (handoff / "decisions.jsonl").unlink()
    assert prepare(handoff, repo.root).problems == [
        "acceptance.json: is missing",
        "brief.md is missing",
        "decisions.jsonl is missing",
    ]


def test_a_thin_verification_reserve_is_a_warning_not_a_refusal(repo: Repo, handoff: Path) -> None:
    result = prepare(handoff, repo.root)
    assert result.ready
    assert any("under the usual 15 percent" in warning for warning in result.warnings)


def test_the_command_exits_by_readiness(repo: Repo, handoff: Path) -> None:
    runner = CliRunner()
    ready = runner.invoke(app, ["prepare", str(handoff), "--repo", str(repo.root)])
    assert ready.exit_code == 0, ready.output
    assert "ready  content sha256 " in ready.output

    repo.write("src/lib.rs", "changed\n")
    dirty = runner.invoke(app, ["prepare", str(handoff), "--repo", str(repo.root)])
    assert dirty.exit_code == 1
    assert "problem: src/lib.rs has uncommitted changes" in dirty.output

    fixed = runner.invoke(
        app, ["prepare", str(handoff), "--repo", str(repo.root), "--exclude", "src/lib.rs"]
    )
    assert fixed.exit_code == 0, fixed.output
    assert runner.invoke(app, ["prepare", str(repo.root)]).exit_code == 2


def test_a_failed_run_removes_the_outputs_of_an_earlier_good_one(repo: Repo, handoff: Path) -> None:
    assert prepare(handoff, repo.root).ready
    assert (handoff / "bundle.json").exists()
    repo.write("src/lib.rs", "changed after the first prepare\n")
    assert not prepare(handoff, repo.root).ready
    for name in ("bundle.json", "source.json", "source.bundle"):
        assert not (handoff / name).exists(), name
    assert json.loads((handoff / "preflight.json").read_text())["ready"] is False


def test_unusual_untracked_names_do_not_break_the_record(repo: Repo, handoff: Path) -> None:
    repo.write("pages/[id].tsx", "x\n")
    repo.write("caf\u00e9.md", "x\n")
    result = prepare(handoff, repo.root)
    assert result.problems == []
    record = SourceRecord.model_validate_json((handoff / "source.json").read_text())
    assert record.excluded_paths == ("caf\u00e9.md", "pages/[id].tsx")


@pytest.mark.parametrize(
    "name", ["brief.md", "Run.yaml", "attachments/notes.pdf", "sub/out.bundle"]
)
def test_the_source_bundle_has_one_name_and_never_replaces_a_file(
    repo: Repo, handoff: Path, name: str
) -> None:
    (handoff / "attachments").mkdir()
    (handoff / "attachments" / "notes.pdf").write_bytes(b"%PDF-1.7 keep me")
    text = (handoff / "run.yaml").read_text()
    (handoff / "run.yaml").write_text(
        text.replace("source_bundle: source.bundle", f"source_bundle: {name}")
    )
    assert prepare(handoff, repo.root).problems == [
        "run.yaml: source.source_bundle is source.bundle, the file prepare writes"
    ]
    assert (handoff / "brief.md").read_text().startswith("# Goal")
    assert (handoff / "run.yaml").is_file()
    assert (handoff / "attachments" / "notes.pdf").read_bytes() == b"%PDF-1.7 keep me"


def test_an_invalid_manifest_still_clears_an_earlier_bundle(repo: Repo, handoff: Path) -> None:
    assert prepare(handoff, repo.root).ready
    (handoff / "run.yaml").write_text("schema_version: [unclosed\n")
    assert not prepare(handoff, repo.root).ready
    for name in ("bundle.json", "source.json", "source.bundle"):
        assert not (handoff / name).exists(), name


def test_finder_metadata_is_not_a_stray_file(repo: Repo, handoff: Path) -> None:
    (handoff / ".DS_Store").write_bytes(b"\x00\x00")
    result = prepare(handoff, repo.root)
    assert result.ready
    assert result.index is not None
    assert ".DS_Store" not in [entry.path for entry in result.index.files]


def test_a_commit_key_elsewhere_in_the_manifest_is_not_rewritten(repo: Repo, handoff: Path) -> None:
    text = (
        (handoff / "run.yaml")
        .read_text()
        .replace(
            'goal: "Implement the agreed finite-state reachability API."',
            'goal: "Implement the API; see commit: 2222222222222222222222222222222222222222 for the sketch."',
        )
    )
    (handoff / "run.yaml").write_text(text)
    result = prepare(handoff, repo.root)
    assert result.ready
    after = (handoff / "run.yaml").read_text()
    assert "see commit: 2222222222222222222222222222222222222222 for the sketch." in after


def test_a_directory_that_is_not_a_repository_is_an_error_not_a_traceback(
    handoff: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = CliRunner().invoke(app, ["prepare", str(handoff), "--repo", str(plain)])
    assert result.exit_code == 1
    assert "not a git work tree" in result.output


def test_a_command_check_with_no_protected_paths_is_a_warning(repo: Repo, handoff: Path) -> None:
    assert not any(
        "protects no paths" in warning for warning in prepare(handoff, repo.root).warnings
    )
    path = handoff / "acceptance.json"
    checks = json.loads(path.read_text())
    del checks["checks"][0]["protected_paths"]
    path.write_text(json.dumps(checks))
    result = prepare(handoff, repo.root)
    assert result.ready
    assert (
        "check rust-tests runs a command and protects no paths, so nothing pins the files it runs"
    ) in result.warnings


def _set_program(handoff: Path, program: str) -> None:
    path = handoff / "acceptance.json"
    checks = json.loads(path.read_text())
    checks["checks"][0]["argv"] = [program, "--version"]
    path.write_text(json.dumps(checks))


def test_a_check_program_missing_from_path_is_a_warning(repo: Repo, handoff: Path) -> None:
    _set_program(handoff, "relay-no-such-program")
    result = prepare(handoff, repo.root)
    assert result.ready
    assert (
        "check rust-tests runs relay-no-such-program, which is not on this PATH; "
        "relay-controller prove --runner local will not be able to start it"
    ) in result.warnings


def test_a_check_program_found_on_path_is_not_a_warning(
    repo: Repo, handoff: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "relay-test-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    _set_program(handoff, "relay-test-tool")
    result = prepare(handoff, repo.root)
    assert not any("not on this PATH" in warning for warning in result.warnings)


def test_a_check_program_given_as_a_path_is_not_looked_up_on_path(
    repo: Repo, handoff: Path
) -> None:
    _set_program(handoff, "./relay-no-such-program")
    result = prepare(handoff, repo.root)
    assert not any("not on this PATH" in warning for warning in result.warnings)


def test_a_task_that_could_write_nothing_is_refused(repo: Repo, handoff: Path) -> None:
    path = handoff / "run.yaml"
    path.write_text(
        path.read_text().replace('writable_paths: ["src/**"]', 'writable_paths: ["tests/**"]')
    )
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert result.problems == [
        "every writable path of task rust-implementation is protected by its own checks, "
        "so it could write nothing"
    ]


def test_a_task_that_may_only_write_reserved_paths_is_refused(repo: Repo, handoff: Path) -> None:
    path = handoff / "run.yaml"
    path.write_text(
        path.read_text().replace(
            'writable_paths: ["src/**"]', 'writable_paths: [".github/**", "CHANGELOG.md"]'
        )
    )
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert result.problems == [
        "every writable path of task rust-implementation is reserved, so it could write nothing"
    ]


def test_the_command_warns_when_a_task_may_write_another_tasks_protected_path(
    repo: Repo, handoff: Path
) -> None:
    path = handoff / "run.yaml"
    path.write_text(
        path.read_text().replace(
            'writable_paths: ["docs/**", "paper/**"]', 'writable_paths: ["docs/**", "tests/**"]'
        )
    )
    done = CliRunner().invoke(app, ["prepare", str(handoff), "--repo", str(repo.root)])
    assert done.exit_code == 0, done.output
    assert (
        "warning: task documentation may write tests/**, which check rust-tests protects, "
        "so the task's candidate will be refused if it does"
    ) in done.output


def test_the_owner_address_comes_from_the_flag_or_the_environment(
    repo: Repo, handoff: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write("src/lib.rs", "pub fn reach() { todo!() }\n")
    args = ["prepare", str(handoff), "--repo", str(repo.root), "--include", "src/lib.rs"]
    monkeypatch.delenv("RELAY_OWNER_EMAIL", raising=False)
    refused = CliRunner().invoke(app, args)
    assert refused.exit_code == 1
    assert "no --owner-email is set" in refused.output
    assert repo.git("for-each-ref", "refs/relay/checkpoints") == ""

    wrong = CliRunner().invoke(app, [*args, "--owner-email", "other@x.test"])
    assert "fixture@example.invalid, which is not an --owner-email address" in wrong.output

    monkeypatch.setenv("RELAY_OWNER_EMAIL", "other@x.test, fixture@example.invalid")
    assert "problem:" not in CliRunner().invoke(app, args).output.replace("problem: context", "")


def escalate(handoff: Path, pool: str | None, **block: str) -> None:
    run = load_yaml((handoff / "run.yaml").read_text())
    run["execution"]["escalation"] = {"to": "top-code@1", **block}
    if pool is not None:
        run["budget"]["escalation_model_usd"] = pool
    (handoff / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))


def test_the_escalation_pool_is_part_of_the_ceiling_and_has_its_own_line(
    repo: Repo, handoff: Path
) -> None:
    escalate(handoff, "6.00", task_budget_usd="4.00")
    result = prepare(handoff, repo.root)
    assert result.problems == []
    run = json.loads((handoff / "preflight.json").read_text())["run"]
    assert run["gross_ceiling_usd"] == "26.00"
    assert run["needs_run_approval"] is True
    assert run["escalation"] == {
        "pool_usd": "6.00",
        "to": "top-code@1",
        "task_budget_usd": "4.00",
    }
    lines = (handoff / "preflight.md").read_text().splitlines()
    ceiling = lines.index("- Gross ceiling $26.00 (above $25, needs approval)")
    assert lines[ceiling + 1] == "- Escalation pool $6.00 for top-code@1, $4.00 per task"


def test_a_handoff_without_the_block_shows_the_ceiling_and_money_it_always_did(
    repo: Repo, handoff: Path
) -> None:
    assert prepare(handoff, repo.root).problems == []
    run = json.loads((handoff / "preflight.json").read_text())["run"]
    assert (run["gross_ceiling_usd"], run["needs_run_approval"]) == ("20.00", False)
    assert "escalation" not in run
    assert "Escalation pool" not in (handoff / "preflight.md").read_text()


@pytest.mark.parametrize(
    ("pool", "block", "problem"),
    [
        (None, {}, "execution.escalation needs a positive budget.escalation_model_usd"),
        ("1.00", {}, "the escalation pool is smaller than the budget of one escalated task"),
        (
            "12.00",
            {"to": "giant-code@1"},
            "execution.escalation names the route policy giant-code@1",
        ),
    ],
)
def test_prepare_refuses_a_bad_escalation_block(
    repo: Repo, handoff: Path, pool: str | None, block: dict[str, str], problem: str
) -> None:
    escalate(handoff, pool, **block)
    result = prepare(handoff, repo.root)
    assert not result.ready
    assert any(problem in item for item in result.problems), result.problems


def test_a_task_already_on_the_target_tier_is_a_warning_not_a_problem(
    repo: Repo, handoff: Path
) -> None:
    escalate(handoff, "12.00", to="grounded-writing@1")
    result = prepare(handoff, repo.root)
    assert result.problems == []
    mine = [w for w in result.warnings if "will not escalate" in w]
    assert "task documentation already runs on grounded-writing@1 and will not escalate" in mine
    assert all(
        "cannot escalate to grounded-writing@1, which is not a code tier" in w
        for w in mine
        if not w.startswith("task documentation")
    )


def test_a_documentation_task_beside_code_tasks_is_warned_with_the_true_reason(
    repo: Repo, handoff: Path
) -> None:
    escalate(handoff, "12.00")
    result = prepare(handoff, repo.root)
    assert result.problems == []
    mine = [w for w in result.warnings if "will not escalate" in w]
    assert mine == [
        "task documentation runs on grounded-writing@1, which is not a code tier "
        "and will not escalate"
    ]


def test_a_task_dearer_than_the_target_is_warned_with_the_true_reason(
    repo: Repo, handoff: Path
) -> None:
    escalate(handoff, "12.00", to="small-code@1")
    mine = [w for w in prepare(handoff, repo.root).warnings if "will not escalate" in w]
    assert any("runs on standard-code@1, dearer than small-code@1" in w for w in mine)


def test_prepare_refuses_a_task_budget_under_one_request_and_names_the_least(
    repo: Repo, handoff: Path
) -> None:
    run = load_yaml((handoff / "run.yaml").read_text())
    run["tasks"][0]["model_budget_usd"] = "0.349999999"
    (handoff / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
    result = prepare(handoff, repo.root)
    assert not result.ready
    [problem] = result.problems
    assert problem.startswith("task rust-implementation model_budget_usd is 0.349999999")
    assert "standard-code@1" in problem
    assert "it must be at least 0.35" in problem
    run["tasks"][0]["model_budget_usd"] = "0.35"
    (handoff / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
    assert prepare(handoff, repo.root).problems == []


def test_prepare_refuses_an_escalation_task_budget_under_one_request(
    repo: Repo, handoff: Path
) -> None:
    escalate(handoff, "6.00", task_budget_usd="0.699999999")
    result = prepare(handoff, repo.root)
    assert not result.ready
    [problem] = result.problems
    assert problem.startswith("execution.escalation.task_budget_usd is 0.699999999")
    assert "it must be at least 0.70" in problem
