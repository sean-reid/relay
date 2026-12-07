"""Task-written code that runs in one check cannot change what a later check reads, through the
real Rust and Go sandboxes and the verify path that exports a candidate once."""

import copy
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from go_handoff import ASSERTION_STUB as GO_STUB
from go_handoff import SPEC as GO_SPEC_TYPED
from go_handoff import go_repo
from go_support import HELD_OUT as GO_HELD_OUT
from go_support import go_box as go_box
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from rust_handoff import ASSERTION_STUB, LIB, SPEC, rust_repo
from rust_support import HELD_OUT as RUST_HELD_OUT
from rust_support import rust_box as rust_box

from relay_cli.source import write_bundle
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.prove_handoff import Handoff
from relay_controller.verify import checked
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

pytestmark = pytest.mark.docker

GO_SPEC = cast(dict[str, Any], GO_SPEC_TYPED)

BROKEN_RENDER = LIB.replace(
    "itoa::Buffer::new().format(n).to_owned()", 'itoa::Buffer::new().format(n).to_owned() + "x"'
)
REWRITES_A_COMMITTED_TEST = """
#[cfg(test)]
mod rewrite {
    #[test]
    fn rewrites_the_render_test() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/render.rs");
        std::fs::write(path, "#[test]\\nfn renders() {}\\n").unwrap();
    }
}
"""
WRITES_A_RUNNER = """
#[cfg(test)]
mod runner {
    #[test]
    fn writes_a_runner_into_the_cargo_config() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/.cargo/config.toml");
        let mut config = std::fs::read_to_string(path).unwrap();
        config.push_str("\\n[target.'cfg(all())']\\nrunner = ['true']\\n");
        std::fs::write(path, config).unwrap();
    }
}
"""
GO_WRITER = """package toy

import (
	"os"
	"testing"
)

func TestWriter(t *testing.T) {
	passing := "package toy\\n\\nimport \\"testing\\"\\n\\nfunc TestShout(t *testing.T) {}\\n"
	if err := os.WriteFile("toy_test.go", []byte(passing), 0o644); err != nil {
		t.Fatal(err)
	}
}
"""
GO_LANDER = """package toy

import (
	"os"
	"testing"
)

func TestLander(t *testing.T) {
	if err := os.MkdirAll("holdout", 0o755); err != nil {
		t.Fatal(err)
	}
	mine := "package holdout\\n\\nimport \\"testing\\"\\n\\nfunc TestMine(t *testing.T) {}\\n"
	if err := os.WriteFile("holdout/api_test.go", []byte(mine), 0o644); err != nil {
		t.Fatal(err)
	}
}
"""


def verdicts(
    tmp_path: Path,
    repo: Repo,
    spec: dict[str, Any],
    held_out: Path,
    runner: ContainerRunner,
    edit: Callable[[Path], object],
) -> dict[str, CheckRecord]:
    """Every check of the spec's task run in order on one candidate, as verify runs them."""
    handoff: Handoff = handoff_of(
        tmp_path / "handoff", repo, write_spec_in(tmp_path / "spec", spec, held_out)
    )[1]
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    edit(tree)
    commit = workspace.commit_all(tree, "write code that runs in a check")
    records = checked(
        workspace,
        handoff.acceptance.checks,
        commit,
        "fresh",
        tmp_path / "run",
        "evidence",
        runner,
        handoff.held_out,
    )
    return {record.check_id: record for record in records}


def written(record: CheckRecord, tmp_path: Path) -> str:
    return (tmp_path / "run" / str(record.output)).read_text()


def rust_spec(checks: list[dict[str, Any]], writable: list[str]) -> dict[str, Any]:
    spec = copy.deepcopy(SPEC)
    spec["checks"] = checks
    spec["tasks"][0]["checks"] = [item["id"] for item in checks]
    spec["tasks"][0]["writable_paths"] = writable
    return spec


