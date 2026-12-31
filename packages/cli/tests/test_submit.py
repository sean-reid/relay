import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

import relay_cli.submit as submit_module
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain import installed
from relay_domain.bundle import BundleIndex
from relay_domain.tasks import CandidateRecord
from relay_store.local import LocalStore
from repo_fixture import Repo

runner = CliRunner()


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def prepared(repo: Repo, handoff: Path) -> Path:
    (handoff / "attachments").mkdir()
    (handoff / "attachments" / "notes.pdf").write_bytes(b"%PDF-1.7 demo")
    assert prepare(handoff, repo.root).ready
    return handoff


def _submit(directory: Path, store: LocalStore, *extra: str) -> Result:
    return runner.invoke(app, ["submit", str(directory), "--store", str(store.root), *extra])


def _run_id(result: Result) -> str:
    assert result.exit_code == 0, result.output
    return result.output.split()[1]


def _runs(store: LocalStore) -> list[str]:
    runs = store.root / "runs"
    return sorted(path.name for path in runs.iterdir()) if runs.is_dir() else []


def test_a_prepared_bundle_is_stored_unchanged_and_queued(
    repo: Repo, prepared: Path, store: LocalStore, tmp_path: Path
) -> None:
    before = repo.snapshot()
    result = _submit(prepared, store)
    run = store.run(_run_id(result))
    assert result.output == f"run {run.run_id}  queued\n"
    assert repo.snapshot() == before

    index = BundleIndex.model_validate_json((prepared / "bundle.json").read_text())
    assert run.input_revision == index.content_sha256
    assert store.index(run.input_revision) == index
    for entry in index.files:
        stored = store.input_file(run.input_revision, entry.path)
        assert stored.read_bytes() == (prepared / entry.path).read_bytes()
    assert run.source_commit == repo.git("rev-parse", "HEAD")
    assert not any((store.root / "uploads").iterdir())

    clone = tmp_path / "recovered"
    bundle = store.input_file(run.input_revision, "source.bundle")
    subprocess.run(["git", "init", "--quiet", str(clone)], check=True)
    subprocess.run(
        ["git", "-C", str(clone), "fetch", "--quiet", str(bundle), "refs/*:refs/recovered/*"],
        check=True,
    )
    recovered = Repo(clone).git("show", f"{run.source_commit}:src/lib.rs")
    assert recovered == "pub fn reach() {}"


def test_submitting_again_returns_the_same_run(prepared: Path, store: LocalStore) -> None:
    first = _run_id(_submit(prepared, store))
    again = _submit(prepared, store)
    assert again.output == f"run {first}  queued  (already submitted)\n"
    assert _runs(store) == [first]

    second = _run_id(_submit(prepared, store, "--idempotency-key", "second-pass"))
    assert second != first
    assert _run_id(_submit(prepared, store, "--idempotency-key", "second-pass")) == second
    assert _runs(store) == sorted([first, second])


def test_a_key_reused_after_the_bundle_changed_is_a_conflict(
    repo: Repo, prepared: Path, store: LocalStore
) -> None:
    first = _run_id(_submit(prepared, store, "--idempotency-key", "monday"))
    (prepared / "brief.md").write_text("# Goal\n\nA different goal.\n")
    assert prepare(prepared, repo.root).ready

    conflict = _submit(prepared, store, "--idempotency-key", "monday")
    assert conflict.exit_code == 1
    assert f"idempotency key monday belongs to run {first}" in conflict.output
    assert _runs(store) == [first]

    assert _run_id(_submit(prepared, store)) != first


def test_files_changed_since_prepare_are_refused(prepared: Path, store: LocalStore) -> None:
    (prepared / "brief.md").write_text("# Goal\n\nEdited after prepare.\n")
    (prepared / "acceptance.json").unlink()
    result = _submit(prepared, store)
    assert result.exit_code == 1
    assert "the directory changed since prepare: acceptance.json is missing" in result.output
    assert "the directory changed since prepare: brief.md changed since prepare" in result.output
    assert f"run relay prepare {prepared} --repo REPO again" in result.output
    assert _runs(store) == []
    assert not (store.root / "inputs").exists()


