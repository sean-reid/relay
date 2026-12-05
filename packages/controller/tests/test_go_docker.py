"""The Go image built through the real build path, and the toy module in its real sandbox."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from go_support import GO, run, toy_tree
from go_support import go_box as go_box

from relay_controller.checks import run_check
from relay_controller.container import PATH, DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckDefinition, CheckOutcome

pytestmark = pytest.mark.docker

TOOLCHAIN = """
set -e
go version | grep -q 'go1.27.4 linux/'
test "$(go env GOROOT)" = /usr/local/go
test "$(go env GOTELEMETRY)" = off
go build ./...
go vet ./...
go test -count=1 ./...
go build -o /tmp/shout ./cmd/shout
test "$(/tmp/shout hi there)" = "$(printf 'HI!\\nTHERE!')"
test -d /tmp/go-build
test -z "$(find /home/sandbox -type f)"
if touch /usr/local/go/unwritable 2>/dev/null; then exit 1; fi
echo "$PATH"
"""
EXTRA = 'package toy\n\nimport _ "github.com/foo/bar"\n'
REQUIRE = "module example.test/toy\n\ngo 1.27\n\nrequire example.test/other v0.1.0\n"
NOT_VENDORED = [
    (
        "an import no module provides",
        lambda tree: (tree / "extra.go").write_text(EXTRA),
        "go build ./...",
        "cannot find module providing package github.com/foo/bar: "
        "import lookup disabled by -mod=vendor",
    ),
    (
        "a requirement the vendor tree lacks",
        lambda tree: (tree / "go.mod").write_text(REQUIRE),
        "go test ./...",
        "inconsistent vendoring",
    ),
    (
        "a missing vendor tree",
        lambda tree: shutil.rmtree(tree / "vendor"),
        "go build ./...",
        "inconsistent vendoring",
    ),
    (
        "a fetch",
        lambda tree: None,
        "go get example.test/other@v0.1.0",
        "module lookup disabled by GOPROXY=off",
    ),
    (
        "a newer toolchain than the image has",
        lambda tree: (tree / "go.mod").write_text(
            (tree / "go.mod").read_text().replace("go 1.27", "go 1.99")
        ),
        "go build ./...",
        "go.mod requires go >= 1.99 (running go 1.27.4; GOTOOLCHAIN=local)",
    ),
]


def test_the_toy_module_builds_vets_and_tests_offline_under_the_fixed_path(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    status, log = run(go_box, toy_tree(tmp_path), TOOLCHAIN, tmp_path)
    assert (status, log.splitlines()[-1]) == (0, PATH), log


@pytest.mark.parametrize(
    ("what", "edit", "command", "message"), NOT_VENDORED, ids=[case[0] for case in NOT_VENDORED]
)
def test_a_dependency_that_is_not_vendored_fails_at_once_with_the_error_the_note_describes(
    go_box: DockerSandbox,
    tmp_path: Path,
    what: str,
    edit: Callable[[Path], object],
    command: str,
    message: str,
) -> None:
    tree = toy_tree(tmp_path)
    edit(tree)
    status, log = run(go_box, tree, command, tmp_path, seconds=60)
    assert status == 1, log
    assert message in log, log


def test_the_go_in_the_tree_never_shadows_the_one_in_the_image(
    go_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = toy_tree(tmp_path)
    for name in ("go", "gofmt", "bin/go", "vendor/go"):
        fake = tree / name
        fake.parent.mkdir(exist_ok=True)
        fake.write_text("#!/bin/sh\necho shadowed\n")
        fake.chmod(0o755)
    script = 'test "$(command -v go)" = /usr/local/bin/go; go version; go build ./cmd/shout'
    status, log = run(go_box, tree, script, tmp_path)
    assert status == 0, log
    assert "go version go1.27.4 linux/" in log
    assert "shadowed" not in log
    definition = CheckDefinition.model_validate(
        {
            "id": "version",
            "adapter": "command",
            "version": 1,
            "environment": GO,
            "argv": ["go", "version"],
            "timeout_seconds": 60,
        }
    )
    record = run_check(
        definition, tree, "c" * 40, tmp_path / "run", "evidence", ContainerRunner(go_box)
    )
    assert record.outcome is CheckOutcome.PASSED
    assert "shadowed" not in (tmp_path / "run" / "evidence" / "version.log").read_text()
