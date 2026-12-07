"""The honest-gates faults of the handoff sequence, through the real typer app and real prepare."""

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
from test_review import make, prepare, reindex, slice_repo, tree_digest
from typer.testing import CliRunner

import relay_cli.remote_submit as remote_submit
from relay_cli.gates import approval_problems
from relay_cli.main import app
from relay_cli.options import absolute
from relay_cli.remote import ApiClient
from relay_cli.remote_submit import put_file
from relay_cli.repository import repository_problems
from relay_cli.submit import SubmitError
from relay_controller.main import main as controller
from relay_domain.bundle import BundleIndex
from repo_fixture import Repo

runner = CliRunner()


def agentctl(*arguments: str) -> tuple[int, str]:
    done = runner.invoke(app, list(arguments))
    return done.exit_code, done.output


def squashed(output: str) -> str:
    """The text on one line: no colour codes, no help-box borders, runs of space joined."""
    bare = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", bare).split())


def edit(path: Path, old: str, new: str) -> None:
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))


@pytest.fixture
def prepared(repo: Repo, tmp_path: Path) -> Path:
    slice_repo(repo)
    out = make(repo, tmp_path)
    prepare(repo, out)
    return out


def scope_unproven(
    repo: Repo, out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Make `cli-present` pass on the pinned commit, so no proof can prove it, and record that."""
    edit(out / "acceptance.json", '["test", "-s", "cli/main.txt"]', '["true"]')
    prepare(repo, out)
    assert controller(["prove", str(out), "--runner", "local", "--json"]) == 1
    proof = tmp_path / "proof.json"
    proof.write_text(capsys.readouterr().out)
    code, output = agentctl("scope", str(out), "--proof", str(proof), "--allow-unproven")
    assert code == 0, output
    prepare(repo, out)


@pytest.fixture
def unproven(
    repo: Repo, prepared: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Path:
    scope_unproven(repo, prepared, tmp_path, capsys)
    return prepared


def over_the_line(repo: Repo, out: Path) -> None:
    edit(out / "run.yaml", 'total_usd: "6.00"', 'total_usd: "27.20"')
    prepare(repo, out)


def configure_api(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (
        ("RELAY_API_URL", "http://127.0.0.1:1"),
        ("RELAY_AUTH_URL", "http://127.0.0.1:1"),
        ("RELAY_AUTH_ISSUER", "http://127.0.0.1:1"),
        ("RELAY_CLI_CLIENT_ID", "unused"),
    ):
        monkeypatch.setenv(name, value)


def queued(store: Path) -> list[str]:
    runs = store / "runs"
    return sorted(path.name for path in runs.iterdir()) if runs.is_dir() else []


# review with an unproven record


def test_review_says_an_unproven_record_did_not_prove_the_handoff(
    unproven: Path, repo: Repo, tmp_path: Path
) -> None:
    before = tree_digest(unproven)
    code, output = agentctl("review", str(unproven), "--repo", str(repo.root))
    assert code == 1, output
    flat = squashed(output)
    assert "the proof did NOT prove this handoff" in flat
    assert "scoping record is current; strengths are on each task" not in output
    assert "task cli: check cli-present passes on the pinned commit" in flat
    assert "task api: " not in output
    lines = output.splitlines()
    start = lines.index("task cli  code")
    assert lines[start + 1].startswith("  unproven: check cli-present passes")
    assert not any(line.startswith("  strength:") for line in lines[start : start + 3])
    assert "  strength: weak, " in output
    assert f"agentctl submit {unproven} --allow-unproven" in output
    document = json.loads(agentctl("review", str(unproven), "--json")[1])
    assert document["status"] == "unproven"
    assert document["exit_code"] == 1
    assert document["proof"]["proven"] is False
    assert [item["id"] for item in document["proof"]["unproven_tasks"]] == ["cli"]
    by_id = {task["id"]: task for task in document["tasks"]}
    assert by_id["cli"]["strength"] == "unproven"
    assert by_id["cli"]["unproven"] is True
    assert by_id["api"]["unproven"] is False
    assert document["agreeing"]["submit_flags"] == ["--allow-unproven"]
    assert tree_digest(unproven) == before


def test_review_help_states_the_exit_codes_it_uses() -> None:
    _, output = agentctl("review", "--help")
    flat = squashed(output)
    assert "Exit 1: prepared and current" in flat
    assert "needs_approval" in flat
    assert "status unproven" in flat
    assert "first of blocked, needs_approval, unproven" in flat
    assert "Exit 0: prepared, current, and a submit needs no flag" in flat


# submit gates


def test_a_ceiling_over_the_line_is_refused_without_the_flag_and_nothing_is_queued(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    store = tmp_path / "store"
    code, output = agentctl("submit", str(prepared), "--store", str(store))
    assert code == 1
    flat = squashed(output)
    assert "the gross ceiling is $27.20, over the $25 approval line" in flat
    assert "add --approve-ceiling 27.20" in flat
    assert queued(store) == []
    assert not (store / "inputs").exists() or not any((store / "inputs").iterdir())


@pytest.mark.parametrize("given", ["25", "$27.10", "lots"])
def test_a_wrong_amount_is_refused_and_says_both_figures(
    repo: Repo, prepared: Path, tmp_path: Path, given: str
) -> None:
    over_the_line(repo, prepared)
    store = tmp_path / "store"
    code, output = agentctl(
        "submit", str(prepared), "--store", str(store), "--approve-ceiling", given
    )
    assert code == 1
    assert "27.20" in output
    assert given in output
    assert queued(store) == []


@pytest.mark.parametrize("given", ["27.20", "$27.20", "27.2"])
def test_the_exact_amount_queues_once_and_a_resubmit_with_it_returns_the_run(
    repo: Repo, prepared: Path, tmp_path: Path, given: str
) -> None:
    over_the_line(repo, prepared)
    store = tmp_path / "store"
    first = agentctl("submit", str(prepared), "--store", str(store), "--approve-ceiling", given)
    assert first[0] == 0, first[1]
    again = agentctl("submit", str(prepared), "--store", str(store), "--approve-ceiling", given)
    assert again[0] == 0, again[1]
    assert "(already submitted)" in again[1]
    assert len(queued(store)) == 1


def test_a_flag_given_under_the_line_must_still_match(prepared: Path, tmp_path: Path) -> None:
    store = tmp_path / "store"
    code, output = agentctl(
        "submit", str(prepared), "--store", str(store), "--approve-ceiling", "5"
    )
    assert code == 1
    assert "the gross ceiling is $6.00" in output
    assert queued(store) == []
    assert agentctl("submit", str(prepared), "--store", str(store))[0] == 0
    assert len(queued(store)) == 1


def test_an_unproven_record_is_refused_without_allow_unproven(
    unproven: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    code, output = agentctl("submit", str(unproven), "--store", str(store))
    assert code == 1
    flat = squashed(output)
    assert "the proof did not prove this handoff (unproven tasks: cli)" in flat
    assert "add --allow-unproven" in flat
    assert queued(store) == []
    done = agentctl("submit", str(unproven), "--store", str(store), "--allow-unproven")
    assert done[0] == 0, done[1]
    assert len(queued(store)) == 1


def test_a_handoff_without_a_scoping_record_submits_without_flags(
    prepared: Path, tmp_path: Path
) -> None:
    store = tmp_path / "store"
    assert not (prepared / "attachments" / "scoping.json").exists()
    assert agentctl("submit", str(prepared), "--store", str(store))[0] == 0


def test_the_printed_submit_command_is_accepted_as_printed(
    repo: Repo,
    prepared: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    unproven = prepared
    edit(unproven / "run.yaml", 'total_usd: "6.00"', 'total_usd: "27.20"')
    scope_unproven(repo, unproven, tmp_path, capsys)
    document = json.loads(agentctl("review", str(unproven), "--json")[1])
    flags = document["agreeing"]["submit_flags"]
    assert flags == ["--approve-ceiling", "27.20", "--allow-unproven"]
    output = agentctl("review", str(unproven))[1]
    assert f"agentctl submit {unproven} --approve-ceiling 27.20 --allow-unproven" in output
    store = tmp_path / "store"
    assert agentctl("submit", str(unproven), "--store", str(store), *flags)[0] == 0


def test_a_ceiling_over_the_line_is_refused_on_the_cloud_path_before_any_request(
    repo: Repo, prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over_the_line(repo, prepared)
    configure_api(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the gate must decide before any request")

    monkeypatch.setattr(ApiClient, "call", fail)
    monkeypatch.setattr(ApiClient, "json", fail)
    code, output = agentctl("submit", str(prepared))
    assert code == 1
    assert "add --approve-ceiling 27.20" in squashed(output)


def test_an_unproven_record_is_refused_on_the_cloud_path_before_any_request(
    unproven: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_api(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the gate must decide before any request")

    monkeypatch.setattr(ApiClient, "call", fail)
    monkeypatch.setattr(ApiClient, "json", fail)
    code, output = agentctl("submit", str(unproven))
    assert code == 1
    assert "add --allow-unproven" in output


def test_the_cloud_path_passes_a_gate_that_is_approved(
    repo: Repo, prepared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over_the_line(repo, prepared)
    calls: list[tuple[str, str]] = []

    class StopError(Exception):
        pass

    class Recording(ApiClient):
        def json(self, method: str, path: str, **kwargs: object) -> object:
            calls.append((method, path))
            raise StopError

    with pytest.raises(StopError):
        remote_submit.submit(
            Recording("http://127.0.0.1:1", lambda: "x"), prepared, approve_ceiling="27.20"
        )
    assert calls == [("GET", "/runs/lookup")]
    calls.clear()
    with pytest.raises(SubmitError):
        remote_submit.submit(Recording("http://127.0.0.1:1", lambda: "x"), prepared)
    assert calls == []


def test_a_new_run_from_a_changed_directory_is_refused_and_says_to_prepare(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    edit(prepared / "run.yaml", 'total_usd: "27.20"', 'total_usd: "1.00"')
    store = tmp_path / "store"
    code, output = agentctl("submit", str(prepared), "--store", str(store))
    assert code == 1
    flat = squashed(output)
    assert "the directory changed since prepare: run.yaml changed since prepare" in flat
    assert f"run agentctl prepare {prepared} --repo REPO again" in flat
    assert queued(store) == []


def moved_behind_a_symlink(directory: Path, name: str, outside: Path) -> None:
    """Put the real file or directory elsewhere and leave a symlink to it under the same name."""
    outside.mkdir(parents=True, exist_ok=True)
    (directory / name).rename(outside / Path(name).name)
    (directory / name).symlink_to(outside / Path(name).name)


def test_a_listed_file_behind_a_symlink_is_refused_not_gated_open_on_the_file_store(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    moved_behind_a_symlink(prepared, "run.yaml", tmp_path / "elsewhere")
    store = tmp_path / "store"
    code, output = agentctl("submit", str(prepared), "--store", str(store))
    assert code == 1
    assert "run.yaml goes through a symlink" in output
    assert queued(store) == []


def test_a_scoping_record_behind_a_symlinked_directory_is_refused_on_the_file_store(
    unproven: Path, tmp_path: Path
) -> None:
    moved_behind_a_symlink(unproven, "attachments", tmp_path / "elsewhere")
    store = tmp_path / "store"
    code, output = agentctl("submit", str(unproven), "--store", str(store))
    assert code == 1
    assert "goes through a symlink" in output
    assert queued(store) == []


def test_a_changed_directory_is_refused_on_the_cloud_path_before_any_request(
    repo: Repo, prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over_the_line(repo, prepared)
    moved_behind_a_symlink(prepared, "run.yaml", tmp_path / "elsewhere")
    configure_api(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the gate must decide before any request")

    monkeypatch.setattr(ApiClient, "call", fail)
    monkeypatch.setattr(ApiClient, "json", fail)
    code, output = agentctl("submit", str(prepared))
    assert code == 1
    assert "run.yaml goes through a symlink" in output


def test_a_scoping_record_behind_a_symlink_is_refused_on_the_cloud_path(
    unproven: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved_behind_a_symlink(unproven, "attachments", tmp_path / "elsewhere")
    configure_api(monkeypatch)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the gate must decide before any request")

    monkeypatch.setattr(ApiClient, "call", fail)
    monkeypatch.setattr(ApiClient, "json", fail)
    code, output = agentctl("submit", str(unproven))
    assert code == 1
    assert "goes through a symlink" in output


@pytest.mark.parametrize("size", [300_000, 5 << 20])
def test_a_listed_scoping_record_that_cannot_be_read_is_refused(
    unproven: Path, tmp_path: Path, size: int
) -> None:
    record = unproven / "attachments" / "scoping.json"
    record.write_text(record.read_text() + " " * size)
    reindex(unproven)
    store = tmp_path / "store"
    code, output = agentctl("submit", str(unproven), "--store", str(store), "--allow-unproven")
    assert code == 1
    assert "the scoping record does not describe this handoff" in output
    assert queued(store) == []


def test_a_replay_on_the_file_store_answers_without_the_directory_and_changes_nothing(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    store = tmp_path / "store"
    flags = ("--approve-ceiling", "27.20")
    first = agentctl("submit", str(prepared), "--store", str(store), *flags)
    assert first[0] == 0, first[1]
    (prepared / "brief.md").write_text("changed after submit\n")
    before = tree_digest(store)
    again = agentctl("submit", str(prepared), "--store", str(store))
    assert again[0] == 0, again[1]
    assert "(already submitted)" in again[1]
    assert tree_digest(store) == before


def test_a_new_key_from_a_changed_directory_never_queues_a_run(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    store = tmp_path / "store"
    flags = ("--approve-ceiling", "27.20")
    assert agentctl("submit", str(prepared), "--store", str(store), *flags)[0] == 0
    (prepared / "brief.md").write_text("changed after submit\n")
    before = tree_digest(store)
    code, output = agentctl(
        "submit", str(prepared), "--store", str(store), "--idempotency-key", "again", *flags
    )
    assert code == 1
    assert "the directory changed since prepare" in output
    assert tree_digest(store) == before
    assert len(queued(store)) == 1


def test_the_file_store_upload_refuses_a_listed_file_behind_a_symlink(
    repo: Repo, prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import relay_cli.submit as submit_module

    monkeypatch.setattr(submit_module, "check_gates", lambda *args, **kwargs: None)
    moved_behind_a_symlink(prepared, "brief.md", tmp_path / "elsewhere")
    store = tmp_path / "store"
    code, output = agentctl("submit", str(prepared), "--store", str(store))
    assert code == 1
    assert "brief.md is a symlink or goes through one" in output
    assert queued(store) == []


def test_the_api_upload_refuses_a_listed_file_behind_a_symlink(
    prepared: Path, tmp_path: Path
) -> None:
    moved_behind_a_symlink(prepared, "brief.md", tmp_path / "elsewhere")
    index = BundleIndex.model_validate_json((prepared / "bundle.json").read_text())
    entry = next(item for item in index.files if item.path == "brief.md")
    client = ApiClient("http://127.0.0.1:1", lambda: "unused")
    signed = {"url": "http://127.0.0.1:1/never", "headers": {}}
    problem = put_file(client, prepared, "0" * 32, entry, signed, lambda seconds: None)
    assert problem == "brief.md is a symlink or goes through one"


# prepare takes the repository the handoff names


def other_repository(tmp_path: Path, name: str, remote: str | None) -> Repo:
    root = tmp_path / name
    root.mkdir()
    other = Repo(root)
    other.git("init", "--quiet")
    if remote:
        other.git("remote", "add", "origin", remote)
    other.write("README.md", "# somewhere else\n")
    other.commit("initial")
    return other


def refs(repo: Repo) -> str:
    return repo.git("for-each-ref") + repo.git("rev-parse", "HEAD")


def test_prepare_refuses_another_repository_and_writes_nothing(
    prepared: Path, repo: Repo, tmp_path: Path
) -> None:
    other = other_repository(tmp_path, "elsewhere", "git@github.com:acme/elsewhere.git")
    handoff, found = tree_digest(prepared), refs(other)
    config = (other.root / ".git" / "config").read_bytes()
    code, output = agentctl("prepare", str(prepared), "--repo", str(other.root))
    assert code != 0
    flat = squashed(output)
    assert "acme/elsewhere" in flat
    assert "OWNER/REPO" in flat
    assert "--repo" in flat
    assert tree_digest(prepared) == handoff
    assert refs(other) == found
    assert "refs/relay" not in other.git("for-each-ref")
    assert (other.root / ".git" / "config").read_bytes() == config
    assert "report:" not in output


def test_prepare_refuses_a_checkout_with_no_origin(prepared: Path, tmp_path: Path) -> None:
    other = other_repository(tmp_path, "bare-origin", None)
    handoff = tree_digest(prepared)
    code, output = agentctl("prepare", str(prepared), "--repo", str(other.root))
    assert code != 0
    assert "no origin remote" in output
    assert tree_digest(prepared) == handoff
    assert "refs/relay" not in other.git("for-each-ref")


def test_prepare_refuses_a_subdirectory_of_the_right_repository(prepared: Path, repo: Repo) -> None:
    handoff, found = tree_digest(prepared), refs(repo)
    code, output = agentctl("prepare", str(prepared), "--repo", str(repo.root / "src"))
    assert code != 0
    assert "not the top of a git work tree" in output
    assert tree_digest(prepared) == handoff
    assert refs(repo) == found


def test_prepare_refuses_a_plain_directory_inside_another_checkout(
    prepared: Path, repo: Repo
) -> None:
    inside = repo.root / "scratch"
    inside.mkdir()
    handoff, found = tree_digest(prepared), refs(repo)
    code, output = agentctl("prepare", str(prepared), "--repo", str(inside))
    assert code != 0
    assert "not the top of a git work tree" in output
    assert tree_digest(prepared) == handoff
    assert refs(repo) == found


def test_prepare_refuses_a_directory_that_is_no_checkout_at_all(
    prepared: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    handoff = tree_digest(prepared)
    code, output = agentctl("prepare", str(prepared), "--repo", str(plain))
    assert code != 0
    assert "not a git work tree" in output
    assert tree_digest(prepared) == handoff


def test_prepare_without_repo_in_another_repository_writes_nothing(
    prepared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = other_repository(tmp_path, "cwd-repo", "git@github.com:acme/cwd.git")
    monkeypatch.chdir(other.root)
    handoff, found = tree_digest(prepared), refs(other)
    code, output = agentctl("prepare", str(prepared))
    assert code != 0
    assert "acme/cwd" in output
    assert tree_digest(prepared) == handoff
    assert refs(other) == found


def test_review_refuses_a_repo_that_is_not_the_handoffs_repository(
    prepared: Path, tmp_path: Path
) -> None:
    other = other_repository(tmp_path, "elsewhere", "git@github.com:acme/elsewhere.git")
    code, output = agentctl("review", str(prepared), "--repo", str(other.root))
    assert code == 2
    flat = squashed(output)
    assert "acme/elsewhere" in flat
    assert "OWNER/REPO" in flat
    assert "YOU ARE AGREEING TO" not in output


def test_review_refuses_a_subdirectory_as_the_repo(prepared: Path, repo: Repo) -> None:
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root / "src"))
    assert code == 2
    assert "not the top of a git work tree" in squashed(output)


def test_relative_paths_from_a_third_directory_work_in_every_command(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slice_repo(repo)
    make(repo, tmp_path)
    third = tmp_path / "third"
    third.mkdir()
    monkeypatch.chdir(third)
    handoff, project = "../handoff", "../project"
    code, output = agentctl("prepare", handoff, "--repo", project)
    assert code == 0, output
    assert controller(["prove", handoff, "--runner", "local", "--json"]) in (0, 1)
    Path("proof.json").write_text(capsys.readouterr().out)
    code, output = agentctl("scope", handoff, "--proof", "proof.json", "--allow-unproven")
    assert code == 0, output
    assert f"{third}/../handoff/attachments/scoping.json" in output
    code, output = agentctl("prepare", handoff, "--repo", project)
    assert code == 0, output
    code, output = agentctl("review", handoff, "--repo", project)
    assert code in (0, 1), output
    assert f"REVIEW  {third}/../handoff" in output
    flags = json.loads(agentctl("review", handoff, "--json")[1])["agreeing"]["submit_flags"]
    code, output = agentctl("submit", handoff, "--store", "../store", *flags)
    assert code == 0, output
    assert (tmp_path / "store" / "runs").is_dir()


def test_init_resolves_a_relative_repo_and_prints_the_full_prepare_command(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "brief.md").write_text("# Goal\n\nShip it.\n")
    (spec / "spec.yaml").write_text(
        "brief: brief.md\ntasks:\n  - id: core\n    kind: code\n    goal: Add reach.\n"
        "    writable_paths: ['src/**']\n    checks: [has-reach]\n    tier: small\n"
        "    budget_usd: '1.00'\nchecks:\n  - id: has-reach\n"
        "    argv: [grep, -q, reach, src/lib.rs]\n    timeout_seconds: 30\n"
    )
    third = tmp_path / "third"
    third.mkdir()
    monkeypatch.chdir(third)
    code, output = agentctl("init", "../spec/spec.yaml", "--out", "../out", "--repo", "../project")
    assert code == 0, output
    assert f"next: agentctl prepare {third}/../out --repo {third}/../project" in output
    code, output = agentctl("prepare", "../out", "--repo", "../project")
    assert code == 0, output


def test_hints_name_the_repo_flag(prepared: Path, repo: Repo, tmp_path: Path) -> None:
    (prepared / "acceptance.json").write_text("{}")
    code, output = agentctl("review", str(prepared))
    assert code == 2
    assert f"run agentctl prepare {prepared} --repo REPO and review again" in output
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root))
    assert f"--repo {repo.root} and review again" in output
    code, output = agentctl("submit", str(prepared), "--store", str(tmp_path / "s"))
    assert code == 1
    assert f"run agentctl prepare {prepared} --repo REPO again" in output


def test_a_proof_for_another_state_says_to_prepare_with_repo(
    repo: Repo, prepared: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert controller(["prove", str(prepared), "--runner", "local", "--json"]) in (0, 1)
    proof = tmp_path / "proof.json"
    document = json.loads(capsys.readouterr().out)
    document["held_out_sha256"] = {"x": "0" * 64}
    proof.write_text(json.dumps(document))
    code, output = agentctl("scope", str(prepared), "--proof", str(proof))
    assert code == 1
    assert f"run agentctl prepare {prepared} --repo REPO, then prove" in squashed(output)


def test_the_prover_names_the_repo_flag_when_the_handoff_is_not_prepared(
    prepared: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (prepared / "stray.txt").write_text("x")
    assert controller(["prove", str(prepared), "--runner", "local"]) == 2
    assert f"run agentctl prepare {prepared.resolve()} --repo REPO" in capsys.readouterr().err


# the screen shows what the owner agrees to


def test_the_screen_lists_commands_protection_brief_and_where_a_submit_goes(
    prepared: Path, repo: Repo, tmp_path: Path
) -> None:
    code, output = agentctl("review", str(prepared), "--repo", str(repo.root))
    assert code == 0, output
    assert "runs: grep -q reach src/api.txt  (timeout 30s)" in output
    assert "runs: sh -c 'grep -q reach docs/guide.md" in output
    assert "protected: none" in output
    brief = (prepared / "brief.md").read_bytes()
    digest = hashlib.sha256(brief).hexdigest()[:12]
    assert (
        f"brief brief.md, {len(brief.split())} words, {len(brief)} bytes, sha256 {digest}" in output
    )
    assert "# Goal" not in output
    assert "Describe reach in three places" not in output
    store = tmp_path / "chosen"
    output = agentctl("review", str(prepared), "--store", str(store))[1]
    assert "a submit from this shell goes to the local store at" in output
    assert str(store) in output
    assert f"agentctl submit {prepared} --store {store}" in output


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@api.example.invalid:8443/v1/private?token=abc",
        "https://api.example.invalid/v1?token=abc",
        "https://api.example.invalid/v1#frag-secret",
        "https://:secret@api.example.invalid/v1",
    ],
)
def test_the_screen_never_prints_userinfo_query_or_fragment_of_the_url(
    prepared: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("review must not call the API")

    monkeypatch.setattr(ApiClient, "call", fail)
    monkeypatch.setattr(ApiClient, "json", fail)
    code, output = agentctl("review", str(prepared), "--api-url", url)
    assert code == 1, output
    shown_json = agentctl("review", str(prepared), "--api-url", url, "--json")[1]
    for text in (output, shown_json):
        for secret in ("secret", "token=abc", "frag-secret", "user:", "--api-url"):
            assert secret not in text
    assert "goes to the cloud API at api.example.invalid" in output
    assert "comes from this shell's settings" in squashed(output)
    assert json.loads(shown_json)["agreeing"]["submit_flags"] == []


def test_a_plain_api_url_is_repeated_in_the_printed_command(prepared: Path) -> None:
    url = "https://api.example.invalid/v1"
    output = agentctl("review", str(prepared), "--api-url", url)[1]
    assert f"agentctl submit {prepared} --api-url {url}" in output
    assert "comes from this shell's settings" not in output


def test_the_default_destination_is_the_file_store(prepared: Path) -> None:
    document = json.loads(agentctl("review", str(prepared), "--json")[1])
    found = document["where"]["destination"]
    assert found["kind"] == "store"
    assert found["path"].endswith(".relay/store")


def test_files_prepare_left_out_are_listed(repo: Repo, tmp_path: Path) -> None:
    slice_repo(repo)
    repo.write("notes/todo.txt", "later\n")
    out = make(repo, tmp_path)
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    output = agentctl("review", str(out))[1]
    assert "left out, untracked or excluded (1): notes/todo.txt" in output


def test_held_out_checks_are_marked_and_their_text_is_not_shown(repo: Repo, tmp_path: Path) -> None:
    repo.write("tests/check.sh", "exit 1\n")
    repo.commit("add the check")
    spec = tmp_path / "spec"
    (spec / "hidden" / "checks").mkdir(parents=True)
    secret = "echo case-1: expected SECRET-ANSWER\nexit 1\n"
    (spec / "hidden" / "checks" / "hidden.sh").write_text(secret)
    (spec / "brief.md").write_text("# Goal\n\nShip it.\n")
    (spec / "spec.yaml").write_text(
        "brief: brief.md\ntasks:\n  - id: core\n    kind: code\n    goal: Add reach.\n"
        "    writable_paths: ['src/**']\n    checks: [hidden, local]\n    tier: standard\n"
        "    budget_usd: '2.50'\nchecks:\n  - id: local\n    argv: [sh, tests/check.sh]\n"
        "    timeout_seconds: 20\n    protected_paths: ['tests/**']\n"
        "  - id: hidden\n    argv: [sh, checks/hidden.sh]\n    timeout_seconds: 45\n"
        "    held_out: hidden\n"
    )
    out = tmp_path / "handoff"
    made = agentctl("init", str(spec / "spec.yaml"), "--out", str(out), "--repo", str(repo.root))
    assert made[0] == 0, made[1]
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    code, output = agentctl("review", str(out))
    assert code == 0, output
    assert "runs: sh checks/hidden.sh  (held out, timeout 45s)" in output
    assert "runs: sh tests/check.sh  (timeout 20s)" in output
    assert "protected: tests/**" in output
    assert "SECRET-ANSWER" not in output
    assert "SECRET-ANSWER" not in agentctl("review", str(out), "--json")[1]


def test_control_characters_in_a_command_and_a_left_out_path_are_removed(
    repo: Repo, tmp_path: Path
) -> None:
    slice_repo(repo)
    out = make(repo, tmp_path)
    edit(out / "acceptance.json", '"grep", "-q", "reach"', '"grep", "-q", "re\\u001b[2Jach\\u0007"')
    repo.write("odd\x1b[2Jname.txt", "x\n")
    assert agentctl("prepare", str(out), "--repo", str(repo.root))[0] == 0
    output = agentctl("review", str(out))[1]
    assert "\x1b" not in output
    assert "\x07" not in output
    assert "re[2Jach" in output
    assert "odd[2Jname.txt" in output


def test_a_checkpoint_ref_is_made_for_a_clean_tree(repo: Repo, prepared: Path) -> None:
    head = repo.git("rev-parse", "HEAD")
    assert repo.git("for-each-ref", "refs/relay/checkpoints") == (
        f"{head} commit\trefs/relay/checkpoints/{head}"
    )


def test_review_over_the_line_needs_approval_and_exits_one(
    repo: Repo, prepared: Path, tmp_path: Path
) -> None:
    over_the_line(repo, prepared)
    code, output = agentctl("review", str(prepared))
    assert code == 1
    assert "the ceiling is over the approval line; submit needs --approve-ceiling" in output
    assert f"agentctl submit {prepared} --approve-ceiling 27.20" in output
    document = json.loads(agentctl("review", str(prepared), "--json")[1])
    assert document["status"] == "needs_approval"
    assert document["exit_code"] == 1
    assert document["settle"] == ["approve_ceiling"]


def test_review_states_both_when_over_the_line_and_unproven(
    repo: Repo, prepared: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(prepared / "run.yaml", 'total_usd: "6.00"', 'total_usd: "27.20"')
    scope_unproven(repo, prepared, tmp_path, capsys)
    code, output = agentctl("review", str(prepared))
    assert code == 1
    assert "submit needs --approve-ceiling" in output
    assert "submit needs --allow-unproven" in output
    document = json.loads(agentctl("review", str(prepared), "--json")[1])
    assert document["status"] == "needs_approval"
    assert document["settle"] == ["approve_ceiling", "allow_unproven"]


@pytest.mark.parametrize(
    ("given", "accepted"),
    [
        ("27.2", True),
        ("$27.20", True),
        (" 27.20 ", True),
        ("2.72e1", True),
        ("NaN", False),
        ("Infinity", False),
        ("-27.20", False),
        ("27,20", False),
        ("", False),
    ],
)
def test_the_amount_is_accepted_only_when_numerically_equal(given: str, accepted: bool) -> None:
    assert (approval_problems(Decimal("27.20"), given) == []) is accepted


@pytest.mark.parametrize(
    ("remote", "recorded"),
    [
        ("git@alias:owner/name.git", "owner/name"),
        ("ssh://git@host:22/owner/name", "owner/name"),
        ("https://host/owner/name/", "owner/name"),
        ("git@github.com:OWNER/name.git", "owner/name"),
        ("https://host/owner/name.git/", "owner/name"),
    ],
)
def test_every_common_origin_form_names_the_repository(
    repo: Repo, remote: str, recorded: str
) -> None:
    repo.git("remote", "set-url", "origin", remote)
    assert repository_problems(repo.root, recorded) == []


def test_a_linked_worktree_of_the_right_repository_is_accepted(
    prepared: Path, repo: Repo, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    repo.git("worktree", "add", "--detach", str(linked))
    code, output = agentctl("prepare", str(prepared), "--repo", str(linked))
    assert code == 0, output


def test_a_repo_reached_through_a_symlink_is_accepted(
    prepared: Path, repo: Repo, tmp_path: Path
) -> None:
    link = tmp_path / "link"
    link.symlink_to(repo.root)
    code, output = agentctl("prepare", str(prepared), "--repo", str(link))
    assert code == 0, output
    assert agentctl("review", str(prepared), "--repo", str(link))[0] == 0


def test_the_refusal_text_removes_control_characters_from_the_origin_and_the_path(
    prepared: Path, tmp_path: Path
) -> None:
    other = other_repository(tmp_path, "odd\x1b[2Jdir", "git@github.com:acme/el\x1b[2Jse.git")
    code, output = agentctl("prepare", str(prepared), "--repo", str(other.root))
    assert code != 0
    assert "\x1b" not in output
    assert "acme/el[2Jse" in output
    assert "odd[2Jdir" in output


def test_a_relative_path_keeps_its_dotdot_so_a_symlink_resolves_as_the_shell_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real" / "deep"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(real)
    monkeypatch.chdir(tmp_path)
    assert absolute(Path("link/../x")) == tmp_path / "link" / ".." / "x"
    assert absolute(Path("link/..")).resolve() == (tmp_path / "real").resolve()