@pytest.fixture
def ungated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the gate so the upload's own checks of the files are what refuses."""
    monkeypatch.setattr(submit_module, "check_gates", lambda *args, **kwargs: None)


def test_the_upload_refuses_files_changed_since_prepare(
    prepared: Path, store: LocalStore, ungated: None
) -> None:
    (prepared / "brief.md").write_text("# Goal\n\nEdited after prepare.\n")
    (prepared / "acceptance.json").unlink()
    result = _submit(prepared, store)
    assert result.exit_code == 1
    assert "problem: acceptance.json was removed after the bundle was prepared" in result.output
    assert "problem: brief.md changed after the bundle was prepared" in result.output
    assert f"nothing was queued; run relay prepare {prepared} --repo REPO again" in result.output
    assert _runs(store) == []
    assert not (store.root / "inputs").exists()
    assert not any((store.root / "uploads").iterdir())


def test_a_file_added_since_prepare_is_refused(prepared: Path, store: LocalStore) -> None:
    (prepared / "attachments" / "late.txt").write_text("added after prepare\n")
    (prepared / ".DS_Store").write_bytes(b"\x00")
    result = _submit(prepared, store)
    assert result.exit_code == 1
    assert "problem: attachments/late.txt was added after the bundle was prepared" in result.output
    assert ".DS_Store" not in result.output
    assert not store.root.exists()


def test_a_handoff_that_was_not_prepared_is_refused(
    repo: Repo, handoff: Path, store: LocalStore
) -> None:
    result = _submit(handoff, store)
    assert result.exit_code == 1
    assert f"problem: {handoff} has no bundle.json" in result.output

    repo.write("src/lib.rs", "changed\n")
    assert not prepare(handoff, repo.root).ready
    assert _submit(handoff, store).exit_code == 1
    assert not store.root.exists()


def test_an_index_edited_to_match_edited_files_still_fails_verification(
    prepared: Path, store: LocalStore
) -> None:
    index = json.loads((prepared / "bundle.json").read_text())
    index["manifest_sha256"] = "0" * 64
    (prepared / "bundle.json").write_text(json.dumps(index))
    result = _submit(prepared, store)
    assert result.exit_code == 1
    assert "problem: run.yaml does not have the manifest hash the index records" in result.output
    assert _runs(store) == []


def test_a_malformed_key_is_refused(prepared: Path, store: LocalStore) -> None:
    result = _submit(prepared, store, "--idempotency-key", "two words")
    assert result.exit_code == 1
    assert "printable characters with no spaces" in result.output
    assert not store.root.exists()


def test_status_and_report_read_the_submitted_run(prepared: Path, store: LocalStore) -> None:
    run_id = _run_id(_submit(prepared, store))
    where = ["--store", str(store.root)]

    status = runner.invoke(app, ["status", run_id[:8], *where])
    assert status.exit_code == 0, status.output
    assert status.output.startswith(
        "0 of 3 tasks done, $0.00 of $20.00, next: uv run relay run "
        f"{run_id} --month-limit-usd AMOUNT --store {store.root}\n"
        f"run        {run_id}\nstate      queued (version 1)\n"
    )
    assert "  lean-proof  not started\n" in status.output

    markdown = runner.invoke(app, ["report", run_id, *where])
    assert markdown.exit_code == 0, markdown.output
    assert markdown.output.startswith(f"# Run {run_id}\n")
    assert "| `attachments/notes.pdf` | 13 |" in markdown.output
    assert "| ready | queued | the owner submitted this exact revision |" in markdown.output
    assert runner.invoke(app, ["report", run_id, *where]).output == markdown.output

    data = json.loads(runner.invoke(app, ["report", run_id, "--json", *where]).output)
    assert data["run"]["run_id"] == run_id
    index = json.loads((prepared / "bundle.json").read_text())
    shown = [entry for entry in index["files"] if not entry["path"].startswith("heldout/")]
    assert data["inputs"] == index | {
        "files": shown,
        "held_out_files": len(index["files"]) - len(shown),
    }
    assert len(shown) < len(index["files"])
    assert [event["new_state"] for event in data["events"]] == ["queued"]


