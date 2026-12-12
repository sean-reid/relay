"""Each sentence of an environment's note, checked in the real sandbox of that environment."""

from pathlib import Path

import pytest
from generic_support import generic_box as generic_box
from generic_support import run, tree_of
from go_support import GO, toy_files
from go_support import go_box as go_box
from node_support import NODE, toy_tree
from node_support import node_box as node_box
from ops_support import OPS
from ops_support import ops_box as ops_box
from ops_support import toy_tree as ops_tree
from rust_support import RUST
from rust_support import rust_box as rust_box
from rust_support import toy_files as rust_files
from tofu_support import TOFU
from tofu_support import tofu_box as tofu_box
from tofu_support import toy_tree as tofu_tree

from relay_controller.container import MAX_ENTRIES, PATH, DockerSandbox, RefusedError
from relay_controller.dockerio import available
from relay_controller.environments import ENVIRONMENTS, Sandboxes

pytestmark = pytest.mark.docker

NO = 'no() { if "$@" >/dev/null 2>&1; then echo "worked: $*"; exit 1; fi; }'
UNITS = {"m": 1 << 20, "g": 1 << 30}
PYTEST_FILE = "def test_it():\n    assert 1 + 1 == 2\n"
LEAN_FILE = "import Mathlib.Tactic.Ring\n\ntheorem sum_zero (n : Nat) : n + 0 = n := by simp\n"
SOURCE = "the quick brown fox jumps over the lazy dog"
DOCUMENT = (
    "# Title\n\n## Intro\n\nSome words here about the thing, with a [link](other.md).\n"
    "\nA second paragraph stands in for the rest.\n"
)
CLAIMS = (
    '{"document": "doc.md", "claims": [{"passage": "Some words here about the thing",'
    f' "quote": "{SOURCE}", "source": "src.txt"}}]}}\n'
)
BAD_CLAIMS = CLAIMS.replace(SOURCE, "a quote that the source file does not hold")
TREE = {
    "t_ok.py": PYTEST_FILE,
    "doc.md": DOCUMENT,
    "other.md": "# Other\n",
    "broken.md": "# Broken\n\n[gone](missing.md)\n",
    "src.txt": SOURCE + "\n",
    "claims.json": CLAIMS,
    "bad_claims.json": BAD_CLAIMS,
    "T.lean": LEAN_FILE,
    ".git": "gitdir: /elsewhere\n",
    **toy_files("gotoy"),
    **rust_files("rusttoy"),
}
STATVFS = "import os,sys; s=os.statvfs(sys.argv[1]); print(s.f_blocks*s.f_frsize)"
NO_NETWORK = """
no python -c "import socket; socket.create_connection(('1.1.1.1', 53), 2)"
no python -c "import socket; socket.getaddrinfo('pypi.org', 443)"
no pip download --quiet --retries 0 --timeout 2 --dest /tmp/dl six
"""
DOC_CHECKS = """
relay-doc sections doc.md --require Title --require Intro --order
no relay-doc sections doc.md --require Missing
relay-doc words doc.md --min 5 --max 100
no relay-doc words doc.md --max 3
relay-doc links doc.md
no relay-doc links broken.md
relay-doc claims claims.json --document doc.md
no relay-doc claims bad_claims.json --document doc.md
relay-doc build doc.md --to html
relay-doc build doc.md --to latex
"""
GENERIC_TOOLS = """
for tool in python pytest gcc g++ cc make git pandoc relay-doc; do command -v $tool; done
for tool in lean lake; do no command -v $tool; done
cd /tmp && git init -q scratch && cd /work
"""
SHELL_TOOLS = """
for tool in python pytest; do command -v $tool; done
for tool in gcc g++ cc make git pandoc relay-doc lean lake; do no command -v $tool; done
"""
GO_TOOLS = """
for tool in go gofmt python; do command -v $tool; done
for tool in gcc g++ cc make git pandoc pytest relay-doc lean lake; do no command -v $tool; done
go version | grep -q 'go1.27.4 '
cd gotoy
go build ./...
go test -count=1 ./...
test "$(go env CGO_ENABLED)" = 0
no go test -race ./...
test -d /tmp/go-build
no go get example.test/other@v0.1.0
printf 'package toy\n\nimport _ "example.test/missing"\n' > extra.go
no go build ./...
rm extra.go
"""
RUST_TOOLS = """
for tool in cargo cargo-clippy cargo-fmt rustc rustdoc rustfmt cc python; do command -v $tool; done
for tool in make git pandoc relay-doc lean lake; do no command -v $tool; done
cargo --version | grep -q '^cargo 1.100.1 '
cd rusttoy
cargo build
cargo test
cargo clippy --all-targets
cargo fmt --check
test -d /tmp/target/debug
test ! -e target
printf 'serde = "1"\\n' >> Cargo.toml
no cargo build
"""
NODE_TOOLS = """
for tool in node npm npx python; do command -v $tool; done
for tool in gcc g++ cc make git pandoc pytest relay-doc lean lake; do no command -v $tool; done
node --version | grep -qx v26.14.0
test -d node_modules/vitest
test -d node_modules/.bin
npm test
no npm install left-pad
no npx --yes cowsay hi
test "$(npm config get ignore-scripts)" = true
test "$(npm config get update-notifier)" = false
test "$(npm config get fund)" = false
test "$(npm config get audit)" = false
test "$(npm config get offline)" = true
test "$(npm config get cache)" = /tmp/npm-cache
test "$(node -p 'process.env.NODE_OPTIONS')" = --max-old-space-size=1024
test "$(node -p 'v8.getHeapStatistics().heap_size_limit > 1000 * 2 ** 20')" = true
"""
OPS_TOOLS = """
for tool in bash shellcheck shfmt bats actionlint zizmor python; do command -v $tool; done
for tool in gcc g++ cc make git pandoc pytest relay-doc lean lake; do no command -v $tool; done
shellcheck --version | grep -q '^version: 0.12.0$'
shfmt --version | grep -q '^v3.15.0$'
bats --version | grep -q '^Bats 1.14.0$'
actionlint -version | head -1 | grep -q '^1.7.12$'
zizmor --version | grep -q '^zizmor 1.33.1$'
no actionlint
actionlint .github/workflows/ci.yml
bats test
"""
TOFU_TOOLS = """
for tool in bash tofu tflint trivy python; do command -v $tool; done
for tool in gcc g++ cc make git pandoc pytest relay-doc lean lake terraform; do no command -v $tool; done
tofu version | head -1 | grep -q '^OpenTofu v1.13.11$'
tflint --version | head -1 | grep -q '^TFLint version 0.66.0$'
trivy --version | head -1 | grep -q '^Version: 0.77.0$'
tofu init -backend=false -input=false
tofu test
test "$(env | grep -c '^AWS_')" = 0
"""
LEAN_TOOLS = """
for tool in lean python pytest relay-lean-compile; do command -v $tool; done
for tool in gcc g++ cc make git pandoc relay-doc lake leanc; do no command -v $tool; done
lean -DautoImplicit=false T.lean
test -z "$(lean -DautoImplicit=false T.lean 2>&1)"
printf 'import Mathlib.Tactic.Ring\\n\\ntheorem x (n : Nat) : n = n := sorry\\n' > S.lean
lean -DautoImplicit=false S.lean 2>&1 | grep -q "declaration uses .sorry."
"""


