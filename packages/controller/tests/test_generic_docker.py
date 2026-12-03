"""The generic image built through the real build path, and what runs in its real sandbox."""

from pathlib import Path

import pytest
from generic_support import generic_box as generic_box
from generic_support import run, tree_of

from relay_controller.container import PATH, DockerSandbox

pytestmark = pytest.mark.docker

C_SOURCE = '#include <stdio.h>\nint main(void) { puts("compiled"); return 0; }\n'
MAKEFILE = "all:\n\tcc -o hello hello.c\n\t./hello > made.txt\n"
CHECKS = """
set -e
cc hello.c -o hello && ./hello | grep -qx compiled
c++ --version >/dev/null
make >/dev/null && grep -qx compiled made.txt
cd /tmp && git init -q repo && cd repo
echo one > a.txt && git add a.txt
git -c user.name=Test -c user.email=test@example.invalid commit -q -m first
git log --format=%s | grep -qx first
cd /work && git init -q && git status -s >/dev/null && rm -rf /work/.git
pandoc -f markdown -t html note.md | grep -q '<h1'
python -c "import claude_agent_sdk, pytest, sys; assert sys.version_info[:2] == (3, 12)"
test -x /usr/local/bin/relay-doc
test "$(stat -c %U /usr/local/bin/relay-doc)" = root && test ! -w /usr/local/bin/relay-doc
! python -c "import socket; socket.create_connection(('1.1.1.1', 53), 2)" 2>/dev/null
echo "$PATH"
"""


def test_the_toolchain_runs_under_the_fixed_path_with_no_network(
    generic_box: DockerSandbox, tmp_path: Path
) -> None:
    tree = tree_of(tmp_path, {"hello.c": C_SOURCE, "Makefile": MAKEFILE, "note.md": "# Note\n"})
    status, log = run(generic_box, tree, CHECKS, tmp_path)
    assert (status, log.splitlines()[-1]) == (0, PATH), log