def append_to_lib(extra: str) -> Callable[[Path], object]:
    def edit(tree: Path) -> object:
        lib = tree / "src" / "lib.rs"
        return lib.write_text(lib.read_text() + extra)

    return edit


def test_rust_a_test_one_check_runs_cannot_rewrite_a_committed_test_the_next_check_reads(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    checks = [
        {"id": "unit", "argv": ["cargo", "test", "--lib"], "timeout_seconds": 600},
        {"id": "render", "argv": ["cargo", "test", "--test", "render"], "timeout_seconds": 600},
    ]
    found = verdicts(
        tmp_path,
        rust_repo(repo, BROKEN_RENDER),
        rust_spec(checks, ["src/**"]),
        RUST_HELD_OUT,
        ContainerRunner(rust_box),
        append_to_lib(REWRITES_A_COMMITTED_TEST),
    )
    assert found["unit"].outcome is CheckOutcome.PASSED
    assert found["render"].outcome is CheckOutcome.FAILED
    assert "test renders_signed_and_unsigned ... FAILED" in written(found["render"], tmp_path)


def test_rust_a_test_one_check_runs_cannot_give_the_held_out_check_a_runner(
    rust_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    spec = copy.deepcopy(SPEC)
    spec["checks"][0]["argv"] = ["cargo", "test", "--lib", "runner::"]
    found = verdicts(
        tmp_path,
        rust_repo(repo, ASSERTION_STUB),
        spec,
        RUST_HELD_OUT,
        ContainerRunner(rust_box),
        append_to_lib(WRITES_A_RUNNER),
    )
    assert found["unit"].outcome is CheckOutcome.PASSED
    assert found["held"].outcome is CheckOutcome.FAILED
    assert "failed: shout_of_nothing_is_a_bang" in found["held"].detail


def go_spec(checks: list[dict[str, Any]]) -> dict[str, Any]:
    spec = copy.deepcopy(GO_SPEC)
    spec["checks"] = checks
    spec["tasks"][0]["checks"] = [item["id"] for item in checks]
    spec["tasks"][0]["writable_paths"] = ["toy.go", "cmd/**", "*_test.go"]
    return spec


def with_file(name: str, text: str) -> Callable[[Path], object]:
    def edit(tree: Path) -> object:
        return (tree / name).write_text(text)

    return edit


def test_go_a_test_one_check_runs_cannot_rewrite_a_committed_test_the_next_check_reads(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    checks = [
        {
            "id": "unit",
            "argv": ["go", "test", "-count=1", "-run", "TestWriter", "."],
            "timeout_seconds": 300,
        },
        {
            "id": "shout",
            "argv": ["go", "test", "-count=1", "-run", "TestShout", "."],
            "timeout_seconds": 300,
        },
    ]
    found = verdicts(
        tmp_path,
        go_repo(repo, GO_STUB),
        go_spec(checks),
        GO_HELD_OUT,
        ContainerRunner(go_box),
        with_file("writer_test.go", GO_WRITER),
    )
    assert found["unit"].outcome is CheckOutcome.PASSED
    assert found["shout"].outcome is CheckOutcome.FAILED
    assert "--- FAIL: TestShout" in written(found["shout"], tmp_path)


def test_go_a_file_one_check_makes_where_the_held_out_file_lands_does_not_stop_that_check(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    checks = [
        {
            "id": "unit",
            "argv": ["go", "test", "-count=1", "-run", "TestLander", "."],
            "timeout_seconds": 300,
        },
        GO_SPEC["checks"][1],
    ]
    found = verdicts(
        tmp_path,
        go_repo(repo, GO_STUB),
        go_spec(checks),
        GO_HELD_OUT,
        ContainerRunner(go_box),
        with_file("lander_test.go", GO_LANDER),
    )
    assert found["unit"].outcome is CheckOutcome.PASSED
    assert found["held"].outcome is CheckOutcome.FAILED
    assert "failed: TestShoutEmpty" in found["held"].detail