def size(text: str) -> int:
    return int(text[:-1]) * UNITS[text[-1]]


def layout(name: str) -> str:
    """Shell that fails unless the sandbox has the sizes, memory and layout its note states."""
    spec = ENVIRONMENTS[name]
    variables = "".join(f'test "$(printenv {k})" = "{v}"\n' for k, v in spec.env.items())
    pytest = "pytest -q -p no:cacheprovider t_ok.py >/dev/null\n" if "pytest" in spec.note else ""
    return f"""
test "$PATH" = {PATH}
test "$(python -c '{STATVFS}' /tmp)" = {size(spec.tmp_size)}
test "$(python -c '{STATVFS}' /home/sandbox)" = {size(spec.home_size)}
memory=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
test "$memory" = {size(spec.memory)}
no touch /unwritable
no touch /usr/local/bin/unwritable
echo kept > /work/kept.txt && echo kept > /tmp/kept.txt && echo kept > "$HOME/kept.txt"
test ! -e /work/.git
python -c "import sys; assert sys.version_info[:2] == (3, 12)"
{variables}{pytest}"""


def check(
    box: DockerSandbox, name: str, script: str, tmp_path: Path, tree: Path | None = None
) -> None:
    text = "\n".join(["set -e", NO, layout(name), NO_NETWORK, script])
    status, log = run(box, tree or tree_of(tmp_path, TREE), text, tmp_path)
    assert status == 0, log


