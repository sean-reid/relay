"""The authoring record through a real init, prepare, prove, scope, prepare, review and submit."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_scope import SPEC, agentctl, prove, scope

from relay_cli import authoring
from relay_cli.authoring import _blob_lines, _blobs, _run_by, _visible_lines
from relay_cli.init_spec import HandoffSpec
from relay_domain.authoring import (
    AUTHORING_FILE,
    AUTHORING_STATE_FILE,
    AuthoringRecord,
    AuthoringState,
)
from relay_domain.bundle import INDEX_FILE
from relay_store.attachment import write_attachment
from relay_store.backend import file_backend
from relay_store.gitio import GitError
from repo_fixture import Repo

HIDDEN = {
    "id": "hidden",
    "argv": ["sh", "checks/hidden.sh"],
    "timeout_seconds": 30,
    "held_out": "hidden",
}
WIDE = {
    "id": "wide",
    "argv": ["sh", "tests/second.sh", "uv.lock", "tests/more", "tests/second.sh::case"],
    "timeout_seconds": 30,
}
HELD_SCRIPT = "echo case-1: expected 2\nexit 1\n"


def plan() -> dict[str, Any]:
    tasks = [dict(task) for task in SPEC["tasks"]]
    tasks[0]["checks"] = [*tasks[0]["checks"], "hidden", "wide"]
    return SPEC | {"tasks": tasks, "checks": [*SPEC["checks"], HIDDEN, WIDE]}


def commit_files(repo: Repo) -> None:
    repo.write("tests/check.sh", "echo one\nexit 1\n")
    repo.write("tests/second.sh", "echo a\necho b\nexit 1\n")
    repo.write("tests/more/a.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
    repo.write("tests/more/vendor/b.py", "x = 1\n" * 9)
    repo.write("uv.lock", "lock\n" * 50)
    repo.commit("add the checks")


def initialize(repo: Repo, tmp_path: Path, name: str = "handoff", *flags: str) -> Path:
    if not (tmp_path / "spec").exists():
        repo.git("remote", "set-url", "origin", "git@github.com:octo-org/example.git")
        commit_files(repo)
        (tmp_path / "spec" / "hidden" / "checks").mkdir(parents=True)
        (tmp_path / "spec" / "hidden" / "checks" / "hidden.sh").write_text(HELD_SCRIPT)
        (tmp_path / "spec" / "brief.md").write_text("# Goal\n\nShip it.\n")
        (tmp_path / "spec" / "spec.yaml").write_text(yaml.safe_dump(plan(), sort_keys=False))
    out = tmp_path / name
    spec = tmp_path / "spec" / "spec.yaml"
    code, output = agentctl("init", str(spec), "--out", str(out), "--repo", str(repo.root), *flags)
    assert code == 0, output
    return out


def prepare(repo: Repo, out: Path) -> None:
    code, output = agentctl("prepare", str(out), "--repo", str(repo.root))
    assert code == 0, output


def record(out: Path) -> AuthoringRecord:
    return AuthoringRecord.model_validate_json((out / AUTHORING_FILE).read_text())


def state(out: Path) -> AuthoringState:
    return AuthoringState.model_validate_json((out / AUTHORING_STATE_FILE).read_text())


def bundle(out: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((out / INDEX_FILE).read_text())
    return found


def scoped(out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    proof = tmp_path / "proof.json"
    code, printed = prove(out, capsys)
    proof.write_text(printed)
    assert code == 0
    assert scope(out, proof)[0] == 0
    return proof


def test_the_record_counts_what_the_checks_run_and_hold(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    found = record(out)
    assert (found.checks, found.guards, found.held_out_checks) == (4, 1, 1)
    assert found.check_lines == 9
    assert found.held_out_lines == 2
    assert found.drafting_usd is None
    assert (state(out).inits, state(out).scoped_proofs) == (1, 0)


def test_init_prove_scope_prepare_and_review_carry_the_record(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    first = state(out)
    scoped(out, tmp_path, capsys)
    assert state(out).scoped_proofs == 1
    assert state(out).first_init_at == first.first_init_at
    prepare(repo, out)
    listed = {entry["path"] for entry in bundle(out)["files"]}
    assert AUTHORING_FILE in listed
    assert AUTHORING_STATE_FILE not in listed

    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    line = " ".join(screen.split("authoring:")[1].split("REQUIREMENTS")[0].split())
    assert line.startswith("4 checks (1 held out), 1 guard, 11 lines, 1 scoped proof, at most ")
    assert line.endswith("min since the first init")
    shown = json.loads(agentctl("review", str(out), "--json")[1])["authoring"]
    assert (shown["checks"], shown["lines"], shown["inits"]) == (4, 11, 1)


def test_two_different_scoped_proofs_count_two(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    proof = scoped(out, tmp_path, capsys)
    assert scope(out, proof)[0] == 0
    assert state(out).scoped_proofs == 1
    proof.write_text(proof.read_text() + "\n")
    assert scope(out, proof)[0] == 0
    assert state(out).scoped_proofs == 2


def test_a_second_prepare_changes_nothing(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    before = (bundle(out), (out / AUTHORING_FILE).read_bytes())
    prepare(repo, out)
    assert (bundle(out), (out / AUTHORING_FILE).read_bytes()) == before


def test_two_inits_of_one_spec_give_one_bundle(repo: Repo, tmp_path: Path) -> None:
    first = initialize(repo, tmp_path, "one")
    second = initialize(repo, tmp_path, "two")
    prepare(repo, first)
    prepare(repo, second)
    assert bundle(first)["content_sha256"] == bundle(second)["content_sha256"]
    assert (first / AUTHORING_FILE).read_bytes() == (second / AUTHORING_FILE).read_bytes()


def test_a_second_init_keeps_the_first_time_and_the_proofs(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    scoped(out, tmp_path, capsys)
    first = state(out)
    initialize(repo, tmp_path, "handoff", "--force")
    again = state(out)
    assert (again.inits, again.scoped_proofs) == (2, 1)
    assert again.first_init_at == first.first_init_at


def test_a_second_init_over_damaged_files_starts_again(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    (out / AUTHORING_FILE).write_text("{not json")
    (out / AUTHORING_STATE_FILE).write_text("{not json")
    initialize(repo, tmp_path, "handoff", "--force")
    assert record(out).checks == 4
    assert state(out).inits == 1


def test_a_handoff_without_the_record_scopes_reviews_and_submits(
    repo: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = initialize(repo, tmp_path)
    (out / AUTHORING_FILE).unlink()
    (out / AUTHORING_STATE_FILE).unlink()
    prepare(repo, out)
    scoped(out, tmp_path, capsys)
    assert not (out / AUTHORING_STATE_FILE).exists()
    prepare(repo, out)
    assert AUTHORING_FILE not in {entry["path"] for entry in bundle(out)["files"]}
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    assert "authoring:" not in screen
    assert json.loads(agentctl("review", str(out), "--json")[1])["authoring"] is None
    code, output = agentctl("submit", str(out), "--store", str(tmp_path / "store"))
    assert code == 0, output


def test_a_damaged_record_is_left_out_of_the_screen_and_still_submits(
    repo: Repo, tmp_path: Path
) -> None:
    out = initialize(repo, tmp_path)
    (out / AUTHORING_FILE).write_text("{not json")
    prepare(repo, out)
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    assert "authoring:" not in screen
    code, output = agentctl("submit", str(out), "--store", str(tmp_path / "store"))
    assert code == 0, output


def test_a_symlinked_state_is_not_read(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes((out / AUTHORING_STATE_FILE).read_bytes())
    (out / AUTHORING_STATE_FILE).unlink()
    (out / AUTHORING_STATE_FILE).symlink_to(elsewhere)
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    line = " ".join(screen.split("authoring:")[1].split("REQUIREMENTS")[0].split())
    assert line == "4 checks (1 held out), 1 guard, 11 lines"


def test_a_failed_write_of_the_state_is_said_and_scope_still_records(
    repo: Repo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    proof = tmp_path / "proof.json"
    proof.write_text(prove(out, capsys)[1])
    write = write_attachment

    def failing(directory: Path, relative: str, data: bytes) -> Path:
        if relative == AUTHORING_STATE_FILE:
            raise OSError("disk full")
        return write(directory, relative, data)

    monkeypatch.setattr(authoring, "write_attachment", failing)
    code, output = scope(out, proof)
    assert code == 0, output
    assert "warning: the authoring record was not updated: disk full" in output
    assert (out / "attachments" / "scoping.json").is_file()


def test_a_handoff_with_the_record_submits_and_the_run_keeps_it(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    prepare(repo, out)
    store = tmp_path / "store"
    code, output = agentctl("submit", str(out), "--store", str(store))
    assert code == 0, output
    backend = file_backend(store)
    run = backend.records.runs(10, None).runs[0]
    stored = backend.inputs.input_file(run.input_revision, AUTHORING_FILE).read_bytes()
    assert stored == (out / AUTHORING_FILE).read_bytes()


def test_a_submodule_is_skipped_and_the_sum_kept(repo: Repo, tmp_path: Path) -> None:
    initialize(repo, tmp_path)
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{repo.git('rev-parse', 'HEAD')},sub")
    repo.git("commit", "--quiet", "--message", "add a submodule")
    commit = repo.git("rev-parse", "HEAD")
    assert "sub" not in _blobs(repo.root, commit)
    paths = ["tests/check.sh", "sub", "tests/second.sh"]
    assert _blob_lines(repo.root, commit, paths) == 5


def spec_of(*argvs: list[str]) -> HandoffSpec:
    checks = [
        {"id": f"c{number}", "argv": argv, "timeout_seconds": 30}
        for number, argv in enumerate(argvs)
    ]
    task = {
        "id": "api",
        "kind": "code",
        "goal": "Add it.",
        "writable_paths": ["src/**"],
        "checks": [check["id"] for check in checks],
    }
    return HandoffSpec.model_validate({"brief": "brief.md", "tasks": [task], "checks": checks})


TRACKED = [
    "scripts/check.sh",
    "tests/run.sh",
    "tests/more/a.py",
    "tests/conf/b.toml",
    "pkg/pyproject.toml",
    "pkg/a.py",
]


@pytest.mark.parametrize(
    ("argv", "found"),
    [
        (["./scripts/check.sh"], {"scripts/check.sh"}),
        (["tests/run.sh"], {"tests/run.sh"}),
        (["sh", "-c", "tests/run.sh && ./scripts/check.sh"], {"tests/run.sh", "scripts/check.sh"}),
        (
            ["bash", "-c", "pytest 'tests/more' --rootdir=tests/conf"],
            {"tests/more/a.py", "tests/conf/b.toml"},
        ),
        (["sh", "-c", "echo 'unclosed tests/run.sh"], {"tests/run.sh"}),
        (["bash", "-lc", "tests/run.sh && true"], {"tests/run.sh"}),
        (["sh", "-ec", "tests/run.sh && true"], {"tests/run.sh"}),
        (["dash", "-ce", "tests/run.sh && true"], {"tests/run.sh"}),
        (["zsh", "-xec", "tests/run.sh && true"], {"tests/run.sh"}),
        (["sh", "-c", "tests/run.sh&&x"], {"tests/run.sh"}),
        (
            ["sh", "-c", "x||tests/run.sh;scripts/check.sh|cat"],
            {"tests/run.sh", "scripts/check.sh"},
        ),
        (["sh", "-c", "tests/run.sh>out 2>&1"], {"tests/run.sh"}),
        (["sh", "-c", "cat<tests/run.sh"], {"tests/run.sh"}),
        (["sh", "-c", "echo 'a;tests/run.sh'"], set()),
        (
            ["pytest", "--rootdir=tests/conf", "tests/more/a.py::test_x"],
            {"tests/conf/b.toml", "tests/more/a.py"},
        ),
        (["test", "-d", "pkg"], {"pkg/a.py"}),
        (["echo", "/etc/passwd", "../scripts/check.sh", "."], set()),
    ],
)
def test_the_files_a_check_runs_come_from_every_word_of_its_command(
    argv: list[str], found: set[str]
) -> None:
    assert _run_by(spec_of(argv), TRACKED) == found


@pytest.mark.parametrize("name", ["..foo", "..dir/a.sh"])
def test_a_name_that_starts_with_two_dots_is_a_file(name: str) -> None:
    assert _run_by(spec_of(["sh", name, "../..foo"]), ["..foo", "..dir/a.sh"]) == {name}


def test_a_script_named_by_argv_zero_counts(repo: Repo) -> None:
    repo.write("scripts/check.sh", "a\nb\n")
    repo.write("tests/run.sh", "c\n")
    commit = repo.commit("add scripts")
    assert _visible_lines(spec_of(["./scripts/check.sh"], ["tests/run.sh"]), repo.root, commit) == 3


def test_a_file_name_that_is_not_utf8_does_not_stop_the_count_or_init(
    repo: Repo, tmp_path: Path
) -> None:
    initialize(repo, tmp_path)
    blob = repo.git("hash-object", "-w", "tests/more/a.py")
    entry = f"100644 {blob} 0\ttests/more/".encode() + b"\xff.py\n"
    subprocess.run(
        ["git", "-C", str(repo.root), "update-index", "--add", "--index-info"],
        input=entry,
        check=True,
    )
    repo.git("commit", "--quiet", "--message", "add an odd name")
    commit = repo.git("rev-parse", "HEAD")
    assert _visible_lines(spec_of(["test", "-d", "tests/more"]), repo.root, commit) == 8
    again = initialize(repo, tmp_path, "again")
    assert record(again).check_lines == 13


def authoring_line(out: Path) -> str:
    code, screen = agentctl("review", str(out))
    assert code == 0, screen
    return " ".join(screen.split("authoring:")[1].split("REQUIREMENTS")[0].split())


@pytest.mark.parametrize("error", [GitError("git ls-tree failed"), PermissionError("denied")])
def test_a_tree_that_cannot_be_read_is_not_counted_as_no_lines(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def broken(*_: object) -> list[str]:
        raise error

    monkeypatch.setattr(authoring, "_blobs", broken)
    out = initialize(repo, tmp_path)
    assert record(out).check_lines is None
    assert record(out).checks == 4
    prepare(repo, out)
    assert "1 guard, lines couldn't be counted" in authoring_line(out)
    assert json.loads(agentctl("review", str(out), "--json")[1])["authoring"]["lines"] is None


def test_a_lost_object_is_not_counted_as_no_lines(repo: Repo) -> None:
    repo.write("tests/run.sh", "c\n")
    commit = repo.commit("add a script")
    blob = repo.git("rev-parse", f"{commit}:tests/run.sh")
    (repo.root / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    assert _visible_lines(spec_of(["tests/run.sh"]), repo.root, commit) is None


def test_checks_that_run_no_file_count_no_lines(repo: Repo) -> None:
    repo.write("tests/run.sh", "c\n")
    commit = repo.commit("add a script")
    assert _visible_lines(spec_of(["true"]), repo.root, commit) == 0


def test_a_bug_in_the_count_is_said_and_leaves_init_working(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> list[str]:
        raise UnicodeEncodeError("utf-8", "x", 0, 1, "broken")

    out = initialize(repo, tmp_path)
    monkeypatch.setattr(authoring, "_blobs", broken)
    spec = tmp_path / "spec" / "spec.yaml"
    flags = ("--out", str(out), "--repo", str(repo.root), "--force")
    code, output = agentctl("init", str(spec), *flags)
    assert code == 0, output
    assert "the authoring record was not written" in output
    assert not (out / AUTHORING_FILE).exists()


def test_a_state_that_cannot_be_written_keeps_the_new_record(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = write_attachment

    def failing(directory: Path, relative: str, data: bytes) -> Path:
        if relative == AUTHORING_STATE_FILE:
            raise OSError("disk full")
        return write(directory, relative, data)

    monkeypatch.setattr(authoring, "write_attachment", failing)
    assert record(initialize(repo, tmp_path)).checks == 4


def test_a_symlinked_attachments_directory_is_not_cleared(repo: Repo, tmp_path: Path) -> None:
    out = initialize(repo, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (out / "attachments").rename(elsewhere)
    (out / "attachments").symlink_to(elsewhere)
    before = (elsewhere / "authoring.json").read_bytes()
    initialize(repo, tmp_path, "handoff", "--force")
    assert (elsewhere / "authoring.json").read_bytes() == before


def test_big_files_and_a_spent_budget_are_skipped(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.write("tests/big.sh", "x\n" * (authoring.FILE_BYTES // 2 + 1))
    repo.write("tests/a.sh", "1\n2\n")
    repo.write("tests/b.sh", "3\n4\n5\n")
    commit = repo.commit("add files")
    paths = ["tests/big.sh", "tests/a.sh", "tests/b.sh"]
    assert _blob_lines(repo.root, commit, paths) == 5
    monkeypatch.setattr(authoring, "TOTAL_BYTES", 4)
    assert _blob_lines(repo.root, commit, paths) == 2