def test_an_unknown_run_is_an_error_not_a_traceback(store: LocalStore) -> None:
    for command in ("status", "report"):
        result = runner.invoke(app, [command, "0000aaaa", "--store", str(store.root)])
        assert result.exit_code == 2
        assert "no run 0000aaaa" in result.output


def test_the_store_location_comes_from_the_environment(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_STORE", str(tmp_path / "elsewhere"))
    run_id = _run_id(runner.invoke(app, ["submit", str(prepared)]))
    assert (tmp_path / "elsewhere" / "runs" / run_id / "run.json").is_file()
    assert runner.invoke(app, ["status", run_id]).exit_code == 0


def test_an_upload_that_fails_midway_leaves_nothing_behind(
    prepared: Path, store: LocalStore, ungated: None
) -> None:
    (prepared / "brief.md").unlink()
    (prepared / "brief.md").mkdir()
    result = _submit(prepared, store)
    assert result.exit_code == 1
    assert "brief.md" in result.output
    assert not any((store.root / "uploads").iterdir())
    assert _runs(store) == []


def test_a_replay_answers_from_the_store_whatever_the_directory_holds_now(
    prepared: Path, store: LocalStore
) -> None:
    first = _run_id(_submit(prepared, store))
    (prepared / "brief.md").write_text("# Goal\n\nEdited without preparing again.\n")
    assert _run_id(_submit(prepared, store)) == first
    stored = store.input_file(store.run(first).input_revision, "brief.md")
    assert stored.read_text() == "# Goal\n\nImplement the reachability API.\n"


def test_a_damaged_run_record_is_reported_in_one_line(prepared: Path, store: LocalStore) -> None:
    run_id = _run_id(_submit(prepared, store))
    (store.root / "runs" / run_id / "run.json").write_text('{"run_id": 7}')
    result = runner.invoke(app, ["status", run_id, "--store", str(store.root)])
    assert result.exit_code == 2
    assert result.output.startswith(
        f"run {run_id} is damaged: some of what is saved for it cannot be read: "
    )
    assert result.output.count("\n") == 1


def test_status_and_report_say_when_nothing_is_integrated(
    prepared: Path, store: LocalStore
) -> None:
    run_id = _run_id(_submit(prepared, store))
    where = ["--store", str(store.root)]
    source = "1" * 40
    store.save_candidate(
        CandidateRecord(schema_version="1.0", run_id=run_id, base_commit=source, head=source)
    )

    status = runner.invoke(app, ["status", run_id, *where])
    assert "change     nothing added yet\n" in status.output
    assert source not in status.output.split("change     ")[1]

    markdown = runner.invoke(app, ["report", run_id, *where])
    assert f"- Nothing has been integrated yet; the source commit is `{source}`\n" in (
        markdown.output
    )
    assert "on top of" not in markdown.output


@pytest.mark.parametrize(("wheel", "spelled"), [(False, "uv run relay run"), (True, "relay run")])
def test_status_hints_at_the_command_as_it_is_run_here(
    prepared: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch, wheel: bool, spelled: str
) -> None:
    run_id = _run_id(_submit(prepared, store))
    monkeypatch.setattr(installed, "from_wheel", lambda: wheel)
    status = runner.invoke(app, ["status", run_id, "--store", str(store.root)])
    assert status.exit_code == 0, status.output
    assert f", next: {spelled} {run_id} " in status.output.splitlines()[0]