@pytest.fixture(scope="module")
def shell_box() -> DockerSandbox:
    if not available():
        pytest.skip("Docker is not available")
    return Sandboxes().get("shell@project")


def test_the_shell_note_is_true_of_its_sandbox(shell_box: DockerSandbox, tmp_path: Path) -> None:
    check(shell_box, "shell@project", SHELL_TOOLS, tmp_path)


def test_the_tree_limit_the_note_states_is_enforced(
    shell_box: DockerSandbox, tmp_path: Path
) -> None:
    assert f"{MAX_ENTRIES:,} entries" in ENVIRONMENTS["shell@project"].note
    script = f"i=0; while [ $i -le {MAX_ENTRIES} ]; do : > n$i; i=$((i+1)); done"
    with pytest.raises(RefusedError, match=f"holds more than {MAX_ENTRIES} entries"):
        run(shell_box, tree_of(tmp_path, {"a.txt": "a\n"}), script, tmp_path)


def test_the_generic_note_is_true_of_its_sandbox(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    check(generic_box, "generic@1", GENERIC_TOOLS + DOC_CHECKS, tmp_path)


def test_a_git_directory_left_in_the_tree_is_refused(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    with pytest.raises(RefusedError, match="repository entry"):
        run(generic_box, tree_of(tmp_path, {"a.txt": "a\n"}), "git init -q", tmp_path)


def test_the_go_note_is_true_of_its_sandbox(go_box: DockerSandbox, tmp_path: Path) -> None:
    check(go_box, GO, GO_TOOLS, tmp_path)


def test_the_rust_note_is_true_of_its_sandbox(rust_box: DockerSandbox, tmp_path: Path) -> None:
    check(rust_box, RUST, RUST_TOOLS, tmp_path)


def test_the_node_note_is_true_of_its_sandbox(node_box: DockerSandbox, tmp_path: Path) -> None:
    check(node_box, NODE, NODE_TOOLS, tmp_path, toy_tree(tmp_path / "toy"))


def test_the_ops_note_is_true_of_its_sandbox(ops_box: DockerSandbox, tmp_path: Path) -> None:
    check(ops_box, OPS, OPS_TOOLS, tmp_path, ops_tree(tmp_path / "toy"))


def test_the_tofu_note_is_true_of_its_sandbox(tofu_box: DockerSandbox, tmp_path: Path) -> None:
    check(tofu_box, TOFU, TOFU_TOOLS, tmp_path, tofu_tree(tmp_path / "toy"))


@pytest.mark.lean_image
@pytest.mark.lean_mathlib
def test_the_lean_note_is_true_of_its_sandbox(lean_sandboxes: Sandboxes, tmp_path: Path) -> None:
    lean_sandboxes.ready(["lean@4.36.0"])
    check(lean_sandboxes.get("lean@4.36.0"), "lean@4.36.0", LEAN_TOOLS, tmp_path)
